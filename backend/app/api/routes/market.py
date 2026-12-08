"""Market metadata and historical queries (served from the Parquet store).

Resource protection: bounded time range, bounded bucket count, bounded row count, all
reads run in a worker thread. No client-supplied path ever touches the filesystem; the
symbol must be tracked and match a strict pattern.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Literal

import polars as pl
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.api.deps import get_runtime, get_symbol_runtime
from app.services.runtime import MarketRuntime, SymbolRuntime
from app.storage.reader import SchemaMismatchError, scan_stream

router = APIRouter(prefix="/market", tags=["market"])

MAX_BUCKETS = 5_000
MAX_TRADES = 10_000
HEATMAP_MAX_RANGE_MS = 6 * 3_600_000
HEATMAP_MAX_CELLS = 120_000


@router.get("/symbols")
def symbols(runtime: MarketRuntime = Depends(get_runtime)) -> dict:
    return {
        "exchange": runtime.settings.exchange,
        "data_source": runtime.settings.data_source,
        "symbols": [
            {
                "symbol": s,
                "sync_state": sr.sync_state,
                "book_valid": sr.sync_state == "synced",
                "ws_connected": sr.collector.runner.connected,
            }
            for s, sr in runtime.symbols.items()
        ],
    }


def _candles(root: Path, symbol: str, start: int, end: int, interval_ms: int) -> list[dict]:
    lf = scan_stream(root, "trades", symbol, start, end)
    df = (
        lf.with_columns((pl.col("trade_time_ms") // interval_ms * interval_ms).alias("t"))
        .group_by("t")
        .agg(
            pl.col("price").first().alias("open"),
            pl.col("price").max().alias("high"),
            pl.col("price").min().alias("low"),
            pl.col("price").last().alias("close"),
            pl.col("quantity").sum().alias("volume"),
            pl.col("quantity").filter(pl.col("aggressor") == "buy").sum().alias("buy_volume"),
            pl.col("quantity").filter(pl.col("aggressor") == "sell").sum().alias("sell_volume"),
            pl.len().alias("trades"),
        )
        .sort("t")
        .collect()
    )
    return df.to_dicts()


def _mid(root: Path, symbol: str, start: int, end: int, interval_ms: int) -> list[dict]:
    lf = scan_stream(root, "snapshots", symbol, start, end)
    df = (
        lf.with_columns(
            (pl.col("recv_time_ns") // 1_000_000 // interval_ms * interval_ms).alias("t")
        )
        .group_by("t")
        .agg(
            pl.col("mid_price").last().alias("mid"),
            pl.col("best_bid").last().alias("best_bid"),
            pl.col("best_ask").last().alias("best_ask"),
            pl.col("spread").mean().alias("avg_spread"),
            pl.len().alias("samples"),
        )
        .sort("t")
        .collect()
    )
    return df.to_dicts()


def _trades(root: Path, symbol: str, start: int, end: int, limit: int) -> tuple[list[dict], bool]:
    lf = scan_stream(root, "trades", symbol, start, end).select(
        pl.col("trade_id").alias("id"),
        "price",
        pl.col("quantity").alias("qty"),
        pl.col("aggressor").alias("side"),
        pl.col("trade_time_ms").alias("ts_ms"),
    )
    df = lf.head(limit + 1).collect()
    return df.head(limit).to_dicts(), df.height > limit


def _heatmap(root: Path, symbol: str, start: int, end: int, interval_ms: int, merge: int) -> dict:
    lf = scan_stream(root, "heatmap", symbol, start, end).with_columns(
        (pl.col("recv_time_ns") // 1_000_000 // interval_ms * interval_ms).alias("t")
    )
    df = lf.select("t", "mid_price", "bucket", "bid_levels", "ask_levels").collect()
    if df.height == 0:
        return {"bucket_size": None, "times": [], "prices": [], "mid": [], "bid": [], "ask": []}
    samples = df.group_by("t").agg(pl.len().alias("n"))
    mids = (
        df.group_by("t")
        .agg(pl.col("mid_price").last().alias("mid"), pl.col("bucket").first().alias("bucket"))
        .sort("t")
    )
    bucket_size = float(mids["bucket"][0]) * merge

    def side(col: str) -> pl.DataFrame:
        ex = (
            df.select("t", "bucket", pl.col(col))
            .explode(col)
            .drop_nulls(col)
            .unnest(col)
            .with_columns((pl.col("bucket") * merge).alias("step"))
            .with_columns(((pl.col("price") / pl.col("step")).round(6).floor() * pl.col("step"))
                          .round(8).alias("p"))
        )  # fmt: skip
        return (
            ex.group_by("t", "p")
            .agg(pl.col("qty").sum())
            .join(samples, on="t")
            .with_columns((pl.col("qty") / pl.col("n")).alias("qty"))  # mean displayed qty
            .select("t", "p", "qty")
        )

    bids, asks = side("bid_levels"), side("ask_levels")
    times = mids["t"].to_list()
    prices = sorted(set(bids["p"].to_list()) | set(asks["p"].to_list()))
    cells = bids.height + asks.height
    if cells > HEATMAP_MAX_CELLS:
        raise ValueError(f"{cells} cells exceeds the limit of {HEATMAP_MAX_CELLS}")
    t_idx = {t: i for i, t in enumerate(times)}
    p_idx = {p: i for i, p in enumerate(prices)}

    def pack(d: pl.DataFrame) -> list[list[float]]:
        return [[t_idx[t], p_idx[p], round(q, 6)] for t, p, q in d.iter_rows()]

    return {
        "bucket_size": bucket_size,
        "times": times,
        "prices": prices,
        "mid": [[t, m] for t, m in zip(times, mids["mid"].to_list(), strict=True)],
        "bid": pack(bids),
        "ask": pack(asks),
    }


@router.get("/heatmap/{symbol}")
async def heatmap(
    request: Request,
    start_ms: int | None = Query(None, ge=0),
    end_ms: int | None = Query(None, ge=0),
    interval_s: int = Query(5, ge=1, le=3_600),
    merge: int = Query(1, ge=1, le=200),
    sr: SymbolRuntime = Depends(get_symbol_runtime),
) -> dict:
    """Historical liquidity heatmap from stored, price-bucketed book samples.

    Sparse cells ``[time_index, price_index, mean_displayed_qty]`` for bids and asks (mean over
    the samples in each time bucket). ``merge`` widens price rows (bucket_size x merge).
    Displayed liquidity only; it is not executed volume and may be cancelled or spoofed.
    """
    settings = request.app.state.settings
    end = end_ms if end_ms is not None else int(time.time() * 1000)
    start = start_ms if start_ms is not None else end - 900_000
    if start >= end:
        raise HTTPException(422, "start_ms must be < end_ms")
    if end - start > HEATMAP_MAX_RANGE_MS:
        raise HTTPException(422, f"range too large (max {HEATMAP_MAX_RANGE_MS} ms)")
    if (end - start) / (interval_s * 1000) > 2_000:
        raise HTTPException(422, "too many time columns (max 2000); raise interval_s")
    try:
        data = await asyncio.to_thread(
            _heatmap, settings.data_dir / "raw", sr.symbol, start, end, interval_s * 1000, merge
        )
    except SchemaMismatchError as exc:
        raise HTTPException(500, f"stored data failed validation: {exc}") from exc
    except ValueError as exc:
        raise HTTPException(422, f"{exc}; raise interval_s or merge") from exc
    return {
        "symbol": sr.symbol,
        "start_ms": start,
        "end_ms": end,
        "interval_s": interval_s,
        "merge": merge,
        "cells": len(data["bid"]) + len(data["ask"]),
        **data,
    }


@router.get("/history/{symbol}")
async def history(
    request: Request,
    kind: Literal["candles", "mid", "trades"] = "candles",
    start_ms: int | None = Query(None, ge=0),
    end_ms: int | None = Query(None, ge=0),
    interval_s: int = Query(60, ge=1, le=86_400),
    limit: int = Query(1_000, ge=1, le=MAX_TRADES),
    sr: SymbolRuntime = Depends(get_symbol_runtime),
) -> dict:
    settings = request.app.state.settings
    end = end_ms if end_ms is not None else int(time.time() * 1000)
    start = start_ms if start_ms is not None else end - 3_600_000
    if start >= end:
        raise HTTPException(422, "start_ms must be < end_ms")
    if end - start > settings.history_max_range_ms:
        raise HTTPException(422, f"range too large (max {settings.history_max_range_ms} ms)")
    interval_ms = interval_s * 1000
    if kind != "trades" and (end - start) / interval_ms > MAX_BUCKETS:
        raise HTTPException(422, f"too many buckets (max {MAX_BUCKETS}); raise interval_s")
    root = settings.data_dir / "raw"
    truncated = False
    try:
        if kind == "candles":
            data = await asyncio.to_thread(_candles, root, sr.symbol, start, end, interval_ms)
        elif kind == "mid":
            data = await asyncio.to_thread(_mid, root, sr.symbol, start, end, interval_ms)
        else:
            data, truncated = await asyncio.to_thread(_trades, root, sr.symbol, start, end, limit)
    except SchemaMismatchError as exc:
        raise HTTPException(500, f"stored data failed validation: {exc}") from exc
    return {
        "symbol": sr.symbol,
        "kind": kind,
        "start_ms": start,
        "end_ms": end,
        "interval_s": interval_s if kind != "trades" else None,
        "count": len(data),
        "truncated": truncated,
        "data": data,
    }

"""JSON-ready payload builders for REST and WebSocket frames.

Level arrays are ``[price, qty, cumulative_qty, is_wall]`` (is_wall is 0/1) so the UI can
draw depth bars without recomputing. All payloads are plain dicts; NaN/inf never leave the
process (orjson serializes them as null, and builders emit None for missing values).
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from app.analytics.features import FeatureSnapshot
from app.analytics.imbalance import Level
from app.exchanges.binance.models import AggTrade


def levels_with_cumulative(
    levels: list[Level], depth: int, wall_prices: set[float] | None = None
) -> list[list[float]]:
    walls = wall_prices or set()
    out: list[list[float]] = []
    cum = 0.0
    for price, qty in levels[:depth]:
        cum += qty
        out.append([price, qty, cum, 1 if price in walls else 0])
    return out


def book_payload(
    symbol: str,
    ts_ms: int,
    seq: int,
    last_update_id: int | None,
    bids: list[Level],
    asks: list[Level],
    depth: int,
    bid_walls: set[float] | None = None,
    ask_walls: set[float] | None = None,
) -> dict[str, Any]:
    b = levels_with_cumulative(bids, depth, bid_walls)
    a = levels_with_cumulative(asks, depth, ask_walls)
    best_bid = bids[0][0] if bids else None
    best_ask = asks[0][0] if asks else None
    return {
        "type": "book",
        "symbol": symbol,
        "ts_ms": ts_ms,
        "seq": seq,
        "last_update_id": last_update_id,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "mid": (best_bid + best_ask) / 2 if best_bid is not None and best_ask is not None else None,
        "spread": best_ask - best_bid if best_bid is not None and best_ask is not None else None,
        "bids": b,
        "asks": a,
        "max_qty": max([lv[1] for lv in b + a], default=0.0),
        "max_cum": max(b[-1][2] if b else 0.0, a[-1][2] if a else 0.0),
    }


def _wall(w) -> dict[str, float]:
    return {"price": w.price, "qty": w.qty, "ratio": w.ratio, "distance_bps": w.distance_bps}


def analytics_payload(symbol: str, seq: int, snap: FeatureSnapshot) -> dict[str, Any]:
    p = snap.pressure
    liq = snap.liquidity
    return {
        "type": "analytics",
        "symbol": symbol,
        "ts_ms": snap.ts_ms,
        "seq": seq,
        "features": dict(snap.features),
        "pressure": {
            "direction": p.direction,
            "score": p.score,
            "strength": p.strength,
            "quality": p.quality,
            "labels": list(p.labels),
            "contributions": {k: asdict(v) for k, v in p.contributions.items()},
            "note": "Uncalibrated rule-based score; not a probability or a trading signal.",
        },
        "signals": {
            "absorption": asdict(snap.absorption) if snap.absorption else None,
            "sweep": asdict(snap.sweep) if snap.sweep else None,
            "flags": list(snap.flags),
        },
        "liquidity": None
        if liq is None
        else {
            "unusual": list(liq.unusual),
            "bid_walls": [_wall(w) for w in liq.bid_walls],
            "ask_walls": [_wall(w) for w in liq.ask_walls],
            "persistent_bid_walls": [_wall(w) for w in liq.persistent_bid_walls],
            "persistent_ask_walls": [_wall(w) for w in liq.persistent_ask_walls],
            "bid_concentration": liq.bid_concentration,
            "ask_concentration": liq.ask_concentration,
            "bid_change": asdict(liq.bid_change) if liq.bid_change else None,
            "ask_change": asdict(liq.ask_change) if liq.ask_change else None,
            "migration_bps": liq.migration_bps,
        },
    }


def trade_dict(t: AggTrade) -> dict[str, Any]:
    return {
        "id": t.trade_id,
        "price": t.price,
        "qty": t.quantity,
        "side": t.aggressor.value,
        "ts_ms": t.trade_time_ms,
    }


def status_payload(
    symbol: str, ts_ms: int, seq: int, sync_state: str, extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {
        "type": "status",
        "symbol": symbol,
        "ts_ms": ts_ms,
        "seq": seq,
        "sync_state": sync_state,
        "book_valid": sync_state == "synced",
        **(extra or {}),
    }


def heatmap_payload(
    symbol: str,
    ts_ms: int,
    seq: int,
    mid: float,
    bucket: float,
    bids: list[Level],
    asks: list[Level],
) -> dict[str, Any]:
    """One liquidity-heatmap column: displayed qty summed per price bucket (lower bound)."""
    return {
        "type": "heatmap",
        "symbol": symbol,
        "ts_ms": ts_ms,
        "seq": seq,
        "mid": mid,
        "bucket": bucket,
        "bids": [[p, q] for p, q in bids],
        "asks": [[p, q] for p, q in asks],
    }

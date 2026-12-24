"""Strategy Lab research API. Research only: never places orders. Unauthenticated."""

from __future__ import annotations

import json
import re
import threading
import uuid
from dataclasses import asdict

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.storage.reader import read_stream
from app.strategy_lab.core import STRATEGIES, Config, replay
from app.strategy_lab.coverage import blocks, coverage
from app.strategy_lab.events import EventConfig
from app.strategy_lab.live import LiveSession

router = APIRouter(prefix="/strategy-lab", tags=["strategy-lab"])
_busy = threading.Lock()
_RUN_ID = re.compile(r"[0-9a-f]{32}")
PARAMS = ("cooldown_ms", "persist_ms", "window_ms", "obi_levels", "obi_threshold",
          "ofi_threshold", "delta_threshold", "min_volume", "mlofi_levels", "mlofi_decay",
          "mlofi_threshold", "mlofi_min_agree", "micro_levels", "micro_threshold_bps",
          "momentum_bps", "random_mean_ms")


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    qty: float = Field(0.01, gt=0, le=100)
    fee_rate: float | None = Field(None, ge=0, le=0.01)
    entry_latency_ms: int = Field(100, ge=0, le=10_000)
    exit_latency_ms: int = Field(100, ge=0, le=10_000)
    horizons_s: list[int] = Field([1, 3, 5, 10], min_length=1, max_length=6)
    start_ms: int | None = Field(None, ge=0)
    end_ms: int | None = Field(None, ge=0)
    strategies: list[str] = Field(default_factory=list, max_length=11)
    params: dict[str, float] = Field(default_factory=dict)
    events: dict[str, float] = Field(default_factory=dict)


def _overrides(given: dict[str, float], defaults: object, allowed: tuple[str, ...]) -> dict:
    out = {}
    for key, value in given.items():
        if key not in allowed or not 0 < value <= 1_000_000:
            raise ValueError(f"invalid parameter: {key}")
        whole = isinstance(getattr(defaults, key), int)
        if whole and not value.is_integer():
            raise ValueError(f"{key} must be a whole number")
        out[key] = int(value) if whole else value
    return out


def _config(body: RunRequest) -> Config:
    if set(body.strategies) - set(STRATEGIES):
        raise ValueError("unknown strategy")
    args = body.model_dump(exclude={"start_ms", "end_ms", "strategies", "params", "events"})
    args["horizons_s"] = tuple(sorted(set(args["horizons_s"])))
    return Config(
        **args, **_overrides(body.params, Config(), PARAMS), strategies=tuple(body.strategies),
        events=EventConfig(**_overrides(body.events, EventConfig(), tuple(asdict(EventConfig())))),
    )


def _root(request: Request):
    return request.app.state.settings.data_dir


def _load(request: Request, run_id: str) -> dict:
    path = _root(request) / "research" / "strategy_lab" / f"{run_id}.json"
    if not _RUN_ID.fullmatch(run_id) or not path.is_file():
        raise HTTPException(404, "run not found")
    return json.loads(path.read_text())


@router.get("/catalog")
def catalog() -> dict:
    return {"strategies": STRATEGIES, "defaults": asdict(Config())}


@router.get("/coverage")
def data_coverage(request: Request) -> dict:
    return coverage(_root(request) / "raw")


@router.post("/runs", status_code=201)
def create_run(body: RunRequest, request: Request) -> dict:
    if any(not 1 <= h <= 600 for h in body.horizons_s):
        raise HTTPException(422, "horizons must be 1-600 seconds")
    if not _busy.acquire(blocking=False):
        raise HTTPException(409, "a backtest is already running")
    try:
        result = replay(_root(request) / "raw", _config(body), body.start_ms, body.end_ms)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    finally:
        _busy.release()
    run_id = uuid.uuid4().hex
    folder = _root(request) / "research" / "strategy_lab"
    folder.mkdir(parents=True, exist_ok=True)
    result["range"] = {"start_ms": body.start_ms, "end_ms": body.end_ms}
    with (folder / f"{run_id}.json").open("x") as fh:
        json.dump(result, fh, allow_nan=False)
    return {"run_id": run_id, "summary": result["summary"], "stats": result["stats"]}


@router.get("/preflight")
def preflight(request: Request, start_ms: int, end_ms: int) -> dict:
    if end_ms <= start_ms:
        raise HTTPException(422, "end must be after start")
    root = _root(request) / "raw"
    found = [b for b in blocks(root) if b["end_ms"] > start_ms and b["start_ms"] < end_ms]
    covered = sum(min(b["end_ms"], end_ms) - max(b["start_ms"], start_ms) for b in found)
    cfg = EventConfig()
    need = cfg.window_ms * (cfg.baseline_windows + 1)
    have = max(0, start_ms - found[0]["start_ms"]) if found else 0
    trades = read_stream(root, "trades", "BTCUSDT", start_ms, end_ms).height if found else 0
    warnings = []
    if covered < end_ms - start_ms:
        warnings.append("part of the range has no recorded depth")
    if len(found) > 1:
        warnings.append("range crosses a collection gap; state resets there")
    if have < need:
        warnings.append("short warm-up: early signals in this range may be missing")
    if found and not trades:
        warnings.append("no trades: E005-E009 cannot signal")
    return {"depth_coverage": covered / (end_ms - start_ms), "blocks": len(found),
            "trades": trades, "warmup_ms": have, "warmup_needed_ms": need,
            "warnings": warnings}


@router.get("/blocks")
def collection_blocks(request: Request) -> list[dict]:
    return blocks(_root(request) / "raw")


def _pipeline(request: Request):
    runtime = getattr(request.app.state, "runtime", None)
    symbol = runtime.get("BTCUSDT") if runtime else None
    if symbol is None:
        raise HTTPException(503, "live BTCUSDT collector is not running")
    return symbol.collector.pipeline


# Live routes are async so they run on the event loop, the same thread as ingestion.
@router.post("/live", status_code=201)
async def start_live(request: Request, strategies: str = "") -> dict:
    chosen = tuple(s for s in strategies.split(",") if s)
    if set(chosen) - set(STRATEGIES):
        raise HTTPException(422, "unknown strategy")
    pipeline = _pipeline(request)
    session = LiveSession(pipeline, chosen)
    request.app.state.live = session
    pipeline.tap = session.on_event
    return session.state()


@router.get("/live")
async def live_state(request: Request) -> dict:
    session = getattr(request.app.state, "live", None)
    return session.state() if session else {"status": "stopped", "prices": [], "signals": []}


@router.post("/live/stop")
async def stop_live(request: Request) -> dict:
    if getattr(request.app.state, "live", None):
        _pipeline(request).tap = None
        request.app.state.live = None
    return {"status": "stopped"}


@router.get("/runs/{run_id}/signals")
def signal_list(run_id: str, request: Request) -> list[dict]:
    return _load(request, run_id)["signals"][:20000]


@router.get("/runs")
def history(request: Request) -> list[dict]:
    files = (_root(request) / "research" / "strategy_lab").glob("*.json")
    return [{"run_id": f.stem, "created": f.stat().st_mtime}
            for f in sorted(files, key=lambda f: f.stat().st_mtime, reverse=True)]


@router.get("/runs/{run_id}")
def run_detail(run_id: str, request: Request) -> dict:
    result = _load(request, run_id)
    step = max(1, len(result.get("prices", [])) // 5000)
    result["prices"] = result.get("prices", [])[::step]
    return {k: v for k, v in result.items() if k not in ("signals", "trades")}


@router.get("/runs/{run_id}/trades")
def trades(run_id: str, request: Request, strategy: str | None = None,
           offset: int = 0, limit: int = 100) -> dict:
    rows = [t for t in _load(request, run_id)["trades"]
            if strategy is None or t["strategy"] == strategy]
    offset, limit = max(offset, 0), min(max(limit, 1), 500)
    return {"total": len(rows), "items": rows[offset:offset + limit]}


@router.get("/runs/{run_id}/signals/{signal_id}")
def signal_detail(run_id: str, signal_id: int, request: Request) -> dict:
    result = _load(request, run_id)
    found = [s for s in result["signals"] if s["id"] == signal_id]
    if not found:
        raise HTTPException(404, "signal not found")
    linked = [t for t in result["trades"] if t["signal_id"] == signal_id]
    return {"signal": found[0], "trades": linked}

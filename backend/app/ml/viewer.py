"""Label explorer server and synthetic demo data.

``serve`` exposes ONLY the read-only label endpoints: unlike ``python -m app`` it opens no
exchange connection and captures nothing.
"""

from __future__ import annotations

from pathlib import Path

from app.config.settings import Settings, get_settings
from app.ml.config import ImpulseLabelConfig, LabelConfig, ReplayConfig
from app.ml.label_view import SIMULATED_MARKER
from app.ml.pipeline import impulse_label_run, label_run, replay_symbol
from app.storage.schemas import baseline_row, depth_row, trade_row
from app.storage.writer import ParquetStreamWriter

DEMO_SYMBOL = "DEMOUSDT"


def create_viewer_app(settings: Settings):
    from fastapi import FastAPI

    from app.api.routes import labels

    app = FastAPI(title="Label explorer (read-only)")
    app.state.settings = settings
    app.include_router(labels.router, prefix="/api/v1")
    return app


def serve(data_dir: Path, host: str = "127.0.0.1", port: int = 8000) -> None:
    import uvicorn

    settings = get_settings().model_copy(update={"data_dir": Path(data_dir)})
    uvicorn.run(create_viewer_app(settings), host=host, port=port)


def make_demo_data(data_dir: Path, minutes: float = 15.0, seed: int = 7) -> dict:
    """SYNTHETIC random-walk market -> raw capture -> replay -> labels. It exists only to
    show how labelling works; it says nothing about real markets. Never train on it."""
    from app.exchanges.binance.models import DepthEvent
    from app.exchanges.binance.parser import parse_snapshot, parse_stream_message
    from tools.fake_exchange import SimExchange

    data_dir = Path(data_dir)
    raw = data_dir / "raw"
    if raw.exists() and any(raw.iterdir()):
        raise RuntimeError(
            f"{raw} already holds data; demo data must go in a new, empty directory")
    raw.mkdir(parents=True, exist_ok=True)
    (raw / SIMULATED_MARKER).write_text("synthetic demo data, not market data\n", "utf-8")
    clock = [1_700_000_000_000]
    # low price with a 0.1 tick, so that single ticks are visible in basis points
    sim = SimExchange(DEMO_SYMBOL, mid=2_000.0, tick=0.1, seed=seed, clock_ms=lambda: clock[0])
    writers = {s: ParquetStreamWriter(raw, s, 10**9) for s in ("depth", "trades", "baselines")}
    for i in range(int(minutes * 600)):
        clock[0] += 100
        for _, frame in sim.step(0.1):
            event = parse_stream_message(frame, clock[0] * 1_000_000)
            if isinstance(event, DepthEvent):
                writers["depth"].add(depth_row(event, "binance_usdm"))
            else:
                writers["trades"].add(trade_row(event, "binance_usdm"))
        if i == 0:
            snap = parse_snapshot(sim.snapshot(1000), DEMO_SYMBOL)
            writers["baselines"].add(baseline_row(snap, "binance_usdm", clock[0] * 1_000_000))
    for w in writers.values():
        w.flush()
    run = replay_symbol(data_dir, DEMO_SYMBOL, ReplayConfig())
    summary = label_run(data_dir / "ml", run["run_id"], LabelConfig())
    impulse = impulse_label_run(data_dir / "ml", run["run_id"], ImpulseLabelConfig())
    return {"run_id": run["run_id"], "label_id": summary["label_config_id"],
            "per_horizon_ms": summary["per_horizon_ms"],
            "impulse_label_id": impulse["label_config_id"],
            "impulse_outcomes": impulse["outcomes"]}

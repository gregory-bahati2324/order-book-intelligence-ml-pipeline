"""Live adapter: feeds the collector's events and synced book to the same strategies."""

from __future__ import annotations

import time

from app.exchanges.binance.models import DepthEvent
from app.strategy_lab.core import Backtest, Config


class LiveSession(Backtest):
    """Signals only (no fills). Runs inline in the ingestion thread and never raises."""

    def __init__(self, pipeline, strategies: tuple[str, ...]):
        super().__init__(Config(horizons_s=(), strategies=strategies))
        self.pipeline = pipeline
        self.sync = pipeline.manager  # reuse the collector's book, no second rebuild
        self.error: str | None = None
        self.max_ms = 0.0

    def on_event(self, event) -> None:
        if self.error:
            return
        t0 = time.perf_counter()
        try:
            if self.sync.synced_book() is None:
                if self.started is not None:
                    self._reset()
            elif isinstance(event, DepthEvent):
                self._book(event.recv_time_ns)
            else:
                self.trade(event.recv_time_ns, event)
            del self.signals[:-500], self.prices[:-900]
        except Exception as exc:  # collection must continue
            self.error = repr(exc)
        self.max_ms = max(self.max_ms, (time.perf_counter() - t0) * 1000)

    def state(self) -> dict:
        if self.error:
            status = "stopped: strategy error"
        elif self.sync.synced_book() is None:
            status = "waiting for synchronized order book"
        elif not self.prices or time.time() * 1000 - self.prices[-1][0] > 5000:
            status = "stale"
        elif self.last_ns - self.started < 11_000_000_000 if self.started else True:
            status = "warming up"
        else:
            status = "live"
        return {"status": status, "error": self.error, "max_eval_ms": round(self.max_ms, 2),
                "prices": list(self.prices), "signals": list(self.signals)}

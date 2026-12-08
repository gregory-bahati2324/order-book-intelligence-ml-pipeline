"""Synthetic historical event streams for the offline pipeline tests (no network)."""

from __future__ import annotations

import random

from app.analytics.extended import ExtendedConfig
from app.analytics.features import FeatureConfig
from app.exchanges.binance.models import AggTrade, DepthEvent, DepthSnapshot
from app.ml.config import ReplayConfig
from app.ml.replay import Baseline, ReplayEngine
from app.orderbook.engine import OrderBook

T0 = 1_700_000_000_000


def small_config(**kw) -> ReplayConfig:
    feats = FeatureConfig(baseline_min_span_ms=2_000, extended=ExtendedConfig(levels=100))
    return ReplayConfig(**{"warmup_ms": 30_000, "features": feats, **kw})


class Market:
    """Seeded random-walk book emitting contiguous diffs and consecutive trade ids."""

    def __init__(self, seed: int = 3, symbol: str = "BTCUSDT", start_ms: int = T0) -> None:
        self.rng = random.Random(seed)
        self.symbol = symbol
        self.mid_tick = 100_000
        self.book = OrderBook()
        self.u = 1_000
        self.trade_id = 0
        self.t = start_ms
        self.depths: list[DepthEvent] = []
        self.trades: list[AggTrade] = []
        self.baselines: list[Baseline] = []
        bids, asks = self._ladder()
        self.book.load(bids, asks)

    def _ladder(self):
        q = lambda: round(self.rng.uniform(0.5, 5), 3)  # noqa: E731
        return (
            [(round((self.mid_tick - 1 - i) * 0.1, 1), q()) for i in range(60)],
            [(round((self.mid_tick + 1 + i) * 0.1, 1), q()) for i in range(60)],
        )

    def baseline(self) -> None:
        """REST snapshot as Binance serves it: lastUpdateId falls inside a streamed event."""
        if not self.depths:
            self.step()
        snap = DepthSnapshot(
            self.symbol, self.u, 0, 0, tuple(self.book.top_bids(1000)),
            tuple(self.book.top_asks(1000)),
        )
        self.baselines.append(Baseline((self.t + 5) * 1_000_000, snap))

    def step(self) -> None:
        self.t += 100
        if self.rng.random() < 0.7:
            for _ in range(self.rng.randint(1, 3)):
                self.trade_id += 1
                buy = self.rng.random() < 0.5
                px = (self.book.best_ask if buy else self.book.best_bid)[0]
                self.trades.append(AggTrade(
                    self.symbol, self.trade_id, px, round(self.rng.uniform(0.01, 2), 3),
                    self.t - 30, self.t - 20, not buy, (self.t - 15) * 1_000_000,
                ))
        if self.rng.random() < 0.25:
            self.mid_tick += self.rng.choice([-2, -1, 1, 2])
        bids, asks = self._ladder()
        new = OrderBook()
        new.load(bids, asks)
        diff_b = [(p, 0.0) for p, _ in self.book.top_bids(1000) if new.qty_at("bid", p) == 0]
        diff_a = [(p, 0.0) for p, _ in self.book.top_asks(1000) if new.qty_at("ask", p) == 0]
        changed_b = [(p, q) for p, q in bids if self.book.qty_at("bid", p) == 0
                     or self.rng.random() < 0.15]
        changed_a = [(p, q) for p, q in asks if self.book.qty_at("ask", p) == 0
                     or self.rng.random() < 0.15]
        b, a = tuple(diff_b + changed_b), tuple(diff_a + changed_a)
        self.book.apply(b, a)
        prev, self.u = self.u, self.u + self.rng.randint(1, 3)
        self.depths.append(DepthEvent(
            self.symbol, self.t, self.t - 2, prev + 1, self.u, prev, b, a,
            (self.t + 3) * 1_000_000,
        ))

    @classmethod
    def run(cls, steps: int, seed: int = 3, **kw) -> Market:
        m = cls(seed, **kw)
        m.baseline()
        for _ in range(steps):
            m.step()
        return m


def replay(market: Market, cfg=None, depths=None, trades=None, baselines=None,
           exclusions=(), chunk_ms: int | None = None):
    engine = ReplayEngine(
        market.symbol, cfg or small_config(),
        market.baselines if baselines is None else baselines, exclusions,
    )
    depths = market.depths if depths is None else depths
    trades = market.trades if trades is None else trades
    if chunk_ms is None:
        engine.feed(depths, trades)
    else:
        lo = T0
        while lo <= market.t:
            hi = lo + chunk_ms
            engine.feed([d for d in depths if lo <= d.event_time_ms < hi],
                        [t for t in trades if lo <= t.event_time_ms < hi])
            lo = hi
        engine.feed([d for d in depths if d.event_time_ms >= lo],
                    [t for t in trades if t.event_time_ms >= lo])
    engine.finish()
    return engine, engine.take_output()


def valid_observations(out):
    end = {s.segment_id: s.valid_end_ms for s in out.segments}
    return [o for o in out.observations if o.ts_ms <= end[o.segment_id]]


def fingerprint(out):
    return repr((
        [(o.ts_ms, o.segment_id, o.mid, o.warm, o.values) for o in out.observations],
        [(p.segment_id, p.ts_ms, p.mid) for p in out.path],
        out.segments,
    ))

"""Deterministic historical replay (pure: no disk, network, clock or randomness).

It reuses the live ``OrderBookSynchronizer`` (Futures continuity rules) and the live
``FeatureEngine``; there is no second book or feature implementation.

Event ordering policy
---------------------
* Depth events are processed in exchange SEQUENCE order (final_update_id ``u``);
  aggregate trades in ``trade_id`` order.
* The two streams are merged on *availability time*: the exchange event time ``E``, made
  non-decreasing within each stream (stored timestamps are never altered).
* At equal availability time trades come BEFORE depth, so the book diff that reflects an
  execution can see it when splitting liquidity decreases into executed/withdrawn.
* As in the live service, the engine is given ``trade_time_ms`` for trades and the event
  time for books. A trade becomes visible only at its event time, never earlier.
* Grid observation ``t`` includes every event with availability <= t and nothing later.

Segments
--------
A segment is a stretch of continuous, trustworthy data. Each gets a fresh FeatureEngine,
so no calculation bridges a gap. It ends on: depth sequence gap, invalid or crossed book,
missing aggregate trades, a recorded storage-loss window, or end of data. ``valid_end_ms``
is the last instant known to be good; consumers MUST ignore anything later. (Whether data
is good is learned from the next event; that is quality filtering and never enters a
feature.)
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from app.analytics.features import FeatureEngine
from app.exchanges.binance.models import AggTrade, DepthEvent, DepthSnapshot, Side
from app.ml.config import ReplayConfig
from app.ml.feature_schema import check_engine_keys, feature_specs
from app.orderbook.synchronizer import Action, OrderBookSynchronizer, SyncState


@dataclass(frozen=True, slots=True)
class Baseline:
    recv_time_ns: int
    snapshot: DepthSnapshot


@dataclass(frozen=True, slots=True)
class Exclusion:
    start_ms: int
    end_ms: int
    reason: str


@dataclass(slots=True)
class Observation:
    ts_ms: int
    segment_id: int
    last_update_id: int
    book_event_ms: int
    book_recv_ns: int
    book_age_ms: int
    mid: float
    best_bid: float
    best_ask: float
    spread_bps: float
    warm: bool
    flags: str
    values: list[float]  # feature_specs order; NaN = missing


@dataclass(frozen=True, slots=True)
class PathPoint:
    segment_id: int
    ts_ms: int
    mid: float


@dataclass(frozen=True, slots=True)
class Segment:
    segment_id: int
    start_ms: int
    ready_ms: int  # when the live system could first have held this book
    valid_end_ms: int
    end_reason: str


@dataclass
class ReplayOutput:
    observations: list[Observation]
    path: list[PathPoint]
    segments: list[Segment]


@dataclass(slots=True)
class _Open:
    segment_id: int
    start_ms: int
    ready_ms: int
    engine: FeatureEngine
    last_depth_ms: int
    last_recv_ns: int
    last_u: int
    next_grid: int
    best_bid: float = 0.0
    best_ask: float = 0.0
    baseline_lo: float = 0.0  # price range covered by the REST baseline
    baseline_hi: float = math.inf


def _bad_levels(ev: DepthEvent) -> bool:
    return any(
        not (math.isfinite(p) and math.isfinite(q) and p > 0 and q >= 0)
        for side in (ev.bids, ev.asks)
        for p, q in side
    )


class ReplayEngine:
    def __init__(
        self,
        symbol: str,
        cfg: ReplayConfig,
        baselines: Sequence[Baseline] = (),
        exclusions: Sequence[Exclusion] = (),
    ) -> None:
        self.symbol = symbol
        self.cfg = cfg
        self.specs = feature_specs(cfg.features)
        self._names = [s.name for s in self.specs]
        self._checked_keys: set[str] = set()
        self.sync = OrderBookSynchronizer(symbol)
        self.sync.start()
        self.set_baselines(baselines)
        self._bi = 0
        self._pending_baseline: Baseline | None = None
        self._excl = sorted(exclusions, key=lambda e: (e.start_ms, e.end_ms))
        self._ei = 0
        self._excluded = False
        self._seg: _Open | None = None
        self._next_segment_id = 0
        self._clock = 0
        self._depth_avail = 0
        self._trade_avail = 0
        self._max_u = -1
        self._last_trade_id: int | None = None
        self._last_trade_avail = 0
        self._baseline_range = (0.0, math.inf, 0)
        self.stats: Counter[str] = Counter()
        self._out = ReplayOutput([], [], [])
        self.finished = False

    def set_baselines(self, baselines: Sequence[Baseline]) -> None:
        self._baselines = sorted(
            baselines, key=lambda b: (b.recv_time_ns, b.snapshot.last_update_id)
        )

    def __getstate__(self) -> dict:
        state = dict(self.__dict__)
        state["_baselines"] = []  # re-attached from storage on resume (set_baselines)
        return state

    # --------------------------------------------------------------------- input

    def feed(self, depths: Sequence[DepthEvent], trades: Sequence[AggTrade]) -> None:
        """Process one batch. Batches must be chronological and not overlap in time."""
        if self.finished:
            raise RuntimeError("replay already finished")
        merged: list[tuple[int, int, int, object]] = []
        for t in sorted(trades, key=lambda t: t.trade_id):
            if t.event_time_ms < self._trade_avail:
                self.stats["trade_time_non_monotonic"] += 1
            self._trade_avail = max(self._trade_avail, t.event_time_ms)
            merged.append((self._trade_avail, 0, t.trade_id, t))
        for d in sorted(depths, key=lambda d: d.final_update_id):
            if d.event_time_ms < self._depth_avail:
                self.stats["depth_time_non_monotonic"] += 1
            self._depth_avail = max(self._depth_avail, d.event_time_ms)
            merged.append((self._depth_avail, 1, d.final_update_id, d))
        merged.sort(key=lambda m: m[:3])
        for avail, kind, _, ev in merged:
            self._clock = max(self._clock, avail)
            self._advance(self._clock)
            if kind == 0:
                self._on_trade(self._clock, ev)
            else:
                self._on_depth(self._clock, ev)

    def finish(self) -> None:
        if self.finished:
            return
        if self._seg is not None:
            self._emit_grid(self._seg.last_depth_ms + 1)
            self._close("end_of_data", self._seg.last_depth_ms)
        if self.sync.needs_snapshot and self._bi >= len(self._baselines):
            self.stats["ended_without_usable_baseline"] += 1
        self.finished = True

    def take_output(self) -> ReplayOutput:
        out, self._out = self._out, ReplayOutput([], [], [])
        return out

    # -------------------------------------------------------------------- events

    def _on_depth(self, now: int, ev: DepthEvent) -> None:
        self.stats["depth_events"] += 1
        if ev.final_update_id <= self._max_u:
            self.stats["depth_duplicates"] += 1
            return
        self._max_u = ev.final_update_id
        if _bad_levels(ev):
            self.stats["depth_invalid_values"] += 1
            self._drop_book("invalid_depth_values")
            return
        was_synced = self.sync.state is SyncState.SYNCED
        action = self.sync.on_event(ev)
        if action is Action.APPLIED:
            self._applied(now, ev)
            return
        if action is Action.SYNCED:
            self._bridged(now, ev)
            return
        if action is Action.NEED_SNAPSHOT:
            if was_synced:
                self.stats["depth_sequence_gaps"] += 1
                self._close("depth_sequence_gap")
            self._supply_baseline(now, ev)
        if self.sync.state is not SyncState.SYNCED:
            self.stats["depth_events_without_book"] += 1

    def _supply_baseline(self, now: int, ev: DepthEvent) -> None:
        while self.sync.needs_snapshot and self._bi < len(self._baselines):
            base = self._baselines[self._bi]
            self._bi += 1
            action = self.sync.on_snapshot(base.snapshot)
            if action is Action.NEED_SNAPSHOT:
                self.stats["baselines_unusable"] += 1
                continue
            self._pending_baseline = base
            if action is Action.SYNCED:
                self._bridged(now, ev)

    def _bridged(self, now: int, ev: DepthEvent) -> None:
        self.stats["synchronizations"] += 1
        base = self._pending_baseline
        assert base is not None
        snap = base.snapshot
        lo = min((p for p, _ in snap.bids), default=0.0)
        hi = max((p for p, _ in snap.asks), default=math.inf)
        self._baseline_range = (lo, hi, base.recv_time_ns // 1_000_000)
        self._open(now, ev)

    def _applied(self, now: int, ev: DepthEvent) -> None:
        if self._seg is None:
            self._open(now, ev)
            return
        book = self.sync.synced_book()
        assert book is not None
        if book.best_bid is None or book.best_ask is None or book.is_crossed:
            self._bad_book()
            return
        self._apply_to_segment(now, ev, book)

    def _open(self, now: int, ev: DepthEvent) -> None:
        if self._excluded:
            return
        book = self.sync.synced_book()
        assert book is not None
        if book.best_bid is None or book.best_ask is None or book.is_crossed:
            self._bad_book()
            return
        c = self.cfg.cadence_ms
        lo, hi, ready = self._baseline_range
        self._seg = _Open(
            self._next_segment_id,
            now,
            ready,
            FeatureEngine(self.cfg.features),
            now,
            ev.recv_time_ns,
            ev.final_update_id,
            -(-now // c) * c,
            baseline_lo=lo,
            baseline_hi=hi,
        )
        self._next_segment_id += 1
        self._apply_to_segment(now, ev, book)

    def _apply_to_segment(self, now: int, ev: DepthEvent, book) -> None:
        seg = self._seg
        assert seg is not None
        seg.engine.on_order_book(now, book)
        seg.last_depth_ms = now
        seg.last_recv_ns = ev.recv_time_ns
        seg.last_u = self.sync.last_update_id or ev.final_update_id
        seg.best_bid, seg.best_ask = book.best_bid[0], book.best_ask[0]
        self._out.path.append(PathPoint(seg.segment_id, now, (seg.best_bid + seg.best_ask) / 2))
        self.stats["depth_events_applied"] += 1

    def _bad_book(self) -> None:
        self.stats["crossed_or_empty_book"] += 1
        self._drop_book("crossed_or_empty_book")

    def _drop_book(self, reason: str) -> None:
        self._close(reason)
        self.sync.start()  # discard the book; the next usable baseline restores it

    def _on_trade(self, now: int, t: AggTrade) -> None:
        self.stats["trades"] += 1
        if self._last_trade_id is not None and t.trade_id <= self._last_trade_id:
            self.stats["trade_duplicates"] += 1
            return
        valid = math.isfinite(t.price) and math.isfinite(t.quantity)
        valid = valid and t.price > 0 and t.quantity > 0
        missing = (
            0 if self._last_trade_id is None or not self.cfg.check_trade_gaps
            else t.trade_id - self._last_trade_id - 1
        )
        previous = self._last_trade_avail
        self._last_trade_id = t.trade_id
        if not valid:
            self.stats["trade_invalid_values"] += 1
            self._close("invalid_trade", previous)
            return
        self._last_trade_avail = now
        if missing > 0:
            self.stats["trade_id_gaps"] += 1
            self.stats["trades_missing"] += missing
            self._close("missing_trades", previous)
            return
        if self._seg is not None:
            self.stats["trades_applied"] += 1
            self._seg.engine.on_trade(
                t.trade_time_ms, t.price, t.quantity, t.aggressor is Side.BUY
            )
        else:
            self.stats["trades_without_book"] += 1  # arrived while no segment was open

    # ---------------------------------------------------------------------- time

    def _advance(self, now: int) -> None:
        """Move the clock to ``now`` (before the event at ``now`` is applied)."""
        while self._ei < len(self._excl):
            e = self._excl[self._ei]
            if now < e.start_ms:
                break
            if self._seg is not None:
                self._emit_grid(e.start_ms)
                self._close(e.reason, e.start_ms - 1)
            if now <= e.end_ms:
                self._excluded = True
                return
            self._ei += 1
        self._excluded = False
        if self._seg is not None:
            self._emit_grid(now)

    def _emit_grid(self, before: int) -> None:
        seg = self._seg
        assert seg is not None
        c = self.cfg.cadence_ms
        while seg.next_grid < before:
            t = seg.next_grid
            if t - seg.last_depth_ms > self.cfg.max_book_age_ms:
                skipped = (before - 1 - t) // c + 1
                self.stats["grid_points_stale_book"] += skipped
                seg.next_grid = t + skipped * c
                return
            self._observe(seg, t)
            seg.next_grid = t + c

    def _observe(self, seg: _Open, t: int) -> None:
        snap = seg.engine.snapshot(t)
        if snap is None:
            return
        f = snap.features
        if not f.keys() <= self._checked_keys:
            check_engine_keys(f.keys(), self.specs)
            self._checked_keys |= f.keys()
        values = []
        for name in self._names:
            v = f.get(name)
            values.append(math.nan if v is None or not math.isfinite(v) else float(v))
        flags = list(snap.flags)
        mid = f["mid"]
        x = self.cfg.features.extended
        if x is not None:
            widest = max(x.bands_bps) / 1e4
            if mid * (1 - widest) < seg.baseline_lo or mid * (1 + widest) > seg.baseline_hi:
                flags.append("band_beyond_baseline_range")
        self._out.observations.append(
            Observation(
                t,
                seg.segment_id,
                seg.last_u,
                seg.last_depth_ms,
                seg.last_recv_ns,
                t - seg.last_depth_ms,
                mid,
                seg.best_bid,
                seg.best_ask,
                f["spread_bps"],
                # warm = every feature can be measured: the configured warm-up has elapsed,
                # the live system could have held this book, AND this segment's engine has
                # enough trade history for the absorption/sweep baseline.
                t - seg.start_ms >= self.cfg.warmup_ms
                and t >= seg.ready_ms
                and seg.engine.baseline_ready(t),
                ",".join(flags),
                values,
            )
        )
        self.stats["observations"] += 1

    def _close(self, reason: str, valid_end: int | None = None) -> None:
        seg = self._seg
        if seg is None:
            return
        end = seg.last_depth_ms if valid_end is None else min(valid_end, seg.last_depth_ms)
        self._out.segments.append(
            Segment(seg.segment_id, seg.start_ms, seg.ready_ms, end, reason)
        )
        self.stats[f"segment_end:{reason}"] += 1
        self.stats["valid_book_ms"] += max(0, end - seg.start_ms)
        self._seg = None

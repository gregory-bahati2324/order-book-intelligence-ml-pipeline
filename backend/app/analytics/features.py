"""Feature engine: one deterministic, stateful object that turns a stream of
(synchronized book states, aggressive trades) into analytics + a flat feature dict.

The SAME class is used by the live service, historical replay, and ML dataset generation,
so training features can never drift from serving features.

Usage contract
--------------
* Feed ``on_book`` with every applied book state (top levels, best first) and ``on_trade``
  with every aggTrade, in timestamp order. Timestamps are exchange milliseconds.
* Call ``snapshot(ts_ms)`` at the desired publication cadence.
* After a resync or reconnect call ``reset_book()``: previous-book state is meaningless
  across a gap, and OFI/liquidity diffs must not bridge it.
* Pure computation: no I/O, no clocks, no randomness -> identical inputs give identical
  outputs (tested). It must run OUTSIDE the ingestion hot path (separate task/queue).
* Absorption/sweep need a volume baseline; they stay silent until ``baseline_min_span_ms``
  of trade history exists.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from app.analytics.absorption import (
    AbsorptionConfig,
    AbsorptionSignal,
    SweepConfig,
    SweepSignal,
    detect_absorption,
    detect_sweep,
)
from app.analytics.extended import ExtendedConfig, ExtendedFeatures
from app.analytics.imbalance import (
    Level,
    imbalance_within_bps,
    multi_depth_imbalance,
    weighted_imbalance,
)
from app.analytics.liquidity import LiquidityTracker, LiquidityUpdate
from app.analytics.microprice import depth_weighted_microprice, microprice, microprice_deviation
from app.analytics.order_flow import OFIAccumulator, TopOfBook, TradeDelta
from app.analytics.pressure import (
    PressureConfig,
    PressureInputs,
    PressureReading,
    PressureTracker,
)
from app.analytics.spread import SpreadTracker, spread_abs, spread_bps
from app.utils.rolling import RollingWindow


@dataclass(frozen=True, slots=True)
class FeatureConfig:
    depths: tuple[int, ...] = (1, 5, 10, 20)
    liquidity_levels: int = 20
    windows_ms: tuple[int, ...] = (1_000, 5_000, 30_000)
    pressure_window_ms: int = 5_000
    momentum_window_ms: int = 5_000
    absorption_window_ms: int = 5_000
    baseline_window_ms: int = 300_000
    baseline_min_span_ms: int = 60_000
    spread_window_ms: int = 30_000
    obi_decay: float = 0.3
    obi_bps: float = 5.0
    wall_ratio: float = 3.0
    wall_min_age_ms: int = 5_000
    unusual_z: float = 4.0
    pressure: PressureConfig = field(default_factory=PressureConfig)
    absorption: AbsorptionConfig = field(default_factory=AbsorptionConfig)
    sweep: SweepConfig = field(default_factory=SweepConfig)
    extended: ExtendedConfig | None = None  # additional research features; off by default


@dataclass(slots=True)
class _Snap:
    ts: int
    mid: float
    bids: list[Level]
    asks: list[Level]
    bid_depth: float
    ask_depth: float


@dataclass(slots=True)
class FeatureSnapshot:
    ts_ms: int
    features: dict[str, float | None]
    pressure: PressureReading
    absorption: AbsorptionSignal | None
    sweep: SweepSignal | None
    liquidity: LiquidityUpdate | None
    flags: list[str]


class FeatureEngine:
    def __init__(self, cfg: FeatureConfig = FeatureConfig()) -> None:
        self.cfg = cfg
        self._n_levels = max(max(cfg.depths), cfg.liquidity_levels)
        wins = set(cfg.windows_ms) | {cfg.pressure_window_ms, cfg.absorption_window_ms}
        self._ofi = {w: OFIAccumulator(w) for w in wins}
        self._delta = {w: TradeDelta(w) for w in wins}
        self._spread = SpreadTracker(cfg.spread_window_ms)
        self._liq = LiquidityTracker(
            cfg.liquidity_levels, cfg.wall_ratio, cfg.wall_min_age_ms, cfg.unusual_z
        )
        self._pressure = PressureTracker(cfg.pressure)
        self._baseline = RollingWindow(cfg.baseline_window_ms)
        self._book_rate = RollingWindow(1_000)
        self._trade_rate = RollingWindow(1_000)
        w = cfg.pressure_window_ms
        kinds = ("added", "withdrawn", "executed")
        self._liq_roll = {(s, k): RollingWindow(w) for s in ("bid", "ask") for k in kinds}
        self._hist: deque[_Snap] = deque()
        self._hist_span = max(cfg.momentum_window_ms, cfg.absorption_window_ms) + 2_000
        self._exec_bid: dict[float, float] = {}
        self._exec_ask: dict[float, float] = {}
        self._first_trade_ts: int | None = None
        self._last_liq: LiquidityUpdate | None = None
        self._last_snap: _Snap | None = None
        self._ext = None if cfg.extended is None else ExtendedFeatures(cfg.extended)

    @property
    def book_levels_required(self) -> int:
        """How many levels per side callers should pass to ``on_book``."""
        ext = 0 if self.cfg.extended is None else self.cfg.extended.levels
        return max(self._n_levels, ext)

    def baseline_ready(self, ts_ms: int) -> bool:
        """True once ``baseline_min_span_ms`` of trade history exists in this engine. Until
        then absorption/sweep measurements are UNAVAILABLE (None), not zero. Replay uses this
        same definition for its ``warm`` flag so the two can never disagree."""
        return (
            self._first_trade_ts is not None
            and ts_ms - self._first_trade_ts >= self.cfg.baseline_min_span_ms
        )

    # --------------------------------------------------------------------- input

    def reset_book(self) -> None:
        for acc in self._ofi.values():
            acc.reset()
        self._liq.reset()
        self._pressure.reset()
        self._hist.clear()
        self._exec_bid.clear()
        self._exec_ask.clear()
        self._last_liq = None
        self._last_snap = None
        if self.cfg.extended is not None:
            self._ext = ExtendedFeatures(self.cfg.extended)

    def on_order_book(self, ts_ms: int, book) -> bool:  # book: app.orderbook.engine.OrderBook
        n = self.book_levels_required
        return self.on_book(ts_ms, book.top_bids(n), book.top_asks(n))

    def on_book(self, ts_ms: int, bids: list[Level], asks: list[Level]) -> bool:
        if not bids or not asks or bids[0][0] >= asks[0][0]:
            return False  # empty or crossed book: ignore rather than compute nonsense
        top = TopOfBook(bids[0][0], bids[0][1], asks[0][0], asks[0][1])
        for acc in self._ofi.values():
            acc.update(ts_ms, top)
        self._spread.update(ts_ms, top.bid_px, top.ask_px)
        self._book_rate.add(ts_ms, 1.0)
        liq = self._liq.update(ts_ms, bids, asks, self._exec_bid, self._exec_ask)
        self._exec_bid, self._exec_ask = {}, {}
        for side, ch in (("bid", liq.bid_change), ("ask", liq.ask_change)):
            if ch is not None:
                self._liq_roll[(side, "added")].add(ts_ms, ch.added)
                self._liq_roll[(side, "withdrawn")].add(ts_ms, ch.withdrawn)
                self._liq_roll[(side, "executed")].add(ts_ms, ch.executed)
        self._last_liq = liq
        n = self.cfg.depths[1] if len(self.cfg.depths) > 1 else self.cfg.depths[0]
        snap = _Snap(
            ts_ms,
            (top.bid_px + top.ask_px) / 2,
            bids[: self._n_levels],
            asks[: self._n_levels],
            sum(q for _, q in bids[:n]),
            sum(q for _, q in asks[:n]),
        )
        self._hist.append(snap)
        while self._hist and self._hist[0].ts < ts_ms - self._hist_span:
            self._hist.popleft()
        self._last_snap = snap
        if self._ext is not None:
            self._ext.on_book(ts_ms, bids, asks, liq)
        return True

    def on_trade(self, ts_ms: int, price: float, qty: float, is_buy: bool) -> None:
        for td in self._delta.values():
            td.add_trade(ts_ms, qty, is_buy)
        self._baseline.add(ts_ms, qty)
        self._trade_rate.add(ts_ms, 1.0)
        if self._first_trade_ts is None:
            self._first_trade_ts = ts_ms
        # aggressive sells consume bids, aggressive buys consume asks
        book = self._exec_ask if is_buy else self._exec_bid
        book[price] = book.get(price, 0.0) + qty
        if self._ext is not None:
            self._ext.on_trade(ts_ms, qty, is_buy)

    # -------------------------------------------------------------------- output

    def _snap_at(self, ts_ms: int) -> _Snap | None:
        """Latest history entry at or before ts_ms; None if history does not reach back."""
        found = None
        for s in self._hist:
            if s.ts <= ts_ms:
                found = s
            else:
                break
        return found

    def snapshot(self, ts_ms: int) -> FeatureSnapshot | None:
        cur = self._last_snap
        if cur is None:
            return None
        cfg = self.cfg
        bids, asks = cur.bids, cur.asks
        bb, bq = bids[0]
        ba, aq = asks[0]
        mid = cur.mid
        f: dict[str, float | None] = {
            "mid": mid,
            "best_bid": bb,
            "best_ask": ba,
            "bid_qty_1": bq,
            "ask_qty_1": aq,
            "spread": spread_abs(bb, ba),
            "spread_bps": spread_bps(bb, ba),
            "spread_change": self._spread.change,
            "spread_vol": self._spread.volatility,
            "microprice": microprice(bb, bq, ba, aq),
            "microprice_dev": microprice_deviation(bb, bq, ba, aq),
            "microprice_depth5": depth_weighted_microprice(bids, asks, 5),
        }
        obi = multi_depth_imbalance(bids, asks, cfg.depths)
        for n, v in obi.items():
            f[f"obi_{n}"] = v
        f["obi_weighted_10"] = weighted_imbalance(bids, asks, 10, cfg.obi_decay)
        f["obi_bps"] = imbalance_within_bps(bids, asks, mid, cfg.obi_bps)
        for w in sorted(self._ofi):
            f[f"ofi_{w}"] = self._ofi[w].value(ts_ms)
            f[f"ofi_scaled_{w}"] = self._ofi[w].scaled(ts_ms)
            td = self._delta[w]
            f[f"buy_vol_{w}"] = td.buy_volume(ts_ms)
            f[f"sell_vol_{w}"] = td.sell_volume(ts_ms)
            f[f"delta_{w}"] = td.delta(ts_ms)
            f[f"delta_ratio_{w}"] = td.delta_ratio(ts_ms)
            f[f"trades_{w}"] = float(td.trade_count(ts_ms))
        f["cvd"] = self._delta[cfg.pressure_window_ms].cvd
        self._book_rate.expire(ts_ms)
        self._trade_rate.expire(ts_ms)
        f["book_events_per_s"], f["trades_per_s"] = self._book_rate.sum, self._trade_rate.sum

        past_m = self._snap_at(ts_ms - cfg.momentum_window_ms)
        momentum = None if past_m is None else (mid - past_m.mid) / past_m.mid * 1e4
        f["momentum_bps"] = momentum

        liq = self._last_liq
        for (side, kind), win in self._liq_roll.items():
            win.expire(ts_ms)
            f[f"liq_{side}_{kind}_{cfg.pressure_window_ms}"] = win.sum
        if liq is not None:
            f["liq_migration_bps"] = liq.migration_bps
            f["bid_hhi"] = liq.bid_concentration["hhi"] if liq.bid_concentration else None
            f["ask_hhi"] = liq.ask_concentration["hhi"] if liq.ask_concentration else None
            f["bid_walls"] = float(len(liq.bid_walls))
            f["ask_walls"] = float(len(liq.ask_walls))

        absorption, sweep = self._detect_events(ts_ms, cur)

        pw = cfg.pressure_window_ms
        reading = self._pressure.update(
            ts_ms,
            PressureInputs(
                obi_1=obi.get(1),
                obi_5=obi.get(5),
                obi_10=obi.get(10),
                obi_20=obi.get(20),
                ofi_scaled=f[f"ofi_scaled_{pw}"],
                trade_delta_ratio=f[f"delta_ratio_{pw}"],
                trade_count=int(f[f"trades_{pw}"] or 0),
                momentum_bps=momentum,
                spread_bps=f["spread_bps"],
            ),
        )
        flags: list[str] = []
        if absorption:
            flags.append(absorption.side)
        if sweep:
            flags.append(sweep.side)
        if liq and liq.unusual:
            flags.extend(liq.unusual)
        reading.labels.extend(flags)
        if self._ext is not None:
            f.update(
                self._ext.features(
                    ts_ms,
                    f,
                    liq,
                    self._liq.wall_first_seen,
                    absorption,
                    sweep,
                    self.baseline_ready(ts_ms),
                )
            )
            f["pressure_score"] = None if reading.direction == "unavailable" else reading.score
            f["pressure_quality"] = (
                None if reading.direction == "unavailable" else reading.quality
            )
        return FeatureSnapshot(ts_ms, f, reading, absorption, sweep, liq, flags)

    def _detect_events(
        self, ts_ms: int, cur: _Snap
    ) -> tuple[AbsorptionSignal | None, SweepSignal | None]:
        cfg = self.cfg
        if not self.baseline_ready(ts_ms):
            return None, None
        self._baseline.expire(ts_ms)
        span = min(cfg.baseline_window_ms, ts_ms - self._first_trade_ts)
        baseline = self._baseline.sum * cfg.absorption_window_ms / span  # volume per window
        past = self._snap_at(ts_ms - cfg.absorption_window_ms)
        if past is None or baseline <= 0:
            return None, None
        td = self._delta[cfg.absorption_window_ms]
        buy, sell = td.buy_volume(ts_ms), td.sell_volume(ts_ms)
        move_bps = (cur.mid - past.mid) / past.mid * 1e4
        passive_before = passive_after = None
        if buy + sell > 0:
            if buy >= sell:
                passive_before, passive_after = past.ask_depth, cur.ask_depth
            else:
                passive_before, passive_after = past.bid_depth, cur.bid_depth
        absorption = detect_absorption(
            buy, sell, baseline, move_bps, passive_before, passive_after, cfg.absorption
        )
        sweep = detect_sweep(
            buy,
            sell,
            baseline,
            move_bps,
            past.asks,
            cur.asks[0][0],
            past.bids,
            cur.bids[0][0],
            cfg.sweep,
        )
        return absorption, sweep

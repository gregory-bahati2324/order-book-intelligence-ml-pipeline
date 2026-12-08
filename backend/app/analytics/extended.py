"""Additional order-flow features, owned and driven by ``FeatureEngine``.

This is NOT a second feature implementation: it is an optional part of the one engine
(``FeatureConfig.extended``), so live serving and historical replay share it exactly.
It is disabled by default, which leaves the live dashboard's feature set unchanged.

Formulas, units and windows are documented in ``docs/ml/FEATURE_DICTIONARY.md``.
Everything is causal: state is only ever updated from events already fed to the engine.
``None`` means "not defined / not enough information", never zero.

Wall age, replenishment and every other level-tracking quantity are observations of
aggregated Level-2 price levels. They say nothing about individual orders.
"""

from __future__ import annotations

import math
import statistics
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass

from app.analytics.absorption import AbsorptionSignal, SweepSignal
from app.analytics.imbalance import Level, order_book_imbalance
from app.analytics.liquidity import LiquidityUpdate
from app.analytics.microprice import depth_weighted_microprice, microprice
from app.utils.rolling import RollingWindow


@dataclass(frozen=True, slots=True)
class ExtendedConfig:
    levels: int = 200  # book depth handed to the extended features
    bands_bps: tuple[float, ...] = (1.0, 5.0, 10.0)
    zone_bps: float = 10.0  # search range for the largest liquidity concentration
    return_windows_ms: tuple[int, ...] = (1_000, 30_000)  # 5 s return is "momentum_bps"
    vol_windows_ms: tuple[int, ...] = (1_000, 5_000, 30_000)
    change_windows_ms: tuple[int, ...] = (1_000, 5_000)
    flow_window_ms: int = 5_000
    wall_window_ms: int = 30_000
    wall_replenish_min_frac: float = 0.10
    large_trade_window_ms: int = 5_000
    large_trade_baseline_ms: int = 300_000
    large_trade_multiple: float = 5.0
    large_trade_min_count: int = 20
    slope_levels: int = 20
    impact_min_depth_ratio: float = 0.05


@dataclass(slots=True)
class _Past:
    ts: int
    mid: float
    obi1: float | None
    obi5: float | None
    micro: float | None


def _clean(x: float | None) -> float:
    """Zero out the floating-point residue a running add/subtract window sum can leave."""
    return 0.0 if x is None or x < 1e-9 else x


def _band_depth(
    levels: list[Level], mid: float, bps: float, side: str, requested: int
) -> float | None:
    """Displayed quantity within ``bps`` of mid. None when the level list was truncated
    before reaching the band edge (the true total is then unknown, only a lower bound)."""
    edge = mid * (1 - bps / 1e4) if side == "bid" else mid * (1 + bps / 1e4)
    total = 0.0
    for price, qty in levels:
        if (side == "bid" and price < edge) or (side == "ask" and price > edge):
            return total
        total += qty
    return None if len(levels) >= requested else total


class ExtendedFeatures:
    def __init__(self, cfg: ExtendedConfig) -> None:
        self.cfg = cfg
        span = max(
            *cfg.return_windows_ms, *cfg.change_windows_ms, cfg.flow_window_ms, 1_000
        )
        self._hist_span = span + 2_000
        self._hist: deque[_Past] = deque()
        self._sq = {w: RollingWindow(w) for w in cfg.vol_windows_ms}
        self._prev_mid: float | None = None
        self._buys = RollingWindow(cfg.flow_window_ms)
        self._sells = RollingWindow(cfg.flow_window_ms)
        self._lt_base = RollingWindow(cfg.large_trade_baseline_ms)
        self._lt_recent: deque[tuple[int, float]] = deque()
        self._lt_large = RollingWindow(cfg.large_trade_window_ms)
        self._book_30 = RollingWindow(30_000)
        self._spread_30 = RollingWindow(30_000)
        self._wall_prev: dict[tuple[str, float], tuple[float, bool]] = {}
        self._wall_replenish = {s: RollingWindow(cfg.wall_window_ms) for s in ("bid", "ask")}
        self._absorb_since: dict[str, int] = {}
        self._first_ts: int | None = None
        self._prev_spread: float | None = None
        self._spread_change_bps: float | None = None
        self._bids: list[Level] = []
        self._asks: list[Level] = []

    # --------------------------------------------------------------------- input

    def on_book(
        self, ts: int, bids: list[Level], asks: list[Level], liq: LiquidityUpdate
    ) -> None:
        cfg = self.cfg
        if self._first_ts is None:
            self._first_ts = ts
        self._bids, self._asks = bids[: cfg.levels], asks[: cfg.levels]
        bb, bq = bids[0]
        ba, aq = asks[0]
        mid = (bb + ba) / 2
        if self._prev_mid is not None:
            r = math.log(mid / self._prev_mid)
            for win in self._sq.values():
                win.add(ts, r * r)
        self._prev_mid = mid
        spread = ba - bb
        if self._prev_spread is not None:
            self._spread_change_bps = (spread - self._prev_spread) / mid * 1e4
        self._prev_spread = spread
        self._spread_30.add(ts, spread / mid * 1e4)
        self._book_30.add(ts, 1.0)
        self._hist.append(
            _Past(
                ts,
                mid,
                order_book_imbalance(bids, asks, 1),
                order_book_imbalance(bids, asks, 5),
                microprice(bb, bq, ba, aq),
            )
        )
        while len(self._hist) > 1 and self._hist[1].ts <= ts - self._hist_span:
            self._hist.popleft()
        self._track_walls(ts, liq)

    def _track_walls(self, ts: int, liq: LiquidityUpdate) -> None:
        """A replenishment is a wall level whose displayed size rose again (by at least
        ``wall_replenish_min_frac``) after having fallen, while remaining a wall."""
        current: dict[tuple[str, float], tuple[float, bool]] = {}
        for side, walls in (("bid", liq.bid_walls), ("ask", liq.ask_walls)):
            for w in walls:
                prev = self._wall_prev.get((side, w.price))
                fell = False
                if prev is not None:
                    q0, fell = prev
                    if w.qty < q0:
                        fell = True
                    elif fell and w.qty >= q0 * (1 + self.cfg.wall_replenish_min_frac):
                        self._wall_replenish[side].add(ts, 1.0)
                        fell = False
                current[(side, w.price)] = (w.qty, fell)
        self._wall_prev = current

    def on_trade(self, ts: int, qty: float, is_buy: bool) -> None:
        cfg = self.cfg
        (self._buys if is_buy else self._sells).add(ts, qty)
        self._lt_base.expire(ts)
        mean = self._lt_base.mean()
        if (
            mean is not None
            and len(self._lt_base) >= cfg.large_trade_min_count
            and qty >= cfg.large_trade_multiple * mean
        ):
            self._lt_large.add(ts, 1.0)
        self._lt_base.add(ts, qty)
        self._lt_recent.append((ts, qty))
        self._expire_recent(ts)

    def _expire_recent(self, now: int) -> None:
        cutoff = now - self.cfg.large_trade_window_ms
        while self._lt_recent and self._lt_recent[0][0] <= cutoff:
            self._lt_recent.popleft()

    # -------------------------------------------------------------------- output

    def _at(self, ts: int) -> _Past | None:
        for p in reversed(self._hist):
            if p.ts <= ts:
                return p
        return None

    def features(
        self,
        ts: int,
        base: Mapping[str, float | None],
        liq: LiquidityUpdate | None,
        wall_first_seen: Mapping[tuple[str, float], int],
        absorption: AbsorptionSignal | None,
        sweep: SweepSignal | None,
        baseline_ready: bool,
    ) -> dict[str, float | None]:
        cfg = self.cfg
        bids, asks = self._bids, self._asks
        bb, bq = bids[0]
        ba, aq = asks[0]
        mid = (bb + ba) / 2
        f: dict[str, float | None] = {}

        # price-relative versions of the absolute-price features
        mp = microprice(bb, bq, ba, aq)
        mp5 = depth_weighted_microprice(bids, asks, 5)
        f["micro_dev_bps"] = None if mp is None else (mp - mid) / mid * 1e4
        f["micro_depth5_dev_bps"] = None if mp5 is None else (mp5 - mid) / mid * 1e4
        f["spread_change_bps"] = self._spread_change_bps
        sv = base.get("spread_vol")
        f["spread_vol_bps"] = None if sv is None else sv / mid * 1e4
        self._spread_30.expire(ts)
        mean_spread = self._spread_30.mean()
        sb = base["spread_bps"]
        f["spread_ratio_30000"] = None if not mean_spread or sb is None else sb / mean_spread

        # cumulative depth in price bands
        for b in cfg.bands_bps:
            tag = f"{b:g}bps"
            db = _band_depth(bids, mid, b, "bid", cfg.levels)
            da = _band_depth(asks, mid, b, "ask", cfg.levels)
            f[f"depth_bid_{tag}"] = db
            f[f"depth_ask_{tag}"] = da
            f[f"band_imb_{tag}"] = (
                None if db is None or da is None or db + da <= 0 else (db - da) / (db + da)
            )

        # largest concentration within zone_bps
        for side, levels in (("bid", bids), ("ask", asks)):
            near = [(p, q) for p, q in levels if abs(p - mid) / mid * 1e4 <= cfg.zone_bps]
            dist = rel = None
            if near:
                p, q = max(near, key=lambda x: (x[1], -abs(x[0] - mid)))
                dist = abs(p - mid) / mid * 1e4
                med = statistics.median(x[1] for x in near)
                rel = q / med if med > 0 else None
            f[f"largest_{side}_dist_bps"] = dist
            f[f"largest_{side}_rel"] = rel

        # walls: distance, relative size, observed age, replenishment
        for side in ("bid", "ask"):
            walls = [] if liq is None else (liq.bid_walls if side == "bid" else liq.ask_walls)
            f[f"{side}_wall_nearest_bps"] = min((w.distance_bps for w in walls), default=None)
            f[f"{side}_wall_max_ratio"] = max((w.ratio for w in walls), default=0.0)
            f[f"{side}_wall_max_age_ms"] = float(
                max((ts - wall_first_seen.get((side, w.price), ts) for w in walls), default=0)
            )
            win = self._wall_replenish[side]
            win.expire(ts)
            f[f"{side}_wall_replenish_{cfg.wall_window_ms}"] = win.sum

        # depth slope, withdrawal intensity, replenishment after execution
        fw = cfg.flow_window_ms
        for side, levels in (("bid", bids), ("ask", asks)):
            top = levels[: cfg.slope_levels]
            depth = sum(q for _, q in top)
            dist = abs(top[-1][0] - mid) / mid * 1e4
            f[f"depth_slope_{side}"] = depth / dist if dist > 0 else None
            withdrawn, added, executed = (
                _clean(base.get(f"liq_{side}_{kind}_{fw}"))
                for kind in ("withdrawn", "added", "executed")
            )
            f[f"withdraw_intensity_{side}"] = withdrawn / depth if depth > 0 else None
            f[f"replenish_ratio_{side}"] = (
                added / (added + executed) if executed > 0 else None
            )

        # changes in imbalance and microprice
        cur = self._hist[-1]
        for w in cfg.change_windows_ms:
            past = self._at(ts - w)
            f[f"obi_1_chg_{w}"] = (
                None if past is None or past.obi1 is None or cur.obi1 is None
                else cur.obi1 - past.obi1
            )
            f[f"obi_5_chg_{w}"] = (
                None if past is None or past.obi5 is None or cur.obi5 is None
                else cur.obi5 - past.obi5
            )
            f[f"micro_chg_bps_{w}"] = (
                None if past is None or past.micro is None or cur.micro is None
                else (cur.micro - past.micro) / mid * 1e4
            )

        # returns and realized volatility
        for w in cfg.return_windows_ms:
            past = self._at(ts - w)
            f[f"ret_bps_{w}"] = None if past is None else (mid - past.mid) / past.mid * 1e4
        for w, win in self._sq.items():
            win.expire(ts)
            covered = self._first_ts is not None and ts - self._first_ts >= w
            f[f"rvol_bps_{w}"] = math.sqrt(max(win.sum, 0.0)) * 1e4 if covered else None

        # trade arrival and large trades
        self._buys.expire(ts)
        self._sells.expire(ts)
        secs = fw / 1000
        f[f"buy_count_per_s_{fw}"] = len(self._buys) / secs
        f[f"sell_count_per_s_{fw}"] = len(self._sells) / secs
        self._lt_base.expire(ts)
        self._lt_large.expire(ts)
        self._expire_recent(ts)
        mean_q = self._lt_base.mean()
        enough = len(self._lt_base) >= cfg.large_trade_min_count and bool(mean_q)
        lw = cfg.large_trade_window_ms
        f[f"large_trade_ratio_{lw}"] = (
            max(q for _, q in self._lt_recent) / mean_q if enough and self._lt_recent else None
        )
        f[f"large_trade_count_{lw}"] = self._lt_large.sum

        # price movement relative to aggressive volume
        delta = base.get(f"delta_{fw}")
        mom = base.get("momentum_bps")
        depth5 = (sum(q for _, q in bids[:5]) + sum(q for _, q in asks[:5])) / 2
        impact = None
        if delta is not None and mom is not None and depth5 > 0:
            ratio = abs(delta) / depth5
            if ratio >= cfg.impact_min_depth_ratio:
                impact = mom * math.copysign(1.0, delta) / ratio
        f["impact_bps_per_depth"] = impact

        # absorption strength / duration, sweep magnitude / impact
        for side in ("bid_absorption", "ask_absorption"):
            active = absorption is not None and absorption.side == side
            if active:
                self._absorb_since.setdefault(side, ts)
            else:
                self._absorb_since.pop(side, None)
            f[f"{side}_score"] = (absorption.score if active else 0.0) if baseline_ready else None
            f[f"{side}_duration_ms"] = (
                float(ts - self._absorb_since.get(side, ts)) if baseline_ready else None
            )
        sign = 0.0 if sweep is None else (1.0 if sweep.side == "buy_sweep" else -1.0)
        f["sweep_levels_signed"] = (
            sign * (sweep.levels_consumed if sweep else 0) if baseline_ready else None
        )
        f["sweep_move_bps_signed"] = (
            sign * (sweep.move_bps if sweep else 0.0) if baseline_ready else None
        )

        # event-rate abnormality: last second against the 30 s average
        self._book_30.expire(ts)
        ratio = None
        if self._first_ts is not None and ts - self._first_ts >= 30_000 and self._book_30.sum:
            ratio = (base.get("book_events_per_s") or 0.0) / (self._book_30.sum / 30.0)
        f["book_rate_ratio_30000"] = ratio
        return f

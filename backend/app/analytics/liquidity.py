"""Liquidity analysis on the *displayed* book.

Everything here measures visible liquidity. Displayed size is not executed volume and is
not guaranteed to be genuine, executable interest (it can be cancelled or spoofed). Names
and docs are careful to say "displayed"/"visible"; nothing here claims intent.

Definitions
-----------
Level diff (per side). Two consecutive top-N snapshots are compared ONLY over the price
region both windows fully cover (bids: price >= max(lowest price in each window); asks:
price <= min(highest price in each window)). Without this, a price move makes levels slide
in/out of the top-N window and would be mis-read as additions/withdrawals.
  * added      = sum of positive quantity changes in the region
  * decreases  = sum of negative changes, split into
      executed  ~ min(decrease at price, aggressive volume traded at that price in the
                  interval)   [aggressive SELLs hit bids, aggressive BUYs lift asks]
      withdrawn = decrease - executed   (cancellations / reductions)
  The split is an estimate: aggTrade and depth messages are separate streams and are not
  perfectly aligned in time.

Concentration (top n levels of one side, shares s_i = q_i / sum q):
  hhi = sum s_i^2 (1/n = perfectly even, 1 = all at one level); top_share = max s_i.
Wall: a level with q >= ratio * median(q over the top n). Persistent wall: present
continuously for >= min_age_ms.
Center of mass (bps from mid): sum((p - mid)/mid * 1e4 * q) / sum q. Migration is the
change in combined (bid+ask) center of mass between updates, each relative to its own mid.
Unusual change: added/withdrawn volume whose EWMA z-score >= unusual_z after a warm-up.
"""

from __future__ import annotations

import statistics
from collections.abc import Mapping
from dataclasses import dataclass, field

from app.analytics.imbalance import Level
from app.utils.rolling import EwmaStats


@dataclass(frozen=True, slots=True)
class SideChange:
    added: float
    withdrawn: float
    executed: float
    net: float  # sum(cur - prev) over the comparable region


@dataclass(frozen=True, slots=True)
class Wall:
    price: float
    qty: float
    ratio: float
    distance_bps: float


def side_change(
    prev: list[Level],
    cur: list[Level],
    side: str,
    executed: Mapping[float, float] | None = None,
) -> SideChange:
    if side not in ("bid", "ask"):
        raise ValueError("side must be 'bid' or 'ask'")
    if not prev or not cur:
        return SideChange(0.0, 0.0, 0.0, 0.0)
    if side == "bid":
        bound = max(prev[-1][0], cur[-1][0])

        def inside(p: float) -> bool:
            return p >= bound
    else:
        bound = min(prev[-1][0], cur[-1][0])

        def inside(p: float) -> bool:
            return p <= bound

    p_map = {p: q for p, q in prev if inside(p)}
    c_map = {p: q for p, q in cur if inside(p)}
    ex = executed or {}
    added = withdrawn = executed_est = net = 0.0
    for price in p_map.keys() | c_map.keys():
        d = c_map.get(price, 0.0) - p_map.get(price, 0.0)
        net += d
        if d > 0:
            added += d
        elif d < 0:
            dec = -d
            hit = min(dec, ex.get(price, 0.0))
            executed_est += hit
            withdrawn += dec - hit
    return SideChange(added, withdrawn, executed_est, net)


def concentration(levels: list[Level], n: int) -> dict[str, float] | None:
    qs = [q for _, q in levels[:n] if q > 0]
    total = sum(qs)
    if not qs or total <= 0:
        return None
    shares = [q / total for q in qs]
    return {"hhi": sum(s * s for s in shares), "top_share": max(shares), "levels": float(len(qs))}


def find_walls(
    levels: list[Level], mid: float, n: int = 20, ratio: float = 3.0, min_levels: int = 5
) -> list[Wall]:
    top = levels[:n]
    if len(top) < min_levels or mid <= 0:
        return []
    med = statistics.median(q for _, q in top)
    if med <= 0:
        return []
    return [Wall(p, q, q / med, abs(p - mid) / mid * 1e4) for p, q in top if q >= ratio * med]


def center_of_mass_bps(levels: list[Level], mid: float, n: int) -> float | None:
    top = levels[:n]
    total = sum(q for _, q in top)
    if total <= 0 or mid <= 0:
        return None
    return sum((p - mid) / mid * 1e4 * q for p, q in top) / total


@dataclass(slots=True)
class LiquidityUpdate:
    bid_change: SideChange | None
    ask_change: SideChange | None
    unusual: list[str] = field(default_factory=list)
    bid_walls: list[Wall] = field(default_factory=list)
    ask_walls: list[Wall] = field(default_factory=list)
    persistent_bid_walls: list[Wall] = field(default_factory=list)
    persistent_ask_walls: list[Wall] = field(default_factory=list)
    bid_concentration: dict[str, float] | None = None
    ask_concentration: dict[str, float] | None = None
    migration_bps: float | None = None


class LiquidityTracker:
    def __init__(
        self,
        n_levels: int = 20,
        wall_ratio: float = 3.0,
        wall_min_age_ms: int = 5_000,
        unusual_z: float = 4.0,
        warmup: int = 30,
        ewma_alpha: float = 0.05,
    ) -> None:
        self.n = n_levels
        self.wall_ratio = wall_ratio
        self.wall_min_age_ms = wall_min_age_ms
        self.unusual_z = unusual_z
        self.warmup = warmup
        self._prev_bids: list[Level] | None = None
        self._prev_asks: list[Level] | None = None
        self._prev_com: float | None = None
        self._wall_first_seen: dict[tuple[str, float], int] = {}
        self._stats = {
            (side, kind): EwmaStats(ewma_alpha)
            for side in ("bid", "ask")
            for kind in ("added", "withdrawn")
        }

    def reset(self) -> None:
        """Drop history (after a resync the previous book is meaningless)."""
        self._prev_bids = self._prev_asks = None
        self._prev_com = None
        self._wall_first_seen.clear()

    @property
    def wall_first_seen(self) -> Mapping[tuple[str, float], int]:
        """(side, price) -> time the level was first continuously observed as a wall."""
        return self._wall_first_seen

    def update(
        self,
        ts_ms: int,
        bids: list[Level],
        asks: list[Level],
        executed_at_bid: Mapping[float, float] | None = None,
        executed_at_ask: Mapping[float, float] | None = None,
    ) -> LiquidityUpdate:
        if not bids or not asks:
            return LiquidityUpdate(None, None)
        mid = (bids[0][0] + asks[0][0]) / 2
        bids, asks = bids[: self.n], asks[: self.n]

        bc = ac = None
        unusual: list[str] = []
        if self._prev_bids is not None and self._prev_asks is not None:
            bc = side_change(self._prev_bids, bids, "bid", executed_at_bid)
            ac = side_change(self._prev_asks, asks, "ask", executed_at_ask)
            for side, ch in (("bid", bc), ("ask", ac)):
                for kind, x in (("added", ch.added), ("withdrawn", ch.withdrawn)):
                    st = self._stats[(side, kind)]
                    z = st.zscore(x)
                    if z is not None and st.n >= self.warmup and z >= self.unusual_z:
                        label = "addition" if kind == "added" else "withdrawal"
                        unusual.append(f"{side}_{label}_spike")
                    st.update(x)

        bwalls = find_walls(bids, mid, self.n, self.wall_ratio)
        awalls = find_walls(asks, mid, self.n, self.wall_ratio)
        current = {("bid", w.price) for w in bwalls} | {("ask", w.price) for w in awalls}
        for key in list(self._wall_first_seen):
            if key not in current:
                del self._wall_first_seen[key]
        for key in current:
            self._wall_first_seen.setdefault(key, ts_ms)

        def old_enough(side: str, w: Wall) -> bool:
            return ts_ms - self._wall_first_seen[(side, w.price)] >= self.wall_min_age_ms

        # combined center of mass relative to this snapshot's mid
        com_b = center_of_mass_bps(bids, mid, self.n)
        com_a = center_of_mass_bps(asks, mid, self.n)
        vb, va = sum(q for _, q in bids), sum(q for _, q in asks)
        com = None
        if com_b is not None and com_a is not None and vb + va > 0:
            com = (com_b * vb + com_a * va) / (vb + va)
        migration = None if com is None or self._prev_com is None else com - self._prev_com
        self._prev_com = com

        self._prev_bids, self._prev_asks = bids, asks
        return LiquidityUpdate(
            bid_change=bc,
            ask_change=ac,
            unusual=unusual,
            bid_walls=bwalls,
            ask_walls=awalls,
            persistent_bid_walls=[w for w in bwalls if old_enough("bid", w)],
            persistent_ask_walls=[w for w in awalls if old_enough("ask", w)],
            bid_concentration=concentration(bids, self.n),
            ask_concentration=concentration(asks, self.n),
            migration_bps=migration,
        )

"""E006-E009: candidate first, entry only on later observations. One instance per segment."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from app.analytics.absorption import detect_absorption, detect_sweep
from app.analytics.liquidity import LiquidityTracker


@dataclass(frozen=True)
class EventConfig:
    window_ms: int = 1000
    baseline_windows: int = 10
    confirm_bps: float = 0.2  # E006 reversal after absorption
    expiry_ms: int = 3000
    confirm_delay_ms: int = 200  # E007
    min_trade_match: float = 0.5  # share of consumed size matched by trades
    max_refill: float = 0.5  # E007: more refill than this blocks continuation
    min_refill: float = 0.5  # E008: required return of swept liquidity
    retrace_fraction: float = 0.5  # E008
    wall_age_ms: int = 5000
    wall_distance_bps: float = 5.0
    wall_min_hit: float = 0.5  # BTC
    wall_survival: float = 0.5
    wall_refill: float = 0.5
    bounce_bps: float = 0.2
    wall_break_bps: float = 0.2


class EventStrategies:
    def __init__(self, cfg: EventConfig):
        self.c = cfg
        self.trades: deque = deque()  # (ms, price, qty, is_buy)
        self.books: deque = deque()  # (ms, mid, bids, asks)
        self.start: int | None = None
        self.absorbed: dict[int, dict] = {}  # keyed by entry side
        self.sweeps: dict[int, dict] = {}  # keyed by sweep direction
        self.walls: dict[tuple[str, float], dict] = {}
        self.tracker = LiquidityTracker(wall_min_age_ms=cfg.wall_age_ms)

    def on_trade(self, ms: int, price: float, qty: float, is_buy: bool) -> None:
        self.trades.append((ms, price, qty, is_buy))

    def on_book(self, ms: int, book) -> list[tuple]:
        """Returns (strategy, side, score, threshold, features) entries."""
        c, out = self.c, []
        bids, asks, mid = book.top_bids(20), book.top_asks(20), book.mid_price
        self.start = ms if self.start is None else self.start
        span = c.window_ms * (c.baseline_windows + 1)
        while self.trades and self.trades[0][0] <= ms - span:
            self.trades.popleft()
        self.books.append((ms, mid, bids, asks))
        while len(self.books) > 1 and self.books[1][0] <= ms - c.window_ms:
            self.books.popleft()
        self._confirm(ms, mid, book, out)
        self._walls(ms, mid, book, bids, asks, out)
        if ms - self.start >= span:
            self._candidates(ms, mid, bids, asks)
        return out

    def _candidates(self, ms, mid, bids, asks) -> None:
        cut = ms - self.c.window_ms
        recent = [t for t in self.trades if t[0] > cut]
        buy = sum(t[2] for t in recent if t[3])
        sell = sum(t[2] for t in recent if not t[3])
        base = sum(t[2] for t in self.trades if t[0] <= cut) / self.c.baseline_windows
        then, old_mid, old_bids, old_asks = self.books[0]
        if then > cut:
            return
        move = (mid - old_mid) / old_mid * 1e4
        passive = (old_asks, asks) if buy > sell else (old_bids, bids)
        a = detect_absorption(buy, sell, base, move, *(sum(q for _, q in x[:5]) for x in passive))
        if a and a.book_confirmation is not False:
            side = 1 if a.side == "bid_absorption" else -1
            self.absorbed.setdefault(side, {"ms": ms, "mid": mid, "score": a.score,
                                            "volume_multiple": a.volume_multiple,
                                            "dominance": a.dominance})
        s = detect_sweep(buy, sell, base, move, old_asks, asks[0][0], old_bids, bids[0][0])
        if not s:
            return
        d = 1 if s.side == "buy_sweep" else -1
        if d in self.sweeps:
            return
        eaten = [(p, q) for p, q in (old_asks if d > 0 else old_bids)
                 if (p < asks[0][0] if d > 0 else p > bids[0][0])]
        matched = sum(min(q, sum(t[2] for t in recent if t[1] == p and t[3] == (d > 0)))
                      for p, q in eaten)
        match = matched / sum(q for _, q in eaten)
        if match >= self.c.min_trade_match:  # otherwise it may be cancellations only
            self.sweeps[d] = {"ms": ms, "origin": old_mid, "extreme": mid, "eaten": eaten,
                              "boundary": eaten[0][0], "score": s.score, "match": match,
                              "done": set()}

    def _confirm(self, ms, mid, book, out) -> None:
        c = self.c
        for side, a in list(self.absorbed.items()):
            if ms - a["ms"] > c.expiry_ms:
                del self.absorbed[side]
            elif ms > a["ms"] and side * (mid - a["mid"]) / a["mid"] * 1e4 >= c.confirm_bps:
                out.append(("E006", side, a["score"], 0.0, dict(a)))
                del self.absorbed[side]
        for d, s in list(self.sweeps.items()):
            if ms - s["ms"] > c.expiry_ms:
                del self.sweeps[d]
                continue
            if ms - s["ms"] < c.confirm_delay_ms:
                s["extreme"] = max(s["extreme"] * d, mid * d) * d
                continue
            after = [t for t in self.trades if t[0] > s["ms"]]
            delta = d * sum(t[2] if t[3] else -t[2] for t in after)
            name = "ask" if d > 0 else "bid"
            refill = sum(min(q, book.qty_at(name, p)) for p, q in s["eaten"]) / sum(
                q for _, q in s["eaten"])
            s["extreme"] = max(s["extreme"] * d, mid * d) * d
            held = d * (mid - s["boundary"]) > 0
            span = d * (s["extreme"] - s["origin"])
            retrace = d * (s["extreme"] - mid) / span if span > 0 else 0.0
            facts = {"delta": delta * d, "refill": refill, "retrace": retrace,
                     "boundary": s["boundary"], "trade_match": s["match"]}
            if "E007" not in s["done"] and delta > 0 and held and refill <= c.max_refill:
                out.append(("E007", d, s["score"], 0.0, facts))
                s["done"].add("E007")
            rejected = retrace >= c.retrace_fraction or not held
            if "E008" not in s["done"] and delta <= 0 and refill >= c.min_refill and rejected:
                out.append(("E008", -d, s["score"], 0.0, facts))
                s["done"].add("E008")

    def _walls(self, ms, mid, book, bids, asks, out) -> None:
        c = self.c
        u = self.tracker.update(ms, bids, asks)
        for name, walls in (("bid", u.persistent_bid_walls), ("ask", u.persistent_ask_walls)):
            for w in walls:
                if w.distance_bps <= c.wall_distance_bps:
                    self.walls.setdefault((name, w.price), {
                        "ms": ms, "q0": w.qty, "ratio": w.ratio, "hit_ms": None,
                        "extreme": mid, "done": False})
        for (name, price), s in list(self.walls.items()):
            d = 1 if name == "bid" else -1
            q = book.qty_at(name, price)
            hit = sum(t[2] for t in self.trades
                      if t[0] >= s["ms"] and t[1] == price and t[3] == (d < 0))
            broken = d * (mid - price) / price * 1e4 < -c.wall_break_bps
            expired = s["hit_ms"] is not None and ms - s["hit_ms"] > c.expiry_ms
            if broken or expired or (name, price) not in self.tracker.wall_first_seen:
                del self.walls[name, price]
                continue
            if hit < c.wall_min_hit or s["done"]:
                continue
            if s["hit_ms"] is None:
                s["hit_ms"], s["extreme"] = ms, mid
                continue
            s["extreme"] = min(s["extreme"] * d, mid * d) * d
            refill = max(q - max(s["q0"] - hit, 0.0), 0.0) / hit
            survival = q / s["q0"]
            bounce = d * (mid - s["extreme"]) / s["extreme"] * 1e4
            defended = survival >= c.wall_survival or refill >= c.wall_refill
            if defended and bounce >= c.bounce_bps:
                out.append(("E009", d, bounce, c.bounce_bps, {
                    "wall_price": price, "median_ratio": s["ratio"], "matched_qty": hit,
                    "refill_ratio": refill, "survival": survival, "bounce_bps": bounce}))
                s["done"] = True

"""Causal replay and taker simulation for E001 (OBI), E002 (OFI), E005 (trade delta).

Events become visible at recv_time_ns (fallback: exchange event time, counted).
Fills use the first synchronized book at or after the due time. Funding and market
impact are not modelled. Results are hypothetical.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import uuid
from collections import Counter, deque
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from statistics import median

from app.analytics.imbalance import order_book_imbalance
from app.analytics.microprice import depth_weighted_microprice
from app.analytics.order_flow import OFIAccumulator, TopOfBook, TradeDelta
from app.exchanges.binance.models import AggTrade, DepthEvent, DepthSnapshot
from app.orderbook.synchronizer import Action, OrderBookSynchronizer
from app.storage.reader import list_files, read_stream
from app.strategy_lab.events import EventConfig, EventStrategies
from app.utils.rolling import RollingWindow

STRATEGIES = (*(f"E00{i}" for i in range(1, 10)), "MOM", "RAND")
MS = 1_000_000


@dataclass(frozen=True)
class Config:
    qty: float = 0.01  # BTC
    fee_rate: float | None = None  # per side; None => net PnL unavailable
    entry_latency_ms: int = 100
    exit_latency_ms: int = 100
    max_fill_wait_ms: int = 1000
    horizons_s: tuple[int, ...] = (1, 3, 5, 10)
    cooldown_ms: int = 1000
    persist_ms: int = 300
    window_ms: int = 1000
    obi_levels: int = 5
    obi_threshold: float = 0.6
    ofi_threshold: float = 2.0
    delta_threshold: float = 0.6
    min_volume: float = 1.0  # BTC in window, E005
    mlofi_levels: int = 5
    mlofi_decay: float = 0.5
    mlofi_threshold: float = 2.0
    mlofi_min_agree: int = 3
    micro_levels: int = 5
    micro_threshold_bps: float = 0.05
    events: EventConfig = EventConfig()
    momentum_bps: float = 1.0  # MOM baseline: mid change over window_ms
    random_mean_ms: int = 5000  # RAND baseline: mean gap between entries
    seed: int = 42
    strategies: tuple[str, ...] = ()  # empty = all
    reset_fraction: float = 0.5  # hysteresis: re-arm below threshold * this


class Trigger:
    """Edge trigger with persistence and hysteresis."""

    def __init__(self, threshold: float, persist_ms: int, reset_fraction: float):
        self.th, self.persist, self.reset_at = threshold, persist_ms, threshold * reset_fraction
        self.side, self.since, self.fired = 0, 0, False

    def update(self, ms: int, value: float | None) -> int:
        if value is None:
            self.side, self.fired = 0, False
            return 0
        side = 1 if value >= self.th else -1 if value <= -self.th else 0
        if side and side != self.side:
            self.side, self.since, self.fired = side, ms, False
        elif not side:
            if not self.fired or abs(value) < self.reset_at or value * self.side < 0:
                self.side, self.fired = 0, False
            return 0
        if not self.fired and ms - self.since >= self.persist:
            self.fired = True
            return self.side
        return 0


class MLOFI:
    """Rank-level OFI (Xu, Gould, Howison), depth-normalised and decay-weighted."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        m = cfg.mlofi_levels
        self.flow = [RollingWindow(cfg.window_ms) for _ in range(m)]
        self.depth = [RollingWindow(cfg.window_ms) for _ in range(m)]
        self.prev = None

    def update(self, ms: int, bids: list, asks: list) -> tuple[float | None, dict]:
        m = self.cfg.mlofi_levels
        if len(bids) < m or len(asks) < m:  # a missing rank is unknown, not zero
            self.__init__(self.cfg)
            return None, {}
        for w in (*self.flow, *self.depth):
            w.expire(ms)
        if self.prev is not None:
            for i, (flow, depth) in enumerate(zip(self.flow, self.depth, strict=True)):
                (b0, r0), (a0, q0) = self.prev[0][i], self.prev[1][i]
                (b1, r1), (a1, q1) = bids[i], asks[i]
                dw = r1 if b1 > b0 else r1 - r0 if b1 == b0 else -r0
                dv = -q0 if a1 > a0 else q1 - q0 if a1 == a0 else q1
                flow.add(ms, dw - dv)
                depth.add(ms, (r1 + q1) / 2)
        self.prev = (bids[:m], asks[:m])
        if not len(self.flow[0]):
            return None, {}
        raw = [f.sum for f in self.flow]
        z = [f.sum / max(d.mean(), 1e-12) for f, d in zip(self.flow, self.depth, strict=True)]
        weights = [math.exp(-self.cfg.mlofi_decay * i) for i in range(m)]
        score = sum(w * v for w, v in zip(weights, z, strict=True)) / sum(weights)
        agree = sum(v * score > 0 for v in z)
        value = score if agree >= self.cfg.mlofi_min_agree else 0.0
        return value, {"mlofi": raw, "normalized": z, "agreeing_levels": agree}


def conditions(strategy: str, side: int, value: float, threshold: float, f: dict,
               cfg: Config) -> list[dict]:
    """The checks that were true when the signal fired. Rejected candidates are not kept."""
    e = cfg.events

    def row(name, actual, op, required):
        return {"name": name, "actual": actual, "operator": op, "required": required,
                "passed": {">=": actual >= required, "<=": actual <= required,
                           ">": actual > required}[op]}

    if strategy == "E007":
        return [row("delta_in_sweep_direction", f["delta"] * side, ">", 0),
                row("refill_share", f["refill"], "<=", e.max_refill),
                row("sweep_trade_match", f["trade_match"], ">=", e.min_trade_match)]
    if strategy == "E008":
        return [row("delta_against_sweep", f["delta"] * side, ">=", 0),
                row("refill_share", f["refill"], ">=", e.min_refill),
                row("sweep_trade_match", f["trade_match"], ">=", e.min_trade_match)]
    if strategy == "E009":
        return [row("matched_qty", f["matched_qty"], ">=", e.wall_min_hit),
                row("bounce_bps", f["bounce_bps"], ">=", e.bounce_bps)]
    if strategy in ("E006", "RAND"):
        return []
    return [row("signed_value", value * side, ">=", threshold)]


def walk(levels: list[tuple[float, float]], qty: float) -> tuple[float, float]:
    """(filled quantity, VWAP) from best-first displayed levels."""
    left, cost = qty, 0.0
    for price, size in levels:
        take = min(left, size)
        cost += take * price
        left -= take
        if left <= 1e-12:
            break
    filled = qty - max(left, 0.0)
    return filled, cost / filled if filled > 0 else 0.0


class Backtest:
    def __init__(self, cfg: Config):
        if cfg.qty <= 0 or (cfg.fee_rate is not None and cfg.fee_rate < 0):
            raise ValueError("qty must be > 0 and fee_rate >= 0")
        self.cfg = cfg
        self.sync = OrderBookSynchronizer("BTCUSDT")
        self.sync.start()
        self.trades: list[dict] = []
        self.signals: list[dict] = []
        self.stats: Counter[str] = Counter()
        self.slots: dict[tuple[str, int], dict] = {}
        self.free_at: dict[tuple[str, int], int] = {}
        self.last_trade_id: int | None = None
        self.segment = 0
        self.count = 0
        self.rng = random.Random(cfg.seed)
        self.next_random = 0
        self.first_ns: int | None = None
        self.from_ns = 0  # earlier data only warms up the book and windows
        self.last_ns = 0
        self.prices: list[tuple[int, float, int, dict]] = []  # one mid per second
        self._reset()

    def _reset(self) -> None:
        """New segment: no window, trigger, order or position may bridge a gap."""
        c = self.cfg
        self.stats["positions_dropped_at_gap"] += len(self.slots)
        self.slots.clear()
        self.segment += 1
        self.started: int | None = None
        self.ofi = OFIAccumulator(c.window_ms)
        self.delta = TradeDelta(c.window_ms)
        self.mlofi = MLOFI(c)
        self.patterns = EventStrategies(c.events)
        self.mids: deque = deque()
        self.latest: dict[str, float] = {}  # indicator values, cleared at gaps
        self.probes = {h: deque() for h in c.horizons_s}  # forward-return study
        thresholds = (c.obi_threshold, c.ofi_threshold, c.mlofi_threshold,
                      c.micro_threshold_bps, c.delta_threshold)
        self.triggers = {
            s: Trigger(t, c.persist_ms, c.reset_fraction)
            for s, t in zip(STRATEGIES[:5], thresholds, strict=True)
        }
        self.triggers["MOM"] = Trigger(c.momentum_bps, 0, c.reset_fraction)

    def snapshot(self, ns: int, snap: DepthSnapshot) -> None:
        if self.sync.needs_snapshot and self.sync.on_snapshot(snap) is Action.SYNCED:
            self._book(ns)

    def depth(self, ns: int, ev: DepthEvent) -> None:
        action = self.sync.on_event(ev)
        if action is Action.NEED_SNAPSHOT and self.started is not None:
            self.stats["depth_gaps"] += 1
            self._reset()
        elif action in (Action.APPLIED, Action.SYNCED):
            self._book(ns)

    def trade(self, ns: int, t: AggTrade) -> None:
        if self.last_trade_id is not None:
            if t.trade_id <= self.last_trade_id:
                return
            if t.trade_id > self.last_trade_id + 1:
                self.stats["trade_id_gaps"] += 1
                self._reset()
        self.last_trade_id = t.trade_id
        if self.started is not None:
            self.patterns.on_trade(ns // MS, t.price, t.quantity, not t.buyer_is_maker)
            self.delta.add_trade(ns // MS, t.quantity, not t.buyer_is_maker)
            self._signal(ns, "E005", self._delta_value(ns // MS))

    def _delta_value(self, ms: int) -> float | None:
        if ms - self.started // MS < self.cfg.window_ms:
            return None
        if self.delta.buy_volume(ms) + self.delta.sell_volume(ms) < self.cfg.min_volume:
            return None
        return self.delta.delta_ratio(ms)

    def _book(self, ns: int) -> None:
        book = self.sync.synced_book()
        if book is None or not book.best_bid or not book.best_ask or book.is_crossed:
            self.stats["bad_books"] += 1
            self._reset()
            self.sync.start()
            return
        if self.started is None:
            self.started = ns
        if ns >= self.from_ns:
            self.first_ns, self.last_ns = self.first_ns or ns, ns
        self._execute(ns, book)
        ms = ns // MS
        due = not self.prices or ms - self.prices[-1][0] >= 1000
        if due and ns >= self.from_ns:
            self.prices.append((ms, book.mid_price, self.segment, dict(self.latest)))
        for queue in self.probes.values():
            while queue and queue[0][0] <= ns:
                due, signal, h, mid = queue.popleft()
                if ns - due <= self.cfg.max_fill_wait_ms * MS:
                    move = signal["side"] * (book.mid_price - mid) / mid * 1e4
                    signal["forward_bps"][h] = move
        self.mids.append((ms, book.mid_price))
        while len(self.mids) > 1 and self.mids[1][0] <= ms - self.cfg.window_ms:
            self.mids.popleft()
        then, old = self.mids[0]
        self._signal(ns, "MOM", (book.mid_price / old - 1) * 1e4
                     if then <= ms - self.cfg.window_ms else None)
        if warm_random := ms >= self.next_random:
            gap = self.rng.expovariate(1 / self.cfg.random_mean_ms)
            self.next_random = ms + int(gap)
        if warm_random and ms - self.started // MS >= self.cfg.window_ms:
            self._emit(ns, "RAND", self.rng.choice((-1, 1)), 0.0, 0.0, None)
        self.ofi.update(ms, TopOfBook(*book.best_bid, *book.best_ask))
        warm = ms - self.started // MS >= self.cfg.window_ms
        n = self.cfg.obi_levels
        self._signal(ns, "E001", order_book_imbalance(book.top_bids(n), book.top_asks(n), n))
        self._signal(ns, "E002", self.ofi.scaled(ms) if warm else None)
        m = self.cfg.mlofi_levels
        score, features = self.mlofi.update(ms, book.top_bids(m), book.top_asks(m))
        self._signal(ns, "E003", score if warm else None, features)
        n = self.cfg.micro_levels
        mp = depth_weighted_microprice(book.top_bids(n), book.top_asks(n), n)
        dev = None if mp is None else (mp - book.mid_price) / book.mid_price * 1e4
        self._signal(ns, "E004", dev)
        self._signal(ns, "E005", self._delta_value(ms))
        for entry in self.patterns.on_book(ms, book):
            self._emit(ns, *entry)

    def _signal(self, ns: int, strategy: str, value: float | None,
                features: dict | None = None) -> None:
        trig = self.triggers[strategy]
        if value is not None:
            self.latest[strategy] = value
        side = trig.update(ns // MS, value)
        if not side:
            return
        self._emit(ns, strategy, side, value, trig.th, features)

    def _emit(self, ns: int, strategy: str, side: int, value: float, threshold: float,
              features: dict | None) -> None:
        if ns < self.from_ns or (self.cfg.strategies and strategy not in self.cfg.strategies):
            return
        self.count += 1
        signal = {"id": self.count, "price": self.sync.synced_book().mid_price,
                  "strategy": strategy, "side": side,
                  "time_ns": ns, "value": value, "threshold": threshold, "segment": self.segment,
                  "features": features or {},
                  "conditions": conditions(strategy, side, value, threshold, features or {},
                                           self.cfg)}
        signal["forward_bps"] = {}
        self.signals.append(signal)
        mid = self.sync.synced_book().mid_price
        for h, queue in self.probes.items():
            queue.append((ns + h * 1000 * MS, signal, h, mid))
        for h in self.cfg.horizons_s:
            key = (strategy, h)
            if key in self.slots or ns < self.free_at.get(key, 0):
                self.stats["signals_skipped_busy_or_cooldown"] += 1
                continue
            self.slots[key] = {"signal_id": signal["id"], "strategy": strategy, "horizon_s": h,
                               "side": side, "signal_ns": ns,
                               "due": ns + self.cfg.entry_latency_ms * MS}

    def _execute(self, ns: int, book) -> None:
        c = self.cfg
        for key, p in list(self.slots.items()):
            if "entry_ns" in p:
                out = book.best_bid[0] if p["side"] > 0 else book.best_ask[0]
                move = p["side"] * (out - p["entry_price"]) * p["qty"]
                p["mae"], p["mfe"] = min(p["mae"], move), max(p["mfe"], move)
            if ns < p["due"]:
                continue
            entering = "entry_ns" not in p
            buy = (p["side"] > 0) == entering
            levels = book.top_asks(1000) if buy else book.top_bids(1000)
            filled, vwap = walk(levels, c.qty if entering else p["qty"])
            mid = book.mid_price
            slip = (vwap - mid if buy else mid - vwap) * filled
            if entering:
                if ns - p["due"] > c.max_fill_wait_ms * MS or filled <= 0:
                    self.stats["entries_rejected"] += 1
                    del self.slots[key]
                    continue
                self.stats["entries_partial"] += filled < c.qty - 1e-12
                due = ns + (key[1] * 1000 + c.exit_latency_ms) * MS
                p.update(entry_ns=ns, entry_price=vwap, qty=filled, due=due, slippage=slip,
                         mae=0.0, mfe=0.0)
                continue
            if filled < p["qty"] - 1e-12:
                self.stats["exit_waiting_for_depth"] += 1
                continue
            gross = p["side"] * p["qty"] * (vwap - p["entry_price"])
            fees = None
            if c.fee_rate is not None:
                fees = p["qty"] * (p["entry_price"] + vwap) * c.fee_rate
            p.update(exit_ns=ns, exit_price=vwap, gross=gross, fees=fees,
                     net=None if fees is None else gross - fees, slippage=p["slippage"] + slip)
            del p["due"]
            self.trades.append(p)
            self.free_at[key] = ns + c.cooldown_ms * MS
            del self.slots[key]

    def results(self) -> dict:
        basis = "gross" if self.cfg.fee_rate is None else "net"
        horizons = self.cfg.horizons_s
        summary = summarize(self.trades, horizons, basis)
        for row in summary:
            moves = [x["forward_bps"][row["horizon_s"]] for x in self.signals
                     if x["strategy"] == row["strategy"] and row["horizon_s"] in x["forward_bps"]]
            row["signals_measured"] = len(moves)
            row["median_forward_bps"] = median(moves) if moves else None
            for side, name in ((1, "long"), (-1, "short")):
                part = [x["forward_bps"][row["horizon_s"]] for x in self.signals
                        if (x["strategy"], x["side"]) == (row["strategy"], side)
                        and row["horizon_s"] in x["forward_bps"]]
                row[f"{name}_forward_bps"] = sum(part) / len(part) if part else None
            row["mean_forward_bps"] = sum(moves) / len(moves) if moves else None
            row["direction_hit_rate"] = (
                sum(m > 0 for m in moves) / len(moves) if moves else None)
        stats = dict(self.stats, unfinished_at_end=len(self.slots))
        return {"version": "0.4", "config": asdict(self.cfg), "summary": summary,
                "splits": splits(self.trades, self.first_ns or 0, self.last_ns, horizons, basis),
                "equity": equity_curves(self.trades, basis),
                "stats": stats, "prices": self.prices,
                "signals": self.signals, "trades": self.trades}


def summarize(trades: list[dict], horizons: tuple[int, ...], basis: str) -> list[dict]:
    rows = []
    for s in STRATEGIES:
        for h in horizons:
            ts = [t for t in trades if (t["strategy"], t["horizon_s"]) == (s, h)]
            pnl = [t[basis] for t in ts]
            equity = peak = drawdown = 0.0
            for x in pnl:
                equity += x
                peak = max(peak, equity)
                drawdown = max(drawdown, peak - equity)
            loss = -sum(x for x in pnl if x < 0)
            rows.append({
                "strategy": s, "horizon_s": h, "trades": len(ts), "basis": basis,
                "gross": sum(t["gross"] for t in ts),
                "net": sum(pnl) if basis == "net" else None,
                "win_rate": sum(x > 0 for x in pnl) / len(pnl) if pnl else None,
                "expectancy": sum(pnl) / len(pnl) if pnl else None,
                "profit_factor": sum(x for x in pnl if x > 0) / loss if loss else None,
                "max_drawdown": drawdown if pnl else None,
            })
    return rows


def splits(trades, start: int, end: int, horizons, basis: str) -> dict:
    """Chronological 60/20/20 by time. Trades crossing a boundary are purged."""
    a, b = start + (end - start) * 6 // 10, start + (end - start) * 8 // 10
    bounds = {"development": (start, a), "validation": (a, b), "test": (b, end + 1)}
    return {
        name: summarize([t for t in trades if lo <= t["signal_ns"] and t["exit_ns"] < hi],
                        horizons, basis)
        for name, (lo, hi) in bounds.items()
    }


def equity_curves(trades: list[dict], basis: str) -> dict:
    """Cumulative realised PnL per strategy and horizon, ordered by exit time."""
    curves: dict[str, list] = {}
    for t in sorted(trades, key=lambda x: x["exit_ns"]):
        curve = curves.setdefault(f"{t['strategy']}_{t['horizon_s']}s", [])
        curve.append((t["exit_ns"], (curve[-1][1] if curve else 0.0) + t[basis]))
    return curves


def _levels(rows: list[dict]) -> tuple:
    return tuple((x["price"], x["qty"]) for x in rows)


def replay(root: Path, cfg: Config, start_ms: int | None = None,
           end_ms: int | None = None) -> dict:
    """Replay all stored data, one hour partition at a time."""
    bt = Backtest(cfg)
    bt.from_ns = (start_ms or 0) * MS
    bases = read_stream(root, "baselines", "BTCUSDT").sort("recv_time_ns").to_dicts()
    hours: set[int] = set()
    for f in list_files(root, "depth", "BTCUSDT"):
        day, hour = f.parent.parent.name[5:], f.parent.name[5:]
        stamp = datetime.fromisoformat(f"{day}T{int(hour):02d}:00:00+00:00")
        hours.add(int(stamp.timestamp() * 1000))
    if not hours or not bases:
        raise ValueError(f"no BTCUSDT depth/baselines under {root}")
    bi = 0
    previous = None
    for start in sorted(h for h in hours if end_ms is None or h < end_ms):
        if previous is not None and start - previous > 3_600_000:
            bt._reset()
            bt.sync.start()
        previous = start
        events = []
        for stream, kind in (("trades", 0), ("depth", 1)):
            df = read_stream(root, stream, "BTCUSDT", start, start + 3_600_000)
            for r in df.to_dicts():
                ns = r["recv_time_ns"]
                if not ns:
                    ns = r["event_time_ms"] * MS
                    bt.stats["events_without_receive_time"] += 1
                events.append((ns, kind, r.get("final_update_id", r.get("trade_id")), r))
        events.sort(key=lambda e: e[:3])
        if end_ms is not None:
            events = [e for e in events if e[0] < end_ms * MS]
        for ns, kind, _, r in events:
            while bi < len(bases) and bases[bi]["recv_time_ns"] <= ns:
                b = bases[bi]
                bi += 1
                bt.snapshot(b["recv_time_ns"], DepthSnapshot(
                    "BTCUSDT", b["last_update_id"], 0, 0, _levels(b["bids"]), _levels(b["asks"])))
            if kind:
                bt.depth(ns, DepthEvent(
                    "BTCUSDT", r["event_time_ms"], r["transaction_time_ms"],
                    r["first_update_id"], r["final_update_id"], r["prev_final_update_id"],
                    _levels(r["bids"]), _levels(r["asks"]), ns))
            else:
                bt.trade(ns, AggTrade(
                    "BTCUSDT", r["trade_id"], r["price"], r["quantity"], r["trade_time_ms"],
                    r["event_time_ms"], r["buyer_is_maker"], ns))
    return bt.results()


def main() -> None:
    ap = argparse.ArgumentParser(description="OBIS strategy lab backtest")
    ap.add_argument("--data", type=Path, default=Path("data"))
    ap.add_argument("--qty", type=float, default=0.01)
    ap.add_argument("--fee-rate", type=float, help="e.g. 0.0005 = 5 bps per side")
    args = ap.parse_args()
    result = replay(args.data / "raw", Config(qty=args.qty, fee_rate=args.fee_rate))
    out = args.data / "research" / "strategy_lab" / f"{uuid.uuid4().hex}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("x") as fh:
        json.dump(result, fh, allow_nan=False)
    for row in result["summary"]:
        print(row)
    print(result["stats"], f"saved: {out}", sep="\n")


if __name__ == "__main__":
    main()

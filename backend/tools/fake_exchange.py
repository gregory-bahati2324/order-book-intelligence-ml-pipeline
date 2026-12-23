"""SIMULATED Binance USD-M Futures feed for UI development and offline demos.

*** This produces SYNTHETIC data. It is never used in production: the API only reports
*** ``data_source: "simulated"`` (and the UI shows a banner) when started with
*** OBIS_DATA_SOURCE=simulated.

Serves the two things the collector needs, speaking the real wire formats:
  * GET /fapi/v1/depth                 REST snapshot (consistent with the stream's update ids)
  * WS  /public/stream?streams=...     depthUpdate (U/u/pu) frames
  * WS  /market/stream?streams=...     aggTrade frames
  Like the real exchange it ROUTES streams: @depth is served on /public (and on legacy
  unrouted URLs) and @aggTrade only on /market. A connection never receives a stream it did
  not subscribe to, and an unrouted connection silently receives no trades.

Run:
    python -m tools.fake_exchange --port 9001 [--gap-every 45]
    OBIS_DATA_SOURCE=simulated OBIS_REST_BASE_URL=http://127.0.0.1:9001 \
    OBIS_WS_BASE_URL=ws://127.0.0.1:9001 python -m app
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import math
import random
import time
from collections.abc import Callable
from urllib.parse import parse_qs, urlparse

import orjson
from websockets.asyncio.server import serve

from app.orderbook.engine import OrderBook


class SimExchange:
    """Deterministic (seeded) random-walk order book that emits exchange-style diffs."""

    def __init__(
        self,
        symbol: str = "BTCUSDT",
        mid: float = 100_000.0,
        tick: float = 0.1,
        depth_levels: int = 1_200,
        seed: int = 1,
        clock_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ) -> None:
        self.symbol = symbol
        self.tick = tick
        self.depth_levels = depth_levels
        self.rng = random.Random(seed)
        self.clock_ms = clock_ms
        self.best_bid_idx = round(mid / tick) - 1  # spread starts at one tick
        self.best_ask_idx = self.best_bid_idx + 1
        self.book = OrderBook()
        self.last_u = 1_000_000
        self.trade_id = 5_000_000
        self.walls: dict[tuple[str, int], float] = {}
        self._next_wall_at = 0.0
        self._t = 0.0  # simulated seconds
        self.book.load(
            [(self.px(self.best_bid_idx - i), self.qty(i)) for i in range(depth_levels)],
            [(self.px(self.best_ask_idx + i), self.qty(i)) for i in range(depth_levels)],
        )

    # ------------------------------------------------------------------ helpers

    def px(self, idx: int) -> float:
        return round(idx * self.tick, 8)

    def qty(self, offset: int) -> float:
        base = 0.4 + 2.5 * math.exp(-offset / 25.0)
        return round(self.rng.lognormvariate(0, 0.6) * base, 3)

    def snapshot(self, limit: int = 1000) -> dict:
        return {
            "lastUpdateId": self.last_u,
            "E": self.clock_ms(),
            "T": self.clock_ms(),
            "bids": [[repr(p), repr(q)] for p, q in self.book.top_bids(limit)],
            "asks": [[repr(p), repr(q)] for p, q in self.book.top_asks(limit)],
        }

    # --------------------------------------------------------------------- step

    def step(self, dt: float = 0.1) -> list[tuple[str, bytes]]:
        """Advance the market by dt seconds. Returns [(kind, frame_bytes)] with kind in
        {"depth", "trade"}; the depth frame (if any) comes first."""
        self._t += dt
        rng = self.rng
        cb: dict[int, float] = {}  # bid idx -> new qty
        ca: dict[int, float] = {}
        trades: list[tuple[float, float, bool]] = []

        if rng.random() < 0.12:  # the touch moves 1-3 ticks
            k = rng.choice([1, 1, 1, 2, 2, 3])
            if rng.random() < 0.5:
                for j in range(k):
                    ca[self.best_ask_idx + j] = 0.0
                    cb[self.best_bid_idx + j + 1] = self.qty(0)
                self.best_bid_idx += k
                self.best_ask_idx += k
                for j in range(k):  # keep the far side of the book populated
                    ca[self.best_ask_idx + self.depth_levels - 1 - j] = self.qty(self.depth_levels)
            else:
                for j in range(k):
                    cb[self.best_bid_idx - j] = 0.0
                    ca[self.best_ask_idx - j - 1] = self.qty(0)
                self.best_bid_idx -= k
                self.best_ask_idx -= k
                for j in range(k):
                    cb[self.best_bid_idx - self.depth_levels + 1 + j] = self.qty(self.depth_levels)

        for _ in range(rng.randint(3, 7)):  # churn near the touch
            off = int(abs(rng.gauss(0, 12)))
            if rng.random() < 0.5:
                cb[self.best_bid_idx - off] = (
                    self.qty(off) if (off == 0 or rng.random() < 0.85) else 0.0
                )
            else:
                ca[self.best_ask_idx + off] = (
                    self.qty(off) if (off == 0 or rng.random() < 0.85) else 0.0
                )
        for _ in range(2):  # texture deeper in the book
            off = rng.randint(30, min(600, self.depth_levels - 1))
            if rng.random() < 0.5:
                cb[self.best_bid_idx - off] = self.qty(off)
            else:
                ca[self.best_ask_idx + off] = self.qty(off)

        self._walls(cb, ca)

        # trades consume the touch (never fully: the spread stays tight)
        def cur_qty(side: str, idx: int) -> float:
            changes = cb if side == "bid" else ca
            if idx in changes:
                return changes[idx]
            return self.book.qty_at(side, self.px(idx))

        bq, aq = cur_qty("bid", self.best_bid_idx), cur_qty("ask", self.best_ask_idx)
        imbalance = (bq - aq) / (bq + aq) if bq + aq > 0 else 0.0
        for _ in range(self._poisson(0.35)):
            buy = rng.random() < 0.5 + 0.25 * imbalance
            size = max(round(min(rng.lognormvariate(-1.8, 1.0), 25.0), 3), 0.001)
            idx = self.best_ask_idx if buy else self.best_bid_idx
            lvl_q = cur_qty("ask" if buy else "bid", idx)
            size = min(size, round(lvl_q * 0.7, 3))
            if size <= 0:
                continue
            (ca if buy else cb)[idx] = round(lvl_q - size, 3)
            # buyer_is_maker == True means the SELLER was the aggressor
            trades.append((self.px(idx), size, not buy))

        out: list[tuple[str, bytes]] = []
        bids = [(self.px(i), q) for i, q in cb.items()]
        asks = [(self.px(i), q) for i, q in ca.items()]
        if bids or asks:
            self.book.apply(bids, asks)
            first = self.last_u + 1
            last = first + rng.randint(0, 2)
            now = self.clock_ms()
            data = {
                "e": "depthUpdate", "E": now, "T": now - 1, "s": self.symbol,
                "U": first, "u": last, "pu": self.last_u,
                "b": [[repr(p), repr(q)] for p, q in bids],
                "a": [[repr(p), repr(q)] for p, q in asks],
            }  # fmt: skip
            self.last_u = last
            out.append(("depth", self._wrap("depth@100ms", data)))
        for price, qty, maker in trades:
            self.trade_id += 1
            now = self.clock_ms()
            data = {
                "e": "aggTrade", "E": now, "a": self.trade_id, "s": self.symbol,
                "p": repr(price), "q": repr(qty), "f": self.trade_id, "l": self.trade_id,
                "T": now - 1, "m": maker,
            }  # fmt: skip
            out.append(("trade", self._wrap("aggTrade", data)))
        return out

    def _wrap(self, stream: str, data: dict) -> bytes:
        return orjson.dumps({"stream": f"{self.symbol.lower()}@{stream}", "data": data})

    def _poisson(self, lam: float) -> int:
        limit, k, p = math.exp(-lam), 0, 1.0
        while True:
            p *= self.rng.random()
            if p <= limit:
                return k
            k += 1

    def _walls(self, cb: dict[int, float], ca: dict[int, float]) -> None:
        """Occasionally place a large resting order (a 'wall') that is later pulled."""
        if self._t >= self._next_wall_at:
            self._next_wall_at = self._t + self.rng.uniform(10, 25)
            off = self.rng.randint(15, 80)
            if self.rng.random() < 0.5:
                idx = self.best_bid_idx - off
                cb[idx] = round(self.qty(off) * 15, 3)
                self.walls[("b", idx)] = self._t + self.rng.uniform(40, 90)
            else:
                idx = self.best_ask_idx + off
                ca[idx] = round(self.qty(off) * 15, 3)
                self.walls[("a", idx)] = self._t + self.rng.uniform(40, 90)
        for (side, idx), until in list(self.walls.items()):
            if self._t >= until:
                (cb if side == "b" else ca)[idx] = self.qty(
                    abs(idx - (self.best_bid_idx if side == "b" else self.best_ask_idx))
                )
                del self.walls[(side, idx)]


def deliverable_kinds(request_path: str) -> set[str]:
    """Frame kinds a connection receives, following Binance USD-M routing: @depth on /public
    (and unrouted legacy URLs), @aggTrade on /market only, and only if subscribed."""
    url = urlparse(request_path)
    route = url.path.strip("/").split("/")[0]
    streams = parse_qs(url.query).get("streams", [""])[0].split("/")
    kinds: set[str] = set()
    if route != "market" and any("@depth" in x for x in streams):
        kinds.add("depth")
    if route == "market" and any("@aggTrade" in x for x in streams):
        kinds.add("trade")
    return kinds


@contextlib.asynccontextmanager
async def serve_sim(
    sim: SimExchange,
    host: str = "127.0.0.1",
    port: int = 0,
    speed: float = 1.0,
    gap_every_s: float = 0.0,
):
    """Start the REST + WebSocket servers and the market loop. Yields (rest_port, ws_port)
    — the same port, since both are served on one listener."""
    clients: dict = {}  # websocket -> frame kinds it should receive ({"depth", "trade"})

    async def ws_handler(ws):
        clients[ws] = deliverable_kinds(ws.request.path)
        try:
            await ws.wait_closed()
        finally:
            clients.pop(ws, None)

    async def process_request(connection, request):
        path = urlparse(request.path)
        if path.path == "/fapi/v1/depth":
            q = parse_qs(path.query)
            limit = min(int(q.get("limit", ["1000"])[0]), 1000)
            return connection.respond(200, orjson.dumps(sim.snapshot(limit)).decode())
        return None  # fall through to the WebSocket handshake

    server = await serve(ws_handler, host, port, process_request=process_request)
    real_port = next(iter(server.sockets)).getsockname()[1]
    next_gap = time.monotonic() + gap_every_s if gap_every_s else float("inf")

    async def loop():
        nonlocal next_gap
        dt = 0.1
        while True:
            await asyncio.sleep(dt / speed)
            frames = sim.step(dt)
            drop_depth = time.monotonic() >= next_gap
            if drop_depth:
                next_gap = time.monotonic() + gap_every_s
            for kind, frame in frames:
                if drop_depth and kind == "depth":
                    drop_depth = False  # state advanced but clients never see this event: a gap
                    continue
                for ws, kinds in list(clients.items()):
                    if kind not in kinds:
                        continue
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(ws.send(frame.decode()), 1.0)

    task = asyncio.create_task(loop())
    try:
        yield real_port, real_port
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        server.close()
        await server.wait_closed()


async def _main(args: argparse.Namespace) -> None:
    sim = SimExchange(args.symbol, args.mid, seed=args.seed)
    async with serve_sim(sim, args.host, args.port, args.speed, args.gap_every) as (port, _):
        print(f"SIMULATED exchange for {args.symbol} on http://{args.host}:{port} (synthetic data)")
        print(f"  OBIS_DATA_SOURCE=simulated OBIS_REST_BASE_URL=http://{args.host}:{port} "
              f"OBIS_WS_BASE_URL=ws://{args.host}:{port} python -m app")  # fmt: skip
        await asyncio.Event().wait()


def main() -> None:
    p = argparse.ArgumentParser(description="Simulated Binance USD-M feed (synthetic data)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=9001)
    p.add_argument("--symbol", default="BTCUSDT")
    p.add_argument("--mid", type=float, default=100_000.0)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--speed", type=float, default=1.0)
    p.add_argument("--gap-every", type=float, default=0.0, help="drop one event every N s")
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_main(p.parse_args()))


if __name__ == "__main__":
    main()

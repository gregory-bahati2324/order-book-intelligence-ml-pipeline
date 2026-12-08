"""WebSocket connection hub (transport-agnostic; the FastAPI route only adapts to it).

Design goals
------------
* Publishing is synchronous, O(subscribed clients) and NEVER awaits: a slow client cannot
  slow the analytics task, let alone ingestion.
* Per-client conflation: state-like channels (book, analytics, status) keep only the
  LATEST frame per client; if the client is slower than the publisher the older frames are
  overwritten (and counted). Trades use a bounded drop-oldest queue with a ``dropped``
  counter reported to the client, so loss is visible rather than silent.
* A client whose socket does not accept a frame within ``send_timeout_s`` is disconnected.
* Inbound messages are size-limited, schema-validated (Pydantic) and token-bucket
  rate-limited; protocol violations close the socket with code 1008.
* Frames for a symbol whose book is invalid are withheld: a ``status`` frame with
  ``book_valid=false`` purges cached/pending book and analytics frames.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, Protocol

import orjson
import structlog
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

log = structlog.get_logger()

Channel = Literal["book", "analytics", "trades", "status", "heatmap"]
ALL_CHANNELS: tuple[str, ...] = ("book", "analytics", "trades", "status", "heatmap")
MAX_INBOUND_BYTES = 4096
POLICY_VIOLATION = 1008
GOING_AWAY = 1001
TRY_AGAIN_LATER = 1013
HEAT_BUFFER = 120  # heatmap columns queued per client (2 minutes at 1 Hz)


class WebSocketLike(Protocol):
    async def send_text(self, data: str) -> None: ...

    async def close(self, code: int = 1000, reason: str | None = None) -> None: ...


class SubscribeMsg(BaseModel):
    op: Literal["subscribe"]
    channels: list[Channel] = Field(min_length=1, max_length=5)
    depth: int = Field(default=20, ge=1)
    interval_ms: int = Field(default=100, ge=1)


class UnsubscribeMsg(BaseModel):
    op: Literal["unsubscribe"]
    channels: list[Channel] = Field(min_length=1, max_length=4)


class PingMsg(BaseModel):
    op: Literal["ping"]


_INBOUND = TypeAdapter(
    Annotated[SubscribeMsg | UnsubscribeMsg | PingMsg, Field(discriminator="op")]
)


class HubError(Exception):
    """Fatal for the connection: the route closes the socket with ``code``."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(eq=False)
class ClientSession:
    id: int
    ws: WebSocketLike
    symbol: str
    send_timeout_s: float
    trade_buffer: int
    channels: set[str] = field(default_factory=set)
    depth: int = 20
    interval_s: float = 0.1
    latest: dict[str, dict[str, Any]] = field(default_factory=dict)
    trades: deque = field(default_factory=deque)
    heat: deque = field(default_factory=deque)
    control: deque = field(default_factory=deque)
    wakeup: asyncio.Event = field(default_factory=asyncio.Event)
    closed: bool = False
    unregistered: bool = False
    close_reason: str | None = None
    last_sent: float = 0.0
    tokens: float = 0.0
    token_stamp: float = 0.0
    task: asyncio.Task | None = None
    # metrics
    frames_sent: int = 0
    conflated: int = 0
    trades_dropped_total: int = 0
    trades_dropped_pending: int = 0
    heat_dropped_total: int = 0
    heat_dropped_pending: int = 0

    def __post_init__(self) -> None:
        self.trades = deque(maxlen=self.trade_buffer)
        self.heat = deque(maxlen=HEAT_BUFFER)

    def wake(self) -> None:
        self.wakeup.set()


class ConnectionHub:
    def __init__(
        self,
        symbols: set[str] | list[str],
        max_clients: int = 100,
        send_timeout_s: float = 5.0,
        min_interval_ms: int = 50,
        max_depth: int = 25,
        max_inbound_per_s: float = 20.0,
        trade_buffer: int = 500,
        max_cache_age_s: float = 2.0,
        clock=time.monotonic,
    ) -> None:
        self.symbols = {s.upper() for s in symbols}
        self.max_clients = max_clients
        self.send_timeout_s = send_timeout_s
        self.min_interval_ms = min_interval_ms
        self.max_depth = max_depth
        self.max_inbound_per_s = max_inbound_per_s
        self.trade_buffer = trade_buffer
        self.max_cache_age_s = max_cache_age_s
        self._clock = clock
        self._ids = itertools.count(1)
        self._sessions: dict[str, set[ClientSession]] = {s: set() for s in self.symbols}
        # latest published frame per (symbol, channel) with its publish time. A new subscriber
        # is only given one that is still fresh: a stalled publisher must not leave an old frame
        # that looks current.
        self._last: dict[tuple[str, str], tuple[dict[str, Any], float]] = {}
        self.total_connections = 0
        self.rejected_connections = 0
        self.disconnected_slow = 0

    # --------------------------------------------------------------- lifecycle

    def register(self, ws: WebSocketLike, symbol: str) -> ClientSession:
        symbol = symbol.upper()
        if symbol not in self.symbols:
            self.rejected_connections += 1
            raise HubError(POLICY_VIOLATION, f"unknown symbol {symbol!r}")
        if sum(len(v) for v in self._sessions.values()) >= self.max_clients:
            self.rejected_connections += 1
            raise HubError(TRY_AGAIN_LATER, "server at client capacity")
        now = self._clock()
        s = ClientSession(
            id=next(self._ids),
            ws=ws,
            symbol=symbol,
            send_timeout_s=self.send_timeout_s,
            trade_buffer=self.trade_buffer,
            tokens=self.max_inbound_per_s * 2,
            token_stamp=now,
        )
        self._sessions[symbol].add(s)
        self.total_connections += 1
        s.task = asyncio.get_running_loop().create_task(self._sender(s), name=f"ws-send-{s.id}")
        s.control.append(
            {
                "type": "hello",
                "symbol": symbol,
                "server_time_ms": int(time.time() * 1000),
                "channels": list(ALL_CHANNELS),
                "limits": {
                    "max_depth": self.max_depth,
                    "min_interval_ms": self.min_interval_ms,
                    "max_inbound_per_s": self.max_inbound_per_s,
                },
                "notice": "Experimental research data. Not trading advice or signals.",
            }
        )
        s.wake()
        return s

    async def unregister(self, s: ClientSession, code: int = 1000, reason: str = "") -> None:
        if s.unregistered:
            return
        s.unregistered = True
        s.closed = True
        s.close_reason = s.close_reason or reason or None
        self._sessions.get(s.symbol, set()).discard(s)
        s.wake()
        if s.task is not None and s.task is not asyncio.current_task():
            s.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await s.task
        with contextlib.suppress(Exception):
            await s.ws.close(code=code, reason=reason[:120] or None)

    async def close_all(self, code: int = GOING_AWAY, reason: str = "server shutting down") -> None:
        sessions = [s for group in self._sessions.values() for s in group]
        await asyncio.gather(*(self.unregister(s, code, reason) for s in sessions))

    @property
    def client_count(self) -> int:
        return sum(len(v) for v in self._sessions.values())

    # ------------------------------------------------------------- inbound path

    def handle_message(self, s: ClientSession, raw: str | bytes) -> None:
        """Process one client message. Replies are queued on the session. Raises HubError
        for violations that must close the connection."""
        now = self._clock()
        s.tokens = min(
            self.max_inbound_per_s * 2,
            s.tokens + (now - s.token_stamp) * self.max_inbound_per_s,
        )
        s.token_stamp = now
        if s.tokens < 1:
            raise HubError(POLICY_VIOLATION, "inbound message rate limit exceeded")
        s.tokens -= 1
        if len(raw) > MAX_INBOUND_BYTES:
            raise HubError(POLICY_VIOLATION, "message too large")
        try:
            msg = _INBOUND.validate_json(raw)
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(p) for p in first["loc"])
            self._reply_error(s, "invalid_message", f"{where}: {first['msg']}"[:200])
            return
        if isinstance(msg, PingMsg):
            s.control.append({"type": "pong", "server_time_ms": int(time.time() * 1000)})
        elif isinstance(msg, SubscribeMsg):
            if msg.depth > self.max_depth:
                self._reply_error(s, "invalid_depth", f"depth must be <= {self.max_depth}")
                return
            s.depth = msg.depth
            s.interval_s = max(msg.interval_ms, self.min_interval_ms) / 1000
            for ch in msg.channels:
                s.channels.add(ch)
                entry = self._last.get((s.symbol, ch))
                if entry is not None and ch not in ("trades", "heatmap"):
                    payload, at = entry
                    if now - at <= self.max_cache_age_s:
                        s.latest[ch] = payload
            s.control.append(
                {
                    "type": "subscribed",
                    "channels": sorted(s.channels),
                    "depth": s.depth,
                    "interval_ms": int(s.interval_s * 1000),
                }
            )
        else:
            for ch in msg.channels:
                s.channels.discard(ch)
                s.latest.pop(ch, None)
            s.control.append({"type": "unsubscribed", "channels": sorted(s.channels)})
        s.wake()

    @staticmethod
    def _reply_error(s: ClientSession, code: str, message: str) -> None:
        s.control.append({"type": "error", "code": code, "message": message})
        s.wake()

    # ------------------------------------------------------------ publish path

    def publish(self, symbol: str, channel: str, payload: dict[str, Any]) -> None:
        sessions = self._sessions.get(symbol)
        if sessions is None:
            return
        if channel == "status" and not payload.get("book_valid", False):
            self._invalidate(symbol)
        elif channel in ("book", "analytics"):
            self._last[(symbol, channel)] = (payload, self._clock())
        if channel == "status":
            self._last[(symbol, "status")] = (payload, self._clock())
        for s in sessions:
            if channel in s.channels:
                if channel in s.latest:
                    s.conflated += 1
                s.latest[channel] = payload
                s.wake()

    def publish_trades(self, symbol: str, trades: list[dict[str, Any]]) -> None:
        sessions = self._sessions.get(symbol)
        if not sessions or not trades:
            return
        for s in sessions:
            if "trades" in s.channels:
                for t in trades:
                    if len(s.trades) == s.trades.maxlen:
                        s.trades_dropped_pending += 1
                        s.trades_dropped_total += 1
                    s.trades.append(t)
                s.wake()

    def publish_heatmap(self, symbol: str, payload: dict[str, Any]) -> None:
        """One heatmap column. Queued (not conflated): each column is a distinct observation;
        if a client falls more than HEAT_BUFFER columns behind, the oldest are dropped and the
        loss is reported in the next frame's ``dropped`` field."""
        sessions = self._sessions.get(symbol)
        if not sessions:
            return
        for s in sessions:
            if "heatmap" in s.channels:
                if len(s.heat) == s.heat.maxlen:
                    s.heat_dropped_pending += 1
                    s.heat_dropped_total += 1
                s.heat.append(payload)
                s.wake()

    def _invalidate(self, symbol: str) -> None:
        self._last.pop((symbol, "book"), None)
        self._last.pop((symbol, "analytics"), None)
        for s in self._sessions.get(symbol, ()):
            s.latest.pop("book", None)
            s.latest.pop("analytics", None)

    # ------------------------------------------------------------- sender loop

    def _trim_book(self, s: ClientSession, p: dict[str, Any]) -> dict[str, Any]:
        if s.depth >= len(p["bids"]) and s.depth >= len(p["asks"]):
            return p
        b, a = p["bids"][: s.depth], p["asks"][: s.depth]
        return {
            **p,
            "bids": b,
            "asks": a,
            "max_qty": max([lv[1] for lv in b + a], default=0.0),
            "max_cum": max(b[-1][2] if b else 0.0, a[-1][2] if a else 0.0),
        }

    def _collect(self, s: ClientSession) -> list[bytes]:
        out: list[bytes] = []
        for ch in ("status", "book", "analytics"):
            p = s.latest.pop(ch, None)
            if p is not None:
                out.append(orjson.dumps(self._trim_book(s, p) if ch == "book" else p))
        while s.heat:
            col = s.heat.popleft()
            dropped, s.heat_dropped_pending = s.heat_dropped_pending, 0
            out.append(orjson.dumps({**col, "dropped": dropped}))
        if s.trades:
            payload = {
                "type": "trades",
                "symbol": s.symbol,
                "trades": list(s.trades),
                "dropped": s.trades_dropped_pending,
            }
            s.trades.clear()
            s.trades_dropped_pending = 0
            out.append(orjson.dumps(payload))
        return out

    async def _send(self, s: ClientSession, data: bytes) -> None:
        await asyncio.wait_for(s.ws.send_text(data.decode()), s.send_timeout_s)
        s.frames_sent += 1

    async def _sender(self, s: ClientSession) -> None:
        loop = asyncio.get_running_loop()
        try:
            while not s.closed:
                await s.wakeup.wait()
                s.wakeup.clear()
                while s.control:  # acks/errors are never paced
                    await self._send(s, orjson.dumps(s.control.popleft()))
                if not (s.latest or s.trades or s.heat):
                    continue
                wait = s.last_sent + s.interval_s - loop.time()
                if wait > 0:
                    await asyncio.sleep(wait)
                for frame in self._collect(s):
                    await self._send(s, frame)
                s.last_sent = loop.time()
                if s.latest or s.trades or s.heat:  # something arrived while we were sending
                    s.wake()
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            self.disconnected_slow += 1
            s.close_reason = "send timeout (slow client)"
            log.warning("ws_client_too_slow", client=s.id, symbol=s.symbol)
            asyncio.get_running_loop().create_task(self.unregister(s, TRY_AGAIN_LATER, "too slow"))
        except Exception as exc:  # socket gone etc.
            s.close_reason = f"send failed: {type(exc).__name__}"
            asyncio.get_running_loop().create_task(self.unregister(s, 1011, "send failed"))

    # ------------------------------------------------------------------ stats

    def stats(self) -> dict[str, Any]:
        sess = [s for g in self._sessions.values() for s in g]
        return {
            "clients": len(sess),
            "total_connections": self.total_connections,
            "rejected_connections": self.rejected_connections,
            "disconnected_slow": self.disconnected_slow,
            "frames_sent": sum(s.frames_sent for s in sess),
            "conflated": sum(s.conflated for s in sess),
            "trades_dropped": sum(s.trades_dropped_total for s in sess),
            "heatmap_dropped": sum(s.heat_dropped_total for s in sess),
        }

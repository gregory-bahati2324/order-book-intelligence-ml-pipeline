"""Resilient WebSocket stream runner: exponential backoff with jitter, health callbacks.

The connection factory is injected so reconnection behavior is testable without a network.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

import structlog

log = structlog.get_logger()


PUBLIC_PATH = "/public"  # high-frequency public data: @depth, @depth@100ms
MARKET_PATH = "/market"  # regular market data: @aggTrade


def stream_url(ws_base: str, symbol: str, depth_speed: str = "100ms") -> str:
    """LEGACY unrouted combined URL, kept only for compatibility with custom endpoints.

    Binance USD-M Futures decommissioned the unrouted ``/stream`` and ``/ws`` URLs (after
    2026-04-23): an unrouted connection only receives ``/public`` streams, so ``@aggTrade``
    is silently never delivered on it. The collector uses ``routed_stream_urls`` instead.
    """
    s = symbol.lower()
    return f"{ws_base}/stream?streams={s}@depth@{depth_speed}/{s}@aggTrade"


def routed_stream_urls(
    ws_base: str,
    symbol: str,
    depth_speed: str = "100ms",
    public_path: str = PUBLIC_PATH,
    market_path: str = MARKET_PATH,
) -> tuple[str, str]:
    """(depth_url, trade_url): one routed combined-stream URL per Binance traffic class.

    ``@depth`` lives on ``/public`` and ``@aggTrade`` on ``/market``, so they need two
    connections. Empty paths give plain ``/stream`` URLs for self-hosted simulators.
    """
    s, base = symbol.lower(), ws_base.rstrip("/")
    return (
        f"{base}{public_path}/stream?streams={s}@depth@{depth_speed}",
        f"{base}{market_path}/stream?streams={s}@aggTrade",
    )


def backoff_delay(attempt: int, initial: float, maximum: float, rng: random.Random) -> float:
    base = min(maximum, initial * (2**attempt))
    return base * (0.5 + rng.random() / 2)  # jitter in [0.5, 1.0] of base


class StreamRunner:
    def __init__(
        self,
        url: str,
        connect: Callable[[str], Any],
        on_message: Callable[[bytes | str, int], None],
        on_connect: Callable[[], None] = lambda: None,
        on_disconnect: Callable[[str], None] = lambda reason: None,
        backoff_initial: float = 1.0,
        backoff_max: float = 60.0,
        stable_after_s: float = 30.0,
        idle_timeout_s: float | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self.url, self._connect, self._on_message = url, connect, on_message
        self._on_connect, self._on_disconnect = on_connect, on_disconnect
        self._init, self._max, self._stable = backoff_initial, backoff_max, stable_after_s
        self._idle = idle_timeout_s
        self._sleep, self._rng = sleep, rng or random.Random()
        self._stop = False
        self.connected = False
        self.reconnects = 0
        self.last_message_ns = 0

    def stop(self) -> None:
        self._stop = True

    async def run(self) -> None:
        attempt = 0
        while not self._stop:
            started = time.monotonic()
            reason = "closed"
            try:
                async with self._connect(self.url) as ws:
                    self.connected = True
                    self._on_connect()
                    it = ws.__aiter__()
                    while not self._stop:
                        try:
                            if self._idle:
                                raw = await asyncio.wait_for(it.__anext__(), self._idle)
                            else:
                                raw = await it.__anext__()
                        except StopAsyncIteration:
                            break
                        except TimeoutError as exc:
                            # Connection looks open but is silent: treat as dead.
                            raise ConnectionError(f"no message for {self._idle}s") from exc
                        self.last_message_ns = time.time_ns()
                        self._on_message(raw, self.last_message_ns)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - any transport failure means reconnect
                reason = f"{type(exc).__name__}: {exc}"
            finally:
                if self.connected:
                    self.connected = False
                    self._on_disconnect(reason)
            if self._stop:
                break
            attempt = 0 if time.monotonic() - started >= self._stable else attempt + 1
            self.reconnects += 1
            delay = backoff_delay(attempt, self._init, self._max, self._rng)
            log.warning("ws_reconnect", reason=reason, delay_s=round(delay, 2), attempt=attempt)
            await self._sleep(delay)

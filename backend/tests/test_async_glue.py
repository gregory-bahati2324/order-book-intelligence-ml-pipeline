import asyncio
import random

import httpx
import pytest

from app.exchanges.binance.client import BinanceRestClient, SnapshotError
from app.exchanges.binance.models import DepthEvent, DepthSnapshot
from app.exchanges.binance.websocket import StreamRunner, backoff_delay, stream_url
from app.orderbook.manager import OrderBookManager
from app.orderbook.synchronizer import SyncState


def ev(U, u, pu, bids=(), asks=()):
    return DepthEvent("BTCUSDT", 0, 0, U, u, pu, tuple(bids), tuple(asks))


def snap(last_id, bids=((100.0, 1.0),), asks=((101.0, 1.0),)):
    return DepthSnapshot("BTCUSDT", last_id, 0, 0, tuple(bids), tuple(asks))


# --------------------------------------------------------------- REST client


def rest(handler):
    transport = httpx.MockTransport(handler)
    return BinanceRestClient(
        "https://x", httpx.AsyncClient(transport=transport, base_url="https://x")
    )


async def test_rest_fetch_depth_ok():
    seen = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        body = {"lastUpdateId": 7, "bids": [["1", "2"]], "asks": [["3", "4"]]}
        return httpx.Response(200, json=body)

    s = await rest(handler).fetch_depth("btcusdt", 1000)
    assert s.last_update_id == 7 and s.symbol == "BTCUSDT"
    assert "/fapi/v1/depth" in seen["url"] and "symbol=BTCUSDT" in seen["url"]
    assert "limit=1000" in seen["url"]


@pytest.mark.parametrize("status", [418, 429, 500])
async def test_rest_error_statuses(status):
    with pytest.raises(SnapshotError):
        await rest(lambda r: httpx.Response(status, text="no")).fetch_depth("BTCUSDT")


async def test_rest_bad_payload():
    with pytest.raises(SnapshotError):
        await rest(lambda r: httpx.Response(200, json={"oops": 1})).fetch_depth("BTCUSDT")


# ----------------------------------------------------------------- websocket


def test_stream_url_and_backoff_bounds():
    assert (
        stream_url("wss://h", "BTCUSDT")
        == "wss://h/stream?streams=btcusdt@depth@100ms/btcusdt@aggTrade"
    )
    rng = random.Random(0)
    delays = [backoff_delay(a, 1.0, 60.0, rng) for a in range(12)]
    assert all(0.5 <= d <= 60.0 for d in delays)
    assert max(delays) > 20  # grows toward the cap


class FakeWS:
    def __init__(self, messages, fail_after=None):
        self.messages, self.fail_after = messages, fail_after

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for m in self.messages:
            yield m
        if self.fail_after:
            raise ConnectionError("dropped")


async def test_stream_runner_reconnects_with_backoff_and_callbacks():
    scripts = [
        FakeWS([b"a", b"b"], fail_after=True),
        FakeWS([b"c"], fail_after=True),
        FakeWS([b"d"]),
    ]
    got, events, sleeps = [], [], []
    runner_holder = {}

    async def fake_sleep(d):
        sleeps.append(d)

    def connect(url):
        if not scripts:
            runner_holder["r"].stop()
            raise ConnectionError("no more")
        return scripts.pop(0)

    r = StreamRunner(
        "wss://x",
        connect,
        on_message=lambda raw, ts: got.append(raw),
        on_connect=lambda: events.append("up"),
        on_disconnect=lambda reason: events.append("down"),
        sleep=fake_sleep,
        rng=random.Random(1),
    )
    runner_holder["r"] = r
    await asyncio.wait_for(r.run(), 2)
    assert got == [b"a", b"b", b"c", b"d"]
    assert events[:4] == ["up", "down", "up", "down"]
    assert r.reconnects >= 3 and len(sleeps) >= 3
    assert sleeps[1] > 0 and all(s <= 60 for s in sleeps)


# --------------------------------------------------------------- book manager


async def wait_for(pred, limit_s=2.0):
    end = asyncio.get_running_loop().time() + limit_s
    while not pred():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.005)


async def test_manager_initial_sync_single_inflight_fetch():
    calls = []

    async def fetch():
        calls.append(1)
        await asyncio.sleep(0.02)
        return snap(100)

    states = []
    m = OrderBookManager("BTCUSDT", fetch, retry_delay_s=0.01, on_state_change=states.append)
    m.connection_opened()
    for e in (ev(90, 95, 89), ev(96, 105, 95), ev(106, 110, 105)):
        m.handle_event(e)
    await wait_for(lambda: m.state is SyncState.SYNCED)
    assert len(calls) == 1  # many NEED_SNAPSHOT signals, one fetch
    assert m.synced_book().best_bid == (100.0, 1.0)
    assert SyncState.SYNCED in states


async def test_manager_gap_triggers_resync_and_hides_book():
    snaps = [snap(100), snap(124)]

    async def fetch():
        return snaps.pop(0)

    m = OrderBookManager("BTCUSDT", fetch, retry_delay_s=0.01)
    m.connection_opened()
    m.handle_event(ev(96, 105, 95))
    await wait_for(lambda: m.state is SyncState.SYNCED)
    m.handle_event(ev(120, 125, 119))  # gap
    assert m.state is SyncState.INVALID and m.synced_book() is None
    m.handle_event(ev(126, 130, 125, bids=[(100.0, 3.0)]))
    await wait_for(lambda: m.state is SyncState.SYNCED)
    assert m.synced_book().best_bid == (100.0, 3.0)
    assert m.sync.resync_count == 1


async def test_manager_retries_failed_and_stale_snapshots():
    attempts = []

    async def fetch():
        attempts.append(1)
        if len(attempts) == 1:
            raise SnapshotError("boom")
        if len(attempts) == 2:
            return snap(100)  # too old for buffer starting at U=200
        return snap(205)

    m = OrderBookManager("BTCUSDT", fetch, retry_delay_s=0.01)
    m.connection_opened()
    m.handle_event(ev(200, 210, 199))
    await wait_for(lambda: len(attempts) >= 2)
    m.handle_event(ev(211, 220, 210))  # keep feeding while resyncing
    await wait_for(lambda: m.state is SyncState.SYNCED)
    assert len(attempts) >= 3


async def test_manager_disconnect_clears_state_and_cancels_fetch():
    async def fetch():
        await asyncio.sleep(10)
        return snap(1)

    m = OrderBookManager("BTCUSDT", fetch)
    m.connection_opened()
    await asyncio.sleep(0.01)
    m.connection_closed()
    assert m.state is SyncState.DISCONNECTED and m.synced_book() is None
    await m.aclose()

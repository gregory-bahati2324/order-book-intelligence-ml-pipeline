import asyncio
import time

import orjson
import pytest

from app.api.websocket.hub import (
    GOING_AWAY,
    POLICY_VIOLATION,
    TRY_AGAIN_LATER,
    ConnectionHub,
    HubError,
)
from tests.helpers import wait_for


class FakeWS:
    def __init__(self, block: asyncio.Event | None = None, delay: float = 0.0):
        self.sent: list[dict] = []
        self.closed: tuple | None = None
        self.block = block
        self.delay = delay

    async def send_text(self, data: str) -> None:
        if self.block is not None:
            await self.block.wait()
        if self.delay:
            await asyncio.sleep(self.delay)
        self.sent.append(orjson.loads(data))

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.closed = (code, reason)

    def of_type(self, t: str) -> list[dict]:
        return [m for m in self.sent if m["type"] == t]


def sub(channels=("book",), depth=20, interval_ms=50) -> str:
    return orjson.dumps(
        {"op": "subscribe", "channels": list(channels), "depth": depth, "interval_ms": interval_ms}
    ).decode()


def book(seq: int, n_levels: int = 5) -> dict:
    bids = [[100.0 - i, 1.0, float(i + 1), 0] for i in range(n_levels)]
    asks = [[101.0 + i, 2.0, 2.0 * (i + 1), 0] for i in range(n_levels)]
    return {"type": "book", "symbol": "BTCUSDT", "seq": seq, "bids": bids, "asks": asks,
            "max_qty": 2.0, "max_cum": 2.0 * n_levels}  # fmt: skip


def status(valid: bool, seq: int = 1) -> dict:
    return {"type": "status", "symbol": "BTCUSDT", "seq": seq, "book_valid": valid}


def make_hub(**kw) -> ConnectionHub:
    return ConnectionHub(["BTCUSDT", "ETHUSDT"], min_interval_ms=10, **kw)


async def connect(hub, ws=None, symbol="BTCUSDT"):
    ws = ws or FakeWS()
    s = hub.register(ws, symbol)
    return s, ws


# --------------------------------------------------------------- registration


async def test_hello_on_connect_and_unknown_symbol_rejected():
    hub = make_hub()
    s, ws = await connect(hub)
    await wait_for(lambda: ws.of_type("hello"))
    assert ws.sent[0]["symbol"] == "BTCUSDT" and "Not trading advice" in ws.sent[0]["notice"]
    with pytest.raises(HubError) as e:
        hub.register(FakeWS(), "DOGEUSDT")
    assert e.value.code == POLICY_VIOLATION
    await hub.close_all()


async def test_capacity_limit():
    hub = make_hub(max_clients=2)
    await connect(hub)
    await connect(hub)
    with pytest.raises(HubError) as e:
        hub.register(FakeWS(), "BTCUSDT")
    assert e.value.code == TRY_AGAIN_LATER and hub.rejected_connections == 1
    await hub.close_all()


async def test_unregister_is_idempotent_and_frees_capacity():
    hub = make_hub(max_clients=1)
    s, ws = await connect(hub)
    await hub.unregister(s, 1000, "bye")
    await hub.unregister(s, 1000, "bye again")
    assert hub.client_count == 0 and ws.closed == (1000, "bye")
    await connect(hub)  # capacity is available again
    await hub.close_all()


# ----------------------------------------------------------------- validation


async def test_subscription_validation_errors_do_not_close_connection():
    hub = make_hub(max_depth=10)
    s, ws = await connect(hub)
    for bad in ("not json", "[]", '{"op":"explode"}', '{"op":"subscribe","channels":["nope"]}',
                '{"op":"subscribe","channels":[]}', '{"op":"subscribe","channels":["book"],"depth":0}',
                '{"op":"subscribe","channels":["book"],"depth":11}'):  # fmt: skip
        hub.handle_message(s, bad)
    await wait_for(lambda: len(ws.of_type("error")) == 7)
    codes = {m["code"] for m in ws.of_type("error")}
    assert codes == {"invalid_message", "invalid_depth"}
    assert s.channels == set() and not s.closed
    hub.handle_message(s, '{"op":"ping"}')
    await wait_for(lambda: ws.of_type("pong"))
    await hub.close_all()


async def test_subscribe_ack_clamps_interval_and_unsubscribe():
    hub = ConnectionHub(["BTCUSDT"], min_interval_ms=50)
    s, ws = await connect(hub)
    hub.handle_message(s, sub(("book", "status"), depth=7, interval_ms=1))
    await wait_for(lambda: ws.of_type("subscribed"))
    ack = ws.of_type("subscribed")[0]
    assert ack["channels"] == ["book", "status"] and ack["depth"] == 7 and ack["interval_ms"] == 50
    hub.handle_message(s, '{"op":"unsubscribe","channels":["book"]}')
    await wait_for(lambda: ws.of_type("unsubscribed"))
    assert s.channels == {"status"}
    await hub.close_all()


async def test_oversized_and_rate_limited_inbound_are_fatal():
    hub = make_hub()
    s, _ = await connect(hub)
    with pytest.raises(HubError) as e:
        hub.handle_message(s, "x" * 5000)
    assert e.value.code == POLICY_VIOLATION
    fake_now = [0.0]
    hub2 = ConnectionHub(["BTCUSDT"], max_inbound_per_s=5, clock=lambda: fake_now[0])
    s2, _ = await connect(hub2)
    for _ in range(10):  # burst capacity is 2x the per-second rate
        hub2.handle_message(s2, '{"op":"ping"}')
    with pytest.raises(HubError) as e:
        hub2.handle_message(s2, '{"op":"ping"}')
    assert "rate limit" in e.value.message
    fake_now[0] += 1.0  # tokens refill with time
    hub2.handle_message(s2, '{"op":"ping"}')
    await hub.close_all()
    await hub2.close_all()


# -------------------------------------------------------------------- routing


async def test_publish_routes_by_symbol_and_subscription():
    hub = make_hub()
    s1, w1 = await connect(hub)
    s2, w2 = await connect(hub, symbol="ETHUSDT")
    s3, w3 = await connect(hub)
    hub.handle_message(s1, sub(("book",)))
    hub.handle_message(s2, sub(("book",)))
    hub.handle_message(s3, sub(("analytics",)))
    hub.publish("BTCUSDT", "book", book(1))
    await wait_for(lambda: w1.of_type("book"))
    await asyncio.sleep(0.05)
    assert len(w1.of_type("book")) == 1
    assert not w2.of_type("book")  # other symbol
    assert not w3.of_type("book")  # not subscribed to that channel
    await hub.close_all()


async def test_new_subscriber_gets_cached_latest_frame_immediately():
    hub = make_hub()
    hub.publish("BTCUSDT", "book", book(7))
    s, ws = await connect(hub)
    hub.handle_message(s, sub(("book",)))
    await wait_for(lambda: ws.of_type("book"))
    assert ws.of_type("book")[0]["seq"] == 7
    await hub.close_all()


async def test_depth_trimming_recomputes_bar_scales():
    hub = make_hub()
    s, ws = await connect(hub)
    hub.handle_message(s, sub(("book",), depth=2))
    hub.publish("BTCUSDT", "book", book(1, n_levels=5))
    await wait_for(lambda: ws.of_type("book"))
    f = ws.of_type("book")[0]
    assert len(f["bids"]) == 2 and len(f["asks"]) == 2
    assert f["max_cum"] == pytest.approx(4.0)  # 2 ask levels x qty 2, not the untrimmed 10
    await hub.close_all()


# ------------------------------------------------- backpressure / conflation


async def test_slow_client_gets_only_latest_and_never_slows_publisher_or_peers():
    hub = make_hub(send_timeout_s=10)
    gate = asyncio.Event()
    slow, slow_ws = await connect(hub, FakeWS(block=gate))
    fast, fast_ws = await connect(hub)
    for s in (slow, fast):
        hub.handle_message(s, sub(("book",), interval_ms=10))
    t0 = time.perf_counter()
    for seq in range(1, 201):
        hub.publish("BTCUSDT", "book", book(seq))
        if seq % 20 == 0:
            await asyncio.sleep(0.015)  # let the fast client's sender run
    publish_time = time.perf_counter() - t0
    assert publish_time < 1.0  # publishing never waits on any client
    await wait_for(lambda: fast_ws.of_type("book") and fast_ws.of_type("book")[-1]["seq"] == 200)
    assert len(fast_ws.of_type("book")) > 3  # the healthy client kept receiving
    assert not slow_ws.of_type("book")  # still blocked inside send_text
    gate.set()  # slow client wakes up
    await wait_for(lambda: slow_ws.of_type("book"))
    await wait_for(lambda: slow_ws.of_type("book")[-1]["seq"] == 200)
    assert len(slow_ws.of_type("book")) <= 3  # stale frames were conflated away, not queued
    assert slow.conflated > 100
    await hub.close_all()


async def test_interval_pacing_limits_frame_rate():
    hub = make_hub()
    s, ws = await connect(hub)
    hub.handle_message(s, sub(("book",), interval_ms=100))
    await wait_for(lambda: ws.of_type("subscribed"))
    t0 = time.perf_counter()
    seq = 0
    while time.perf_counter() - t0 < 0.45:
        seq += 1
        hub.publish("BTCUSDT", "book", book(seq))
        await asyncio.sleep(0.005)
    await wait_for(lambda: ws.of_type("book") and ws.of_type("book")[-1]["seq"] >= seq - 1)
    n = len(ws.of_type("book"))
    assert 3 <= n <= 7, f"expected ~5 frames at 100 ms pacing, got {n}"
    await hub.close_all()


async def test_trades_queue_is_bounded_drop_oldest_and_reports_loss():
    hub = make_hub(trade_buffer=5)
    s, ws = await connect(hub)
    hub.handle_message(s, sub(("trades",)))
    await wait_for(lambda: ws.of_type("subscribed"))
    hub.publish_trades("BTCUSDT", [{"id": i} for i in range(20)])
    await wait_for(lambda: ws.of_type("trades"))
    f = ws.of_type("trades")[0]
    assert [t["id"] for t in f["trades"]] == [15, 16, 17, 18, 19] and f["dropped"] == 15
    hub.publish_trades("BTCUSDT", [{"id": 99}])
    await wait_for(lambda: len(ws.of_type("trades")) == 2)
    assert ws.of_type("trades")[1]["dropped"] == 0  # the counter reports loss once
    await hub.close_all()


async def test_stuck_client_is_disconnected_without_affecting_others():
    hub = make_hub(send_timeout_s=0.1)
    stuck, stuck_ws = await connect(hub, FakeWS(block=asyncio.Event()))
    ok, ok_ws = await connect(hub)
    for s in (stuck, ok):
        hub.handle_message(s, sub(("book",)))
    hub.publish("BTCUSDT", "book", book(1))
    await wait_for(lambda: stuck_ws.closed is not None, 3)
    assert stuck_ws.closed[0] == TRY_AGAIN_LATER and hub.disconnected_slow >= 1
    assert hub.client_count == 1
    hub.publish("BTCUSDT", "book", book(2))
    await wait_for(lambda: ok_ws.of_type("book") and ok_ws.of_type("book")[-1]["seq"] == 2)
    await hub.close_all()


async def test_send_failure_drops_client():
    class BrokenWS(FakeWS):
        async def send_text(self, data):
            raise ConnectionResetError("gone")

    hub = make_hub()
    _, ws = await connect(hub, BrokenWS())
    await wait_for(lambda: ws.closed is not None)
    assert hub.client_count == 0
    await hub.close_all()


# ---------------------------------------------------------------- invalidation


async def test_invalid_status_purges_pending_and_cached_book_frames():
    hub = make_hub()
    gate = asyncio.Event()
    s, ws = await connect(hub, FakeWS(block=gate))
    hub.handle_message(s, sub(("book", "analytics", "status")))
    hub.publish("BTCUSDT", "book", book(1))
    hub.publish("BTCUSDT", "analytics", {"type": "analytics", "seq": 1})
    assert "book" in s.latest and "analytics" in s.latest
    hub.publish("BTCUSDT", "status", status(False))  # book became invalid
    assert "book" not in s.latest and "analytics" not in s.latest
    late, late_ws = await connect(hub)  # a later subscriber must not receive the stale book
    hub.handle_message(late, sub(("book", "status")))
    await wait_for(lambda: late_ws.of_type("status"))
    await asyncio.sleep(0.05)
    assert not late_ws.of_type("book") and late_ws.of_type("status")[0]["book_valid"] is False
    gate.set()
    await wait_for(lambda: ws.of_type("status"))
    assert not ws.of_type("book") and not ws.of_type("analytics")
    await hub.close_all()


async def test_close_all_notifies_clients():
    hub = make_hub()
    _, w1 = await connect(hub)
    _, w2 = await connect(hub, symbol="ETHUSDT")
    await hub.close_all()
    assert w1.closed[0] == GOING_AWAY and w2.closed[0] == GOING_AWAY and hub.client_count == 0


# --------------------------------------------------------------- heatmap channel


def heat(ts: int) -> dict:
    return {"type": "heatmap", "symbol": "BTCUSDT", "ts_ms": ts, "seq": ts, "mid": 100.0,
            "bucket": 1.0, "bids": [[99.0, 1.0]], "asks": [[101.0, 2.0]]}  # fmt: skip


async def test_heatmap_columns_are_queued_in_order_not_conflated():
    hub = make_hub()
    s, ws = await connect(hub)
    hub.handle_message(s, sub(("heatmap",), interval_ms=50))
    await wait_for(lambda: ws.of_type("subscribed"))
    for ts in range(1, 6):  # five columns land before the sender runs
        hub.publish_heatmap("BTCUSDT", heat(ts))
    await wait_for(lambda: len(ws.of_type("heatmap")) == 5)
    assert [f["ts_ms"] for f in ws.of_type("heatmap")] == [1, 2, 3, 4, 5]
    assert all(f["dropped"] == 0 for f in ws.of_type("heatmap"))
    await hub.close_all()


async def test_heatmap_queue_is_bounded_and_reports_loss():
    from app.api.websocket.hub import HEAT_BUFFER

    gate = asyncio.Event()
    hub = make_hub()
    s, ws = await connect(hub, FakeWS(block=gate))
    hub.handle_message(s, sub(("heatmap",)))
    for ts in range(HEAT_BUFFER + 10):
        hub.publish_heatmap("BTCUSDT", heat(ts))
    assert len(s.heat) == HEAT_BUFFER and s.heat_dropped_pending == 10
    gate.set()
    await wait_for(lambda: len(ws.of_type("heatmap")) == HEAT_BUFFER)
    cols = ws.of_type("heatmap")
    assert cols[0]["ts_ms"] == 10 and cols[0]["dropped"] == 10  # oldest ten were dropped
    assert all(c["dropped"] == 0 for c in cols[1:])
    assert hub.stats()["heatmap_dropped"] == 10
    await hub.close_all()


async def test_heatmap_not_delivered_without_subscription_or_to_other_symbols():
    hub = make_hub()
    s1, w1 = await connect(hub)
    s2, w2 = await connect(hub, symbol="ETHUSDT")
    hub.handle_message(s1, sub(("book",)))
    hub.handle_message(s2, sub(("heatmap",)))
    hub.publish_heatmap("BTCUSDT", heat(1))
    await asyncio.sleep(0.1)
    assert not w1.of_type("heatmap") and not w2.of_type("heatmap")
    await hub.close_all()


async def test_stale_cached_frames_are_not_served_to_new_subscribers():
    now = [100.0]
    hub = ConnectionHub(["BTCUSDT"], min_interval_ms=10, max_cache_age_s=2.0, clock=lambda: now[0])
    hub.publish("BTCUSDT", "book", book(1))
    hub.publish("BTCUSDT", "status", status(True))
    now[0] += 1.5  # still fresh
    s1, w1 = await connect(hub)
    hub.handle_message(s1, sub(("book", "status")))
    await wait_for(lambda: w1.of_type("book") and w1.of_type("status"))
    now[0] += 1.0  # now 2.5 s old: a stalled publisher must not leave a frame that looks current
    s2, w2 = await connect(hub)
    hub.handle_message(s2, sub(("book", "status")))
    await wait_for(lambda: w2.of_type("subscribed"))
    await asyncio.sleep(0.1)
    assert not w2.of_type("book") and not w2.of_type("status")
    hub.publish("BTCUSDT", "book", book(2))  # fresh data flows normally again
    await wait_for(lambda: w2.of_type("book") and w2.of_type("book")[-1]["seq"] == 2)
    await hub.close_all()

"""Real uvicorn server + real Collector + fake Binance (local WebSocket/HTTP servers),
exercised through real HTTP and WebSocket clients."""

import asyncio
import contextlib
import json
import time

import httpx
import orjson
import pytest
import uvicorn
import websockets

from app.config.settings import Settings
from app.main import create_app
from tests.helpers import T0_MS, depth_frame, make_stream, trade_frame, wait_for
from tests.test_collector_e2e import start_fake_binance


def make_settings(tmp_path, http_port, ws_port, **kw) -> Settings:
    base = dict(
        symbols=["BTCUSDT"],
        rest_base_url=f"http://127.0.0.1:{http_port}",
        ws_base_url=f"ws://127.0.0.1:{ws_port}",
        data_dir=tmp_path,
        storage_min_free_bytes=0,
        storage_flush_interval_s=0.2,
        backoff_initial_s=0.05,
        backoff_max_s=0.1,
        snapshot_interval_s=0.1,
        publish_interval_ms=40,
        ws_idle_timeout_s=30,
        cors_origins=["http://localhost:5173"],
        log_level="WARNING",
    )
    base.update(kw)
    return Settings(**base)


@contextlib.asynccontextmanager
async def running_api(settings):
    app = create_app(settings)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", ws_max_size=65536)
    )
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield app, port
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 15)


@contextlib.asynccontextmanager
async def stack(tmp_path, stream, snapshot_plan, ws_plan, **kw):
    http, ws_server, hport, wport, srv = await start_fake_binance(stream, snapshot_plan, ws_plan)
    settings = make_settings(tmp_path, hport, wport, **kw)
    try:
        async with running_api(settings) as (app, port):
            yield app, port, srv
    finally:
        ws_server.close()
        http.close()


async def recv_until(ws, pred, timeout=5.0):
    end = time.monotonic() + timeout
    seen = []
    while time.monotonic() < end:
        raw = await asyncio.wait_for(ws.recv(), max(0.01, end - time.monotonic()))
        msg = json.loads(raw)
        seen.append(msg)
        if pred(msg):
            return msg, seen
    raise AssertionError(f"condition not met; saw {[m['type'] for m in seen]}")


async def assert_silent(ws, forbidden: tuple[str, ...], window: float = 0.6) -> int:
    """No frame of a forbidden type may arrive within the window; returns frames seen."""
    end = time.monotonic() + window
    n = 0
    while time.monotonic() < end:
        try:
            raw = await asyncio.wait_for(ws.recv(), max(0.01, end - time.monotonic()))
        except TimeoutError:
            break
        n += 1
        assert json.loads(raw)["type"] not in forbidden, f"forbidden frame: {raw[:80]}"
    return n


async def wait_ready(client, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        r = await client.get("/api/v1/health/ready")
        if r.status_code == 200:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("service never became ready")


async def test_full_stack_synced_rest_and_websocket(tmp_path):
    stream = make_stream(220, seed=11)
    async with stack(tmp_path, stream, [40], [(0, 220)]) as (app, port, srv):
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            await wait_ready(c)
            pipe = app.state.runtime.symbols["BTCUSDT"].collector.pipeline
            await wait_for(lambda: pipe.depth_events >= 220, 10)

            # --- health / symbols
            h = (await c.get("/api/v1/health")).json()
            assert h["status"] == "ok" and h["issues"] == []
            sym = h["symbols"]["BTCUSDT"]
            assert sym["sync_state"] == "synced" and sym["ws_connected"] and sym["book_valid"]
            assert sym["last_update_id"] == stream.final_ids[219]
            assert h["process"]["rss_mb"] >= 0 and "storage" in h and "clients" in h
            s = (await c.get("/api/v1/market/symbols")).json()
            assert s["symbols"][0]["symbol"] == "BTCUSDT" and s["symbols"][0]["book_valid"]

            # --- order book matches the exchange truth exactly
            ob = (await c.get("/api/v1/orderbook/BTCUSDT", params={"depth": 10})).json()
            truth_b, truth_a = stream.truth.top_bids(10), stream.truth.top_asks(10)
            assert [(r[0], r[1]) for r in ob["bids"]] == truth_b
            assert [(r[0], r[1]) for r in ob["asks"]] == truth_a
            cums = [r[2] for r in ob["bids"]]
            assert cums == sorted(cums) and cums[-1] == pytest.approx(sum(q for _, q in truth_b))
            assert ob["best_bid"] == truth_b[0][0] and ob["spread"] > 0
            assert ob["last_update_id"] == stream.final_ids[219]

            # --- analytics
            a = (await c.get("/api/v1/analytics/BTCUSDT")).json()
            assert a["pressure"]["direction"] in ("bullish", "bearish", "neutral")
            assert -1 <= a["features"]["obi_5"] <= 1 and a["age_ms"] is not None
            assert "Uncalibrated" in a["pressure"]["note"]

            # --- input validation
            assert (
                await c.get("/api/v1/orderbook/BTCUSDT", params={"depth": 0})
            ).status_code == 422
            assert (
                await c.get("/api/v1/orderbook/BTCUSDT", params={"depth": 501})
            ).status_code == 422
            assert (await c.get("/api/v1/orderbook/ETHUSDT")).status_code == 404
            assert (await c.get("/api/v1/orderbook/BTC-USDT")).status_code == 422
            assert (await c.get("/api/v1/orderbook/..%2F..%2Fetc")).status_code in (404, 422)

            # --- websocket
            async with websockets.connect(f"ws://127.0.0.1:{port}/ws/v1/market/BTCUSDT") as ws:
                hello = json.loads(await ws.recv())
                assert hello["type"] == "hello" and hello["limits"]["max_depth"] == 25
                await ws.send(
                    json.dumps(
                        {
                            "op": "subscribe",
                            "channels": ["book", "analytics", "status", "trades"],
                            "depth": 5,
                            "interval_ms": 50,
                        }
                    )  # fmt: skip
                )
                # a new subscriber may first receive the last published frame (at most one publish
                # interval old); wait for the frame that reflects the final exchange update
                final_uid = stream.final_ids[219]
                bookf, seen = await recv_until(
                    ws, lambda m: m["type"] == "book" and m["last_update_id"] == final_uid
                )
                assert [(r[0], r[1]) for r in bookf["bids"]] == stream.truth.top_bids(5)
                assert len(bookf["asks"]) == 5 and bookf["seq"] >= 1
                an, _ = await recv_until(ws, lambda m: m["type"] == "analytics")
                assert "pressure" in an and "features" in an and an["symbol"] == "BTCUSDT"
                _, _ = await recv_until(ws, lambda m: m["type"] == "status")

                # a live trade arriving through the real ingestion path reaches the client
                pipe.on_message(
                    trade_frame(9001, 100.0, 0.5, False, T0_MS + 99_000), time.time_ns()
                )
                tf, _ = await recv_until(ws, lambda m: m["type"] == "trades")
                assert tf["trades"][-1]["id"] == 9001 and tf["trades"][-1]["side"] == "buy"

                # malformed input -> error frame, connection survives
                await ws.send("not json")
                err, _ = await recv_until(ws, lambda m: m["type"] == "error")
                assert err["code"] == "invalid_message"
                await ws.send(json.dumps({"op": "ping"}))
                await recv_until(ws, lambda m: m["type"] == "pong")
                await ws.send(json.dumps({"op": "subscribe", "channels": ["book"], "depth": 99}))
                err, _ = await recv_until(ws, lambda m: m["type"] == "error")
                assert err["code"] == "invalid_depth"

                # --- an order book gap invalidates the book everywhere, immediately
                bad = depth_frame(
                    10**9, 10**9 + 1, 10**9 - 1, [(100.0, 1.0)], [(101.0, 1.0)], T0_MS
                )
                pipe.on_message(bad, time.time_ns())
                st, _ = await recv_until(
                    ws, lambda m: m["type"] == "status" and not m["book_valid"]
                )
                assert st["sync_state"] in ("invalid", "buffering", "syncing")
                r = await c.get("/api/v1/orderbook/BTCUSDT")
                assert (
                    r.status_code == 503
                    and r.json()["detail"]["error"] == "order_book_not_synchronized"
                )
                assert (await c.get("/api/v1/health/ready")).status_code == 503
                assert (await c.get("/api/v1/health")).json()["status"] == "degraded"
                # after the invalidation notice, no book/analytics frame may ever arrive
                await assert_silent(ws, ("book", "analytics"), 0.8)

            # --- clients are cleaned up
            await wait_for(lambda: app.state.hub.client_count == 0)


async def test_history_endpoints_read_back_stored_data(tmp_path):
    stream = make_stream(220, seed=11)
    async with stack(tmp_path, stream, [40], [(0, 220)]) as (app, port, srv):
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            await wait_ready(c)
            q = {"start_ms": T0_MS - 1000, "end_ms": T0_MS + 60_000}

            async def candles():
                r = await c.get("/api/v1/market/history/BTCUSDT", params={**q, "interval_s": 10})
                assert r.status_code == 200
                return r.json()

            # the fake server sent 11 trades of 0.1; wait for the Parquet flush
            end = time.monotonic() + 10
            while time.monotonic() < end:
                body = await candles()
                if sum(b["trades"] for b in body["data"]) == 11:
                    break
                await asyncio.sleep(0.2)
            body = await candles()
            data = body["data"]
            assert sum(b["trades"] for b in data) == 11
            assert sum(b["volume"] for b in data) == pytest.approx(1.1)
            assert sum(b["sell_volume"] for b in data) == pytest.approx(0.6)  # maker=true -> sell
            assert sum(b["buy_volume"] for b in data) == pytest.approx(0.5)
            assert [b["t"] for b in data] == sorted(b["t"] for b in data)
            assert all(b["low"] <= b["open"] <= b["high"] and b["low"] <= b["close"] <= b["high"]
                       for b in data)  # fmt: skip

            r = await c.get(
                "/api/v1/market/history/BTCUSDT", params={**q, "kind": "trades", "limit": 5}
            )
            t = r.json()
            assert t["count"] == 5 and t["truncated"] is True
            assert [x["id"] for x in t["data"]] == sorted(x["id"] for x in t["data"])
            assert {x["side"] for x in t["data"]} <= {"buy", "sell"}

            now = int(time.time() * 1000)
            r = await c.get("/api/v1/market/history/BTCUSDT",
                            params={"kind": "mid", "start_ms": now - 120_000, "end_ms": now + 5_000,
                                    "interval_s": 5})  # fmt: skip
            mid = r.json()
            assert mid["count"] >= 1
            truth_mid = (stream.truth.best_bid[0] + stream.truth.best_ask[0]) / 2
            assert mid["data"][-1]["mid"] == pytest.approx(truth_mid)

            # --- guards on resource usage
            def get(**p):
                return c.get("/api/v1/market/history/BTCUSDT", params=p)

            assert (await get(start_ms=10, end_ms=5)).status_code == 422
            assert (await get(start_ms=0, end_ms=10**12)).status_code == 422  # range too large
            assert (await get(start_ms=0, end_ms=80_000_000, interval_s=1)).status_code == 422
            assert (await get(kind="bogus")).status_code == 422
            assert (await get(limit=10**7, kind="trades")).status_code == 422
            empty = (await get(start_ms=1_000, end_ms=2_000_000)).json()
            assert empty["count"] == 0 and empty["data"] == []


async def test_unsynchronized_service_serves_no_book(tmp_path):
    stream = make_stream(50, seed=2)
    # snapshot arrives but the WebSocket never delivers an event: the bridge cannot complete
    async with stack(tmp_path, stream, [10], [(0, 0)]) as (app, port, srv):
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            sr = app.state.runtime.symbols["BTCUSDT"]
            await wait_for(lambda: srv["rest_calls"] >= 1 and sr.sync_state == "syncing", 10)
            for path in ("/api/v1/orderbook/BTCUSDT", "/api/v1/analytics/BTCUSDT"):
                r = await c.get(path)
                assert r.status_code == 503 and r.json()["detail"]["state"] == "syncing"
            ready = await c.get("/api/v1/health/ready")
            assert ready.status_code == 503 and ready.json()["ready"] is False
            h = (await c.get("/api/v1/health")).json()
            assert h["status"] == "degraded" and any("syncing" in i for i in h["issues"])
            async with websockets.connect(f"ws://127.0.0.1:{port}/ws/v1/market/BTCUSDT") as ws:
                await ws.recv()  # hello
                await ws.send(json.dumps({"op": "subscribe", "channels": ["book", "analytics",
                              "status"], "interval_ms": 50}))  # fmt: skip
                st, seen = await recv_until(ws, lambda m: m["type"] == "status")
                assert st["book_valid"] is False and st["sync_state"] == "syncing"
                seen_n = await assert_silent(ws, ("book", "analytics"), 1.0)  # never a book
                assert seen_n >= 0


async def test_websocket_rejects_unknown_symbol_and_binary(tmp_path):
    stream = make_stream(10)
    async with stack(tmp_path, stream, [1], [(0, 0)]) as (app, port, srv):
        async with websockets.connect(f"ws://127.0.0.1:{port}/ws/v1/market/DOGEUSDT") as ws:
            with pytest.raises(websockets.ConnectionClosed) as e:
                await asyncio.wait_for(ws.recv(), 3)
            assert e.value.rcvd.code == 1008
        async with websockets.connect(f"ws://127.0.0.1:{port}/ws/v1/market/BTCUSDT") as ws:
            await ws.recv()
            await ws.send(b"\x00\x01")
            with pytest.raises(websockets.ConnectionClosed) as e:
                await asyncio.wait_for(ws.recv(), 3)
            assert e.value.rcvd.code == 1008
        async with websockets.connect(f"ws://127.0.0.1:{port}/ws/v1/market/BTCUSDT") as ws:
            await ws.recv()
            await ws.send("x" * 5000)  # over the 4 KB inbound limit
            with pytest.raises(websockets.ConnectionClosed) as e:
                await asyncio.wait_for(ws.recv(), 3)
            assert e.value.rcvd.code == 1008


async def test_cors_is_explicit_and_models_registry_is_honest(tmp_path):
    stream = make_stream(10)
    async with stack(tmp_path, stream, [1], [(0, 0)]) as (app, port, srv):
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            ok = await c.get("/api/v1/health", headers={"Origin": "http://localhost:5173"})
            assert ok.headers["access-control-allow-origin"] == "http://localhost:5173"
            bad = await c.get("/api/v1/health", headers={"Origin": "http://evil.example"})
            assert "access-control-allow-origin" not in bad.headers
            pre = await c.options(
                "/api/v1/health",
                headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"},
            )
            assert pre.status_code == 200

            m = (await c.get("/api/v1/models")).json()
            assert m["models"] == [] and m["status"] == "no_models_registered"
            assert (await c.get("/api/v1/models/performance")).json()["performance"] == []
            d = tmp_path / "models" / "v1"
            d.mkdir(parents=True)
            (d / "metadata.json").write_bytes(
                orjson.dumps({"architecture": "tcn", "metrics": {"f1": 0.4}})
            )
            (tmp_path / "models" / "v0").mkdir()
            (tmp_path / "models" / "v0" / "metadata.json").write_text("{corrupt")
            m = (await c.get("/api/v1/models")).json()
            assert [x["version"] for x in m["models"]] == ["v1"]  # corrupt metadata skipped
            p = (await c.get("/api/v1/models/performance")).json()["performance"]
            assert p == [{"version": "v1", "metrics": {"f1": 0.4}, "evaluation": None}]


async def test_graceful_shutdown_flushes_data_and_closes_clients(tmp_path):
    stream = make_stream(60, seed=4)
    ws_closed = None
    async with stack(tmp_path, stream, [10], [(0, 60)]) as (app, port, srv):
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            await wait_ready(c)
        client = await websockets.connect(f"ws://127.0.0.1:{port}/ws/v1/market/BTCUSDT")
        await client.recv()
    # the server (and its lifespan shutdown) is gone: the client must have been told
    with pytest.raises(websockets.ConnectionClosed) as e:
        await asyncio.wait_for(client.recv(), 5)
    ws_closed = e.value.rcvd.code if e.value.rcvd else None
    assert ws_closed in (1001, 1012, 1000)
    from app.storage.reader import read_stream

    depth = read_stream(tmp_path / "raw", "depth", "BTCUSDT")
    assert depth["final_update_id"].to_list() == stream.final_ids  # nothing lost on shutdown

"""Gap monitoring in the live components (no PyArrow reading needed)."""

import asyncio
import contextlib
import json
import time

from app.analytics.extended import ExtendedConfig
from app.analytics.features import FeatureConfig
from app.exchanges.binance.models import AggTrade
from app.services.analytics_service import AnalyticsService
from app.storage.manager import StorageManager
from app.storage.schemas import trade_row
from tests.helpers import wait_for


def records(root):
    return [json.loads(x) for x in (root / "_meta" / "gaps.jsonl").read_text().splitlines()]


async def test_failed_flush_keeps_drop_counts_and_analytics_gaps(tmp_path):
    """Regression: a failed flush used to discard the pending queue-drop counts."""
    m = StorageManager(tmp_path, queue_max=1, flush_interval_s=60)
    m.submit("depth", {})
    assert not m.submit("depth", {})
    m._queue.get_nowait()
    real = m._flush_sync

    def boom(*a):
        raise OSError("boom")

    m._flush_sync = boom
    m.record_analytics_gap("BTCUSDT", 4)
    await m._flush()
    assert m.flush_failures == 1
    m._flush_sync = real
    await m._flush()
    first, second = records(tmp_path)
    assert first["lost_rows"] == {"depth": 1}
    assert second["source"] == "analytics" and second["symbol"] == "BTCUSDT"


async def test_disk_guard_gap_starts_when_the_discarded_rows_were_submitted(tmp_path):
    """Regression: the window used to start at flush time, after the lost rows."""
    m = StorageManager(tmp_path, flush_interval_s=60, max_bytes=0)
    before = time.time_ns()
    m.submit("trades", trade_row(AggTrade("BTCUSDT", 1, 1.0, 1.0, 1, 1, True), "x"))
    after = time.time_ns()
    m._ingest([m._queue.get_nowait()])
    await asyncio.sleep(0.05)
    await m._flush()
    assert m.discarded_disk["trades"] == 1
    assert before <= records(tmp_path)[0]["window_start_ns"] <= after


async def test_analytics_overflow_is_reported_and_deep_levels_are_requested():
    seen = []
    svc = AnalyticsService(
        "BTCUSDT", lambda: None, queue_max=1, publish_interval_ms=10,
        on_gap=lambda s, n: seen.append((s, n)),
        feature_cfg=FeatureConfig(extended=ExtendedConfig(levels=500)),
    )
    assert svc._n == 500
    for _ in range(4):
        svc._put(("reset",))
    task = asyncio.create_task(svc.run())
    await wait_for(lambda: seen)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert seen == [("BTCUSDT", 3)]

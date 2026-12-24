import pyarrow as pa
import pyarrow.parquet as pq
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import strategy_lab
from app.config.settings import Settings
from app.storage.schemas import STREAMS


def test_catalog_history_and_bad_requests(tmp_path):
    app = FastAPI()
    app.state.settings = Settings(data_dir=tmp_path)
    app.include_router(strategy_lab.router)
    client = TestClient(app)
    assert "E009" in client.get("/strategy-lab/catalog").json()["strategies"]
    assert client.get("/strategy-lab/runs").json() == []
    assert client.get("/strategy-lab/runs/nope").status_code == 404
    assert client.post("/strategy-lab/runs", json={"qty": -1}).status_code == 422
    assert client.post("/strategy-lab/runs", json={}).status_code == 422  # no data


def test_successful_run_history_and_inspection(tmp_path):
    base = {"exchange": "binance", "symbol": "BTCUSDT"}

    def write(stream, rows):
        d = tmp_path / "raw" / stream / "symbol=BTCUSDT" / "date=1970-01-01" / "hour=00"
        d.mkdir(parents=True)
        pq.write_table(pa.Table.from_pylist(rows, schema=STREAMS[stream].schema), d / "a.parquet")

    write("baselines", [{**base, "recv_time_ns": 1, "last_update_id": 1,
                         "bids": [{"price": 100.0, "qty": 9.0}],
                         "asks": [{"price": 101.0, "qty": 1.0}]}])
    write("depth", [{**base, "event_time_ms": t, "transaction_time_ms": t,
                     "recv_time_ns": t * 1_000_000, "first_update_id": u, "final_update_id": u,
                     "prev_final_update_id": u - 1, "bids": [], "asks": [], "raw": None}
                    for u, t in enumerate(range(100, 8000, 200), start=1)])
    app = FastAPI()
    app.state.settings = Settings(data_dir=tmp_path)
    app.include_router(strategy_lab.router)
    client = TestClient(app)
    body = {"strategies": ["E001"], "horizons_s": [1], "params": {"persist_ms": 100}}
    run = client.post("/strategy-lab/runs", json=body)
    assert run.status_code == 201, run.text
    url = f"/strategy-lab/runs/{run.json()['run_id']}"
    trade = client.get(f"{url}/trades").json()["items"][0]
    assert trade["strategy"] == "E001"
    assert client.get(f"{url}/signals/{trade['signal_id']}").status_code == 200
    assert len(client.get("/strategy-lab/runs").json()) == 1
    bad = {"params": {"qty": 5}}
    assert client.post("/strategy-lab/runs", json=bad).status_code == 422


def test_preflight_rejects_reversed_range_and_reports_empty(tmp_path):
    app = FastAPI()
    app.state.settings = Settings(data_dir=tmp_path)
    app.include_router(strategy_lab.router)
    client = TestClient(app)
    assert client.get("/strategy-lab/preflight?start_ms=5&end_ms=1").status_code == 422
    out = client.get("/strategy-lab/preflight?start_ms=0&end_ms=1000").json()
    assert out["depth_coverage"] == 0 and out["warnings"]

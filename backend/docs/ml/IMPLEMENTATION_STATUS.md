# Implementation status and audit (offline ML pipeline)

## Audit of the Phase 1–7 code (source is the authority)
Reused unchanged: parser, models, REST/WebSocket clients, `OrderBook`, `OrderBookSynchronizer`, ingestion pipeline,
raw schemas, writer, reader file listing/validation, all existing analytics calculations.

Findings:
| Finding | Handling |
|---|---|
| `FeatureEngine.reset_book()` keeps trade windows, spread/rate windows, liquidity sums, CVD and the baseline across a resync | live behaviour left unchanged; replay creates a fresh engine per segment |
| CVD accumulates since engine start (non-stationary) | excluded from model inputs |
| Several engine outputs are absolute prices | excluded; price-relative versions added |
| Rolling window sums can leave residues like -1e-17 | zeroed in the new code; engine unchanged |
| Storage manager lost pending queue-drop counts if a flush raised | **fixed**, regression test |
| Disk-guard gap window started at flush time, after the discarded rows | **fixed**, regression test |
| Analytics queue overflow was only counted in memory | now written to `gaps.jsonl` (live API runtime) |
| Raw data does not record live vs simulated origin | documented limitation |
| `backend/data/` holds oddly named empty folders (`{raw`, ...), apparently an unexpanded shell brace; no Parquet data in the archive | left as is |
| `docs/PROGRESS.md` had stale statements (FeatureEngine "not yet wired", heatmap endpoint "not built", "four" streams) | corrected |
| `ruff` reports 5 findings in the original code | unchanged; no new ones |

## Changed existing files
`analytics/features.py` (optional extension), `analytics/liquidity.py` (read-only property),
`services/analytics_service.py` (gap callback, level count), `services/runtime.py` (wires callback),
`storage/manager.py` (two fixes, analytics gap records, `flush_failures`), `docs/PROGRESS.md`.
Synchronization logic was not changed.

## New
`app/analytics/extended.py`, `app/ml/*`, `docs/ml/*`, `tests/ml_helpers.py`, `tests/test_ml_*.py`.
No new dependencies.

## Verification performed, and its limits
The build environment had no PyArrow, Polars, sortedcontainers, orjson, structlog, FastAPI, httpx, websockets,
pytest-asyncio or pydantic-settings, and could not install them. Python 3.13 with real NumPy, pydantic, psutil and
pytest was used, with **temporary stand-ins** (not delivered) for sortedcontainers, orjson, structlog, pyarrow,
polars, pydantic-settings, websockets (import only) and an async test runner.

| Item | Result |
|---|---|
| New tests | 62 passed (with stand-ins; Parquet = an in-memory/pickle substitute) |
| Original tests that could be imported | 136 passed, 19 failed; the same counts as on the untouched original under the same stand-ins. The failures need real Polars/PyArrow |
| `test_api_e2e`, `test_async_glue`, `test_collector_e2e`, `test_fake_exchange`, `test_heatmap` | **not run** (missing packages) |
| Frontend | not changed, not run |
| Real Parquet read/write | **not verified** |
| Real market data | **none present; no training dataset has been generated** |
| Replay speed | 5 simulated minutes (3000 depth, 999 trades, ~1000-level book) in 4.4 s, about 68x real time, 1.5 ms per observation. Real BTCUSDT trades far more, and the stand-ins differ in speed: treat as a rough guide |

**First action on your machine:** `pip install -r requirements.txt` then `python -m pytest`. Treat the pipeline as
unverified against real Parquet until that passes. Python 3.12+ is required.

## Label explorer (added 2026-12-04)
A **Labels** view in the existing React app, read-only endpoints, `serve` and `demo-data` commands.
See [LABEL_EXPLORER.md](LABEL_EXPLORER.md). The frontend rows in the table above predate this.

| Item | Result |
|---|---|
| New query tests (`test_ml_label_view`) and all ML tests | 69 passed (with the same stand-ins) |
| Screen | bundled with esbuild + React 19, driven in headless Chromium at 1200 px and 390 px against synthetic demo labels, no page errors |
| Front-end unit tests (`labelModel.test.ts`) | 5 passed under a minimal substitute runner, not Vitest |
| Type check | only `labelModel.ts` and `types/labels.ts` (React type packages absent) |
| **Not run** | FastAPI routes and `serve` (a temporary stand-in server called the same query functions), Vite build, Tailwind styling of the view switch, ESLint, Vitest including `App.test.tsx`, real Parquet |
| Large label sets | the explorer indexes one horizon of a whole label set in memory; speed on weeks of data is unmeasured |

## Known limitations
* No latency model; exchange-time causality only.
* Labelling and building hold each open segment in memory, and the builder holds per-row indices; memory at
  multi-month scale has not been measured.
* Resume granularity is one hour of replay. Labelling and building restart if interrupted (they are atomic or
  rerun with `--force`; an interrupted `labels` run leaves no `summary.json` and is redone).
* One collector baseline per synchronization: replaying a date range starts at the last baseline before it, which
  can be up to a connection lifetime earlier.
* Extended features need enabling live before a model trained on them can be served.
* All thresholds (labels, absorption, walls, pressure) are untuned.
* Feature timing of absorption duration depends on the 100 ms snapshot cadence.

## Data you need
Continuous BTCUSDT (and any other symbol) capture with the collector. A bare minimum to exercise the pipeline is a
few hours. For model research, plan on several weeks covering different volatility regimes, with the later periods
held out. Check disk usage after the first day and extrapolate.

## Recommended next phase
1. Run the tests, then capture 24 h of live data.
2. `validate-raw`, replay, build; review the quality report, especially trade-id gaps, label shares, band coverage
   flags and missing fractions.
3. Fix label settings (including the cost floor) using the training period only.
4. Collect weeks of data. Then train the PyTorch GRU against simple baselines (class prior, OBI/OFI rule),
   evaluated walk-forward and after costs.
5. Only afterwards: the execution simulator.

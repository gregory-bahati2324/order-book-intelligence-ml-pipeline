# Order Book Intelligence System — Progress

Last verified: backend 186 + frontend 84 tests passing (backend suite: 10 consecutive full runs green) in the build sandbox (Python 3.12.3), including an end-to-end run of the real
`Collector` against local fake Binance WebSocket/REST servers. **Live Binance connectivity has NOT been tested**
(the sandbox cannot reach Binance). Run the capture command below on your own machine to verify.

## Phase status
| Phase | Status | Notes |
|---|---|---|
| 1 Foundation (backend) | Done | venv, pyproject (ruff, pytest), settings, `.env.example`, folder layout. Frontend scaffold NOT started. |
| 2 Binance connectivity | Code + local-server tests done; live-untested | Parser, REST client, WS runner (backoff, idle-timeout stall detection). Needs a live run on your machine. |
| 3 Order book engine | Done (offline-verified) | Engine, sans-IO synchronizer, async manager. 43 tests pass. Needs live soak test. |
| 4 Persistence | Done (offline-verified); live capture pending | Pipeline, Parquet writer, storage manager, reader, recovery, disk guard, capture CLI. |
| 5 Analytics | Done (offline-verified, thresholds untuned) | OBI, OFI, microprice, spread, trade delta, liquidity, absorption, sweep, pressure score, FeatureEngine. See docs/ANALYTICS.md. |
| 6 FastAPI + live delivery | Done (offline-verified over real localhost sockets) | REST, WebSocket hub, analytics task, runtime/health, CORS, validation, history from Parquet. See docs/API.md. |
| 7 Frontend | Done (verified in headless Chromium against the simulator; real Binance data untested) | Dashboard, order book ladder, trades, liquidity heatmap, price chart (3 panes), analytics panels, prediction panel (honest empty state), layout presets. See docs/FRONTEND.md. |
| 8 Replay | Code done; real-Parquet and real-data verification pending | Offline replay, features, labels, GRU dataset builder: backend/docs/ml/IMPLEMENTATION_STATUS.md |
| 9 ML | Data preparation only; no model | No GRU training exists. |
| 10 Integration | Not started | |
| 11 Optimization/deploy | Not started | |

## Decisions
1. **Sans-IO synchronizer.** All sync rules live in `orderbook/synchronizer.py` with no network/disk, so every
   path (bridge, stale snapshot, gap, duplicate, overflow) is deterministic and unit-tested. `manager.py` is the
   thin async layer (single in-flight snapshot fetch, retry loop).
2. **Futures rules, not Spot.** Bridge: drop `u < L`, first event needs `U <= L <= u`, then `pu == prev u`.
3. **Stale snapshot keeps the buffer** (state BUFFERING); a gap or buffer overflow is a true invalidation
   (state INVALID, buffer cleared, `resync_count` incremented).
4. **Only `synced_book()` exposes the book**; it returns `None` unless state is SYNCED.
5. **No silent drops.** Buffer overflow forces a clean restart instead of discarding events.
6. **SortedDict per side** (bids keyed by -price): O(log n) updates, O(N) top-N, no per-event full sort.
7. **Float prices** parsed from exchange strings (equal strings -> identical floats, so deletes are exact).
   Revisit scaled integers if cross-venue arithmetic is added.
8. **Endpoints configurable** (`OBIS_WS_BASE_URL`, `OBIS_REST_BASE_URL`); confirm against current official docs.

9. **Five persisted streams** (`heatmap` added later, see 24): `depth` (raw diffs), `trades`, `baselines` (full REST snapshot at every
   (re)sync), `snapshots` (periodic top-N of the synchronized book). Baseline + raw diffs reproduce book state
   exactly (tested: rebuilt book == live book).
10. **Raw depth is stored regardless of sync state**, so the research record has no holes during resyncs.
11. **Explicit loss policy.** Queue-full or disk-guard rows are never silently dropped: they are counted and a
    gap record is appended to `<data>/raw/_meta/gaps.jsonl`. The guard never deletes data.
12. **Atomic files + recovery.** Write `*.tmp` then `os.replace`; on startup remove stray `.tmp` and quarantine
    unreadable Parquet to `_quarantine/`. Readers dedup by exchange id (`final_update_id` / `trade_id`).
13. **All disk I/O in a worker thread** (`asyncio.to_thread`); the per-message path does one `put_nowait`.

## Running a live capture (on your machine)
```
cd backend && python -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
python -m app.ingestion.collector --symbol BTCUSDT --minutes 5 --data-dir ./data
```
Data lands in `data/raw/{depth,trades,baselines,snapshots}/symbol=BTCUSDT/date=*/hour=*/part-*.parquet`.
Logs are JSON; a `metrics` line every 10 s shows msg/s, sync state, resyncs, queue size, drops, disk status.
Please send me the final `collector_stopped` log line plus any `parse_error` / `snapshot_failed` lines.

## Measured (sandbox, synthetic frames, single core)
Per-message hot path (parse + enqueue + book update): ~48k msg/s, avg ~20 us. Real Binance depth@100ms is
~10 msg/s per symbol plus trades, so headroom is large. Flushing 20k rows took ~0.4 s in the worker thread.

14. **Analytics are pure and shared.** One `FeatureEngine` serves live, replay and ML (no train/serve skew).
15. **Microprice == OBI_1 (rescaled)**, so the pressure score treats them as a single input; depth OBIs are
    averaged within one group. Verified by tests (identity + "repeating a collinear input adds nothing").
16. **"No data" is None, never 0.** E.g. scaled OFI is None until an increment is observed (a test caught a
    version that fed 0.0 into the pressure score).
17. **Liquidity diffs compare only the region both windows cover**, so price moves do not create fake additions.

18. **Analytics run in their own task** fed by a bounded queue; ingestion only does `put_nowait`. Overflow is
    counted, the engine is reset and reloaded from the live book (never bridged), queued trades are kept.
19. **Hub publish is synchronous and never awaits.** Per-client conflation (latest-wins) for state channels,
    bounded drop-oldest queue with a visible `dropped` counter for trades, send timeout disconnects stuck clients.
20. **Validity is pushed, not polled.** A state change publishes `book_valid:false` immediately and the hub purges
    cached/pending book+analytics frames; REST returns 503 instead of a stale book.
21. **History is read lazily** (Polars `scan_parquet`) in worker threads with hard limits on range, buckets and rows.
22. **`/models` is an honest registry reader**: empty until Phase 9; nothing is fabricated.
23. App factory (`create_app`) + `python -m app`; `MarketRuntime` owns storage and one collector+analytics per symbol.

24. **Heatmap data path.** New `heatmap` stream (price-bucketed, +/-25 bps), REST endpoint, and a `heatmap` WebSocket
    channel (queued, not conflated). Top-N snapshots were too shallow ($5 of BTC) to be useful for this.
25. **Simulated exchange** (`backend/tools/fake_exchange.py`) for UI development. It is validated against the real
    synchronizer, flagged `data_source: simulated`, and the UI shows a persistent banner. Never used in production.
26. **UI enforces the same validity rule as the server**, so an unsynchronized or disconnected state can never
    display numbers (tested at store, component and app level).
28. **Hub serves only fresh cached frames to new subscribers** (`max_cache_age_s`, 2 s). Found while chasing a flaky
    test: a new subscriber is first given the last *published* frame (at most one publish interval old, then the next
    frame corrects it); without an age limit a stalled publisher would leave an old frame that looks current.
    Clients that need the latest state should key on `last_update_id`/`ts_ms`, not assume the first frame is final.
29. Two intermittent backend test failures were root-caused (not retried away): the stale-cache assumption above,
    and an over-strict "not INVALID" sample during gap recovery (INVALID is a legitimate transient state).
27. Found by actually running the UI (not by unit tests): provider placement crash, collapsed chart height, stale
    "now" strip after feed loss, delta artifact across data gaps, phone-width overflow. All fixed and covered.

## Known gaps / risks
- The screenshots are of SIMULATED data; real market structure (and real message rates) may need heatmap scaling tweaks.
- Heatmap history is limited to what the collector has stored; the sub-5 s window before the Parquet flush is only
  available from the live columns.
- No Dockerfile for the frontend yet (Phase 11). Lightweight Charts shows its attribution logo by default (kept).
- Measured cost of the analytics hook on the ingestion hot path: ~41k -> ~21k msg/s (copies top 25 levels per event).
  Still ~1000x the real feed rate, but it is the first thing to optimize if many symbols share a process.
- No authentication (by design for the local research environment; see spec section 14). Do not expose publicly
  without adding it. CORS is explicit but is not authorization.
- WebSocket frames are JSON text; fine at 10 Hz x 100 clients (measured ~6 % loop overhead), revisit if needed.
- The API process runs exchange ingestion in-process. Splitting ingestion into its own service is possible later.
- Analytics thresholds/weights (pressure weights, absorption/sweep thresholds, wall ratio) are untuned priors;
  they have only been exercised on synthetic data. They need tuning/validation on real captured data.
- Pressure `quality` is a heuristic, not a calibrated confidence.
- Live Binance behavior (endpoint URLs, rate limits, 24 h connection reset, real message rates) unverified.
- Depth rows store levels as list<struct>; if file size/read speed becomes an issue, revisit in Phase 11.
- The collector CLI captures one symbol per process; the API runtime runs one collector per configured symbol in one process.
- Float prices (see decision 7).
- Binance closes WebSockets after ~24 h; the reconnect path handles it but it is untested live.
- Research of reference projects (cryptofeed, NautilusTrader, Hummingbot, Bookmap concepts) not yet done; do it
  before Phase 5 (analytics) design.

## Offline pipeline update (2026-12-03)
Verified only with stand-ins for several packages (Parquet not exercised for real); the test counts at the top
of this file are from an earlier environment and were not re-verified. See backend/docs/ml/IMPLEMENTATION_STATUS.md.

## Label explorer (2026-12-04)
Labels view in the frontend (`/#labels`) with read-only `/api/v1/labels` endpoints. FastAPI, Vite and real Parquet
not verified. See backend/docs/ml/LABEL_EXPLORER.md.

## Next
Install requirements, run `python -m pytest`, capture live data, then follow backend/docs/ml/DATA_PIPELINE.md.

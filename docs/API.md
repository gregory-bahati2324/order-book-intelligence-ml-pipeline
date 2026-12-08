# API reference (Phase 6)

Run: `cd backend && python -m app` (host/port from `OBIS_API_HOST` / `OBIS_API_PORT`), or
`uvicorn app.main:create_app --factory`. Interactive docs: `/docs`. Starting the API also starts exchange
connectivity, storage and analytics for every symbol in `OBIS_SYMBOLS`. If Binance is unreachable the API stays
up, reports `degraded`, and refuses to serve a book.

**Everything is experimental research output. Nothing here is a trading signal; the API places no orders.**

## REST (`/api/v1`)
| Endpoint | Notes |
|---|---|
| `GET /health` | Always 200 (liveness). `status` = `ok`/`degraded`, `issues[]`, per-symbol sync/ws/resync/latency/analytics stats, storage (queue, drops, disk), WebSocket client stats, process CPU/RSS. |
| `GET /health/ready` | 200 only when every tracked book is `synced`, else 503. |
| `GET /market/symbols` | Tracked symbols with `sync_state`, `book_valid`, `ws_connected`, plus `data_source` (`live` or `simulated`). |
| `GET /orderbook/{symbol}?depth=20` | `depth` 1–500. Levels are `[price, qty, cumulative_qty, is_wall]`. **503 `order_book_not_synchronized` (with `state`) whenever the book is not SYNCED** — never a stale or partial book. |
| `GET /analytics/{symbol}` | Latest features, pressure reading (direction/score/strength/quality/contributions/labels), absorption/sweep signals, liquidity detail, `age_ms`. 503 until the book is synced. |
| `GET /market/heatmap/{symbol}` | Liquidity heatmap from stored, price-bucketed book samples (`heatmap` stream: +/-25 bps around mid, `OBIS_HEATMAP_BUCKET` rows). Sparse cells `[time_idx, price_idx, mean_qty]` for `bid` and `ask`, plus `times`, `prices`, `mid`. Params: `start_ms`, `end_ms` (default last 15 min, max 6 h), `interval_s` (1-3600, <= 2000 columns), `merge` (1-200, widens price rows). 422 when over 120 000 cells (the UI retries with a larger `merge`). Displayed liquidity only. |
| `GET /market/history/{symbol}` | From the Parquet store. `kind=candles` (OHLCV + buy/sell volume), `kind=mid` (from book snapshots), `kind=trades`. Params: `start_ms`, `end_ms` (default: last hour), `interval_s` (1–86400), `limit` (≤10 000, trades). Guards: range ≤ `OBIS_HISTORY_MAX_RANGE_MS` (24 h), ≤ 5000 buckets, 422 on violations. Reads run in a worker thread. |
| `GET /models`, `GET /models/performance` | Read `<data>/models/*/metadata.json`. Empty (`no_models_registered`) until Phase 9 trains something; corrupt metadata is skipped, nothing is invented. |

Errors: 404 unknown symbol, 422 invalid symbol format / parameters, 503 not synchronized. CORS allows only the
origins in `OBIS_CORS_ORIGINS` (GET, `Content-Type`); there is no wildcard.

## WebSocket `/ws/v1/market/{symbol}`
Server sends `hello` (limits, channels, notice). Client messages (JSON, ≤ 4 KB, ≤ `OBIS_WS_MAX_INBOUND_PER_S`/s):

```json
{"op":"subscribe","channels":["book","analytics","trades","status","heatmap"],"depth":20,"interval_ms":100}
{"op":"unsubscribe","channels":["trades"]}
{"op":"ping"}
```
`depth` ≤ `OBIS_WS_MAX_DEPTH` (else an `invalid_depth` error frame); `interval_ms` is clamped up to
`OBIS_WS_MIN_INTERVAL_MS`. Validation errors produce `{"type":"error","code","message"}` and keep the connection.
Protocol violations (oversized, binary, rate limit, unknown symbol) close with **1008**; capacity with **1013**;
server shutdown with **1001**.

| Frame | Content |
|---|---|
| `status` | `sync_state`, **`book_valid`**, `seq`. Sent ~1 Hz and **immediately** on any state change. |
| `book` | `bids`/`asks` as `[price, qty, cum_qty, is_wall]`, best bid/ask, mid, spread, `max_qty`/`max_cum` (bar scales), `last_update_id`, `seq`. |
| `analytics` | `features`, `pressure`, `signals`, `liquidity`. |
| `trades` | `[{id, price, qty, side, ts_ms}]` plus `dropped` (loss since the last frame). |
| `heatmap` | One column per second: `mid`, `bucket`, `bids`/`asks` as `[bucket_lower_price, qty]` (+/-25 bps). Queued per client (120 columns), not conflated; `dropped` reports loss. Only sent while the book is valid. |

Guarantees: no `book`/`analytics` frame is delivered while `book_valid` is false (a `book_valid:false` status
purges cached and pending frames). Delivery is conflated per client: a slow client receives the latest state,
not a backlog; trades use a bounded drop-oldest queue and report `dropped`; a client that cannot accept a frame
within `OBIS_WS_SEND_TIMEOUT_S` is disconnected. None of this can slow ingestion or other clients.

## Architecture of the live path
`WebSocket frame → IngestionPipeline (parse, enqueue raw to storage, apply to book)` → hooks `put_nowait` to a
bounded queue → `AnalyticsService` task (FeatureEngine, 10 Hz publish) → `ConnectionHub.publish` (sync, never
awaits) → per-client sender tasks. REST reads the live book / latest analytics directly.
Overflow of the analytics queue is counted, then the engine is reset and reloaded from the live book; queued
trades are kept.

## Label explorer (offline research data, `python -m app.ml serve`)

Read-only; served by the viewer process, not the live collector. Ids are 16 hex characters.

| Endpoint | Returns |
|---|---|
| `GET /labels/sets` | `{sets, impulse_sets, simulated}`: first-passage (legacy) and impulse-onset label sets of every run |
| `GET /labels/{run}/{label}/timeline\|detail\|find` | legacy first-passage views (unchanged) |
| `GET /labels/impulse/{run}/{label}/timeline?start_ms&window_ms&buckets` | price path, candidate movements (`origin_ts`, `onset_ts`, `sharp_ts`, `confirmation_ts`, `peak_ts`, `end_ts`, `outcome`, `strength`, thresholds) and stored decisions per bucket |
| `GET /labels/impulse/{run}/{label}/event?ts_ms&context_ms` | the candidate starting nearest `ts_ms`: path around it, levels, its decisions, inputs known before it |
| `GET /labels/impulse/{run}/{label}/find?kind&ts_ms&direction` | next/previous `UP`, `DOWN`, `STRONG`, `SMALL`, `FALSE_BREAKOUT`, `OVERLAP` or `NEUTRAL` (anything else is 422) |
| `GET /labels/impulse/{run}/preview?start_ms&window_ms&overrides` | detects movements on the stored price path with the JSON-object `overrides` of impulse parameters (window ≤ 30 min); stores nothing. Invalid parameters are 422 |

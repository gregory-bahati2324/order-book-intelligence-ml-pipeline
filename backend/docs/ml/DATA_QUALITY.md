# Data quality and leakage protection

| Check | Where | Effect |
|---|---|---|
| Depth sequence break | replay (synchronizer) | segment ends at last good update; resync from next baseline |
| No usable later baseline | replay | stays invalid; counted `ended_without_usable_baseline` |
| Duplicate depth / trade ids | replay | ignored, counted |
| Missing aggregate-trade ids | replay | segment ends at the previous trade; fresh engine |
| Crossed / empty book, invalid price or size | replay | segment ends, book discarded until next baseline |
| Invalid trade | replay | segment ends |
| Non-monotonic event time | replay | counted; processing clock never goes backwards, stored values untouched |
| Stale book (> `max_book_age_ms`) | replay | no observation emitted; windows cannot span the hole |
| Storage queue-full / disk-guard loss (`raw/_meta/gaps.jsonl`) | replay | window ± `gap_pad_ms` excluded (all symbols: records carry none) |
| Live analytics queue overflow | gaps.jsonl, `source: analytics` | reported only: replay recomputes from raw data |
| Replay failure | `ml/_meta/replay_failures.jsonl` | listed in the report; run marked `failed` and refused by later stages |
| No aggregate trades in the capture | `validate-raw` (`ok: false`), replay | replay refuses it (`PipelineError`); trade-dependent features cannot exist |
| Trades never reached a segment's engine | run manifest `warnings`, build | build raises `InsufficientDataError` naming the cause |
| Warm-up (configured warm-up elapsed **and** this segment's trade baseline ready) | build | rejected `decision_in_warmup`; the six absorption/sweep features are NaN (unavailable, never 0) before it |
| Shutdown flush that still fails after retries | `gaps.jsonl` (`<stream>:shutdown`), `lost_on_shutdown` | replay excludes the window |
| Missing required feature | build | rejected; never filled |
| Time hole / invalid row inside window | build | rejected |
| Incomplete horizon / no volatility history / ambiguous | build | rejected with that reason |
| Frozen window (all rows identical) | build | rejected (configurable) |
| Same segment twice / overlapping runs | build | error |
| Label imbalance (< 5 %), empty val/test split | manifest `warnings` | warning only |
| No training samples at all | build / `prepare` | error with the diagnosis; CLI exit code 1 |

`python -m app.ml report --dataset <id>` returns raw event totals, valid book seconds and segment count, observations,
valid and rejected sequences with reasons, class counts per split/symbol/horizon, missing-feature fractions,
gap statistics, replay failures and label settings. `missing_feature_fraction` is the share of **warm** rows missing a
feature. `python -m app.ml validate-features --runs <run_id>` audits the stored feature partitions: required features must
have no nulls in warm rows.

## Binance USD-M stream routing
`@depth@100ms` is served on `/public` and `@aggTrade` on `/market`. An unrouted `/stream` URL delivers depth only and
never reports an error for the missing trades, so the collector opens one connection per route
(`OBIS_WS_PUBLIC_PATH`, `OBIS_WS_MARKET_PATH`). Health reports `depth is flowing but no aggTrade has arrived` after
`OBIS_TRADE_STALL_S` seconds. Trades lost while only the trade connection is down appear as a trade-id gap, which
replay turns into a segment boundary.

## Leakage controls
* Features come from a causal engine; a test checks that deleting all later data leaves earlier observations
  bit-identical, and that a late-published trade is invisible before publication.
* Splits use global time boundaries `b1`, `b2` for all symbols. Train/validation samples need
  `T + longest horizon < next boundary` (purge). Validation/test windows must START at least `embargo_ms`
  (default 300 s, the longest feature lookback) after the boundary.
* Normalization is fitted only on rows inside training windows. A symbol with no training data is excluded in
  `per_symbol` mode.
* `validate-dataset` rechecks checksums, window contiguity, symbol/segment separation, endpoints and the embargo.

## What these checks cannot detect
* Depth events never received show up as sequence breaks, but lost data at the very end of a capture just
  shortens it. A silent trade feed with no later trade cannot be recognised as loss.
* The trade-gap rule assumes Binance aggregate-trade ids are consecutive. **Verify on your first real capture**
  with `validate-raw`; if it reports many tiny gaps on a healthy connection, investigate before disabling it.
* Rows held in the writer's buffer when the process is killed are lost without a gap record (visible as breaks).
* Raw data does not record whether it came from `tools/fake_exchange.py`. Keep simulator captures in a separate
  data directory and never train on them.
* The gap padding assumes the collector's clock is within `gap_pad_ms` of exchange time.

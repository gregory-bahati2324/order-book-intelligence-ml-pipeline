# Execution research (dataset B): prepared, not built

Dataset A (movement) and dataset B (limit-order placement) are separate problems. In this phase B consists only of
record types (`app/ml/execution.py`) and Parquet schemas (`CANDIDATE_SCHEMA`, `OUTCOME_SCHEMA` in `app/ml/store.py`,
writer `write_execution_records`). **There is no fill simulator and no execution outcome exists.**

* Join keys: `replay_run_id`, `symbol`, `segment_id`, `decision_ts_ms` to features and movement labels.
* Candidate: side, limit price, tick offset, tick size, quantity, lifetime, displayed size ahead.
* Outcome: fill status (`unknown` is allowed), estimated fill time and partial quantity, queue-ahead range, markouts,
  adverse selection, fees, funding, net result, cancel reason, reprice count.

## Rules for the future simulator
1. A touch of the limit price is not a fill. Require traded volume at or through the price beyond the queue estimate.
2. Queue position is unobservable in Level-2. Report an optimistic and a conservative bound: initially all displayed
   size is ahead; whether later cancellations were ahead of us is unknown (conservative: they were behind).
3. aggTrade merges fills; depth and trades are separate streams: model timing uncertainty and order latency.
4. Evaluate on executable bid/ask, with fees and (across funding times) funding. Funding rates and tick sizes are
   **not captured today**; collection must be added.
5. Own orders would have changed the market; simulated outcomes are never guaranteed real fills.
6. Candidates never span a segment boundary (`cancel_reason = data_gap`).

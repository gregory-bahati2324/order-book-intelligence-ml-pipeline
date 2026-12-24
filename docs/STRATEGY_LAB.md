# Strategy Lab (v0.1, backend core)

Run from `backend/`: `python -m app.strategy_lab.core --data ./data --fee-rate 0.0005`
(use your real fee). Results: `<data>/research/strategy_lab/<run_id>.json`, never overwritten.

Implemented: E001 OBI, E002 scaled OFI, E005 delta ratio; persistence, hysteresis,
cooldown; 1/3/5/10 s holds; taker VWAP fills; fees, slippage (quote units), net PnL,
win rate, expectancy, profit factor, realised drawdown.

Semantics: visibility by `recv_time_ns`; depth sequence or trade ID gaps reset windows
and drop open positions (counted). Partial entries keep the filled size; exits wait
for full displayed depth. No funding or market impact. Events are loaded per hour.

Not implemented: E003, E004, E006-E009, signal-quality study, MAE/MFE, baselines,
train/validation/test split, coverage report, API, UI.

## v0.2
Adds E003 (ranked-level MLOFI), E004 (depth-weighted microprice proxy), MAE/MFE
(top-of-book liquidation value in quote units, before fees) and a coverage report:
`python -m app.strategy_lab.coverage --data ./data`.
E001 and E004 are related measures of displayed size; compare them before treating
them as independent. Thresholds are untuned.
Still missing: E006-E009, signal-quality study, baselines, splits, equity series,
API and UI.

## v0.3
Adds E006 absorption, E007 sweep continuation, E008 sweep reversal and E009 wall
reaction (`app/strategy_lab/events.py`), reusing the existing absorption, sweep and
wall detectors. Candidates never enter immediately; confirmation uses later events.
Parameters are in `EventConfig` and are untuned. Wall execution/refill figures are
estimates from trades at the wall price. A wall that loses wall status is dropped.
Still missing: signal-quality study, baselines, splits, equity series, API and UI.

## v0.4
Adds MOM and RAND baselines, 60/20/20 chronological splits (boundary-crossing trades
purged), per-strategy equity series and mean forward mid return / direction hit rate
per signal. Choose parameters on development and validation only; view test once.
RAND uses a fixed seed and its own entry rate, so compare expectancy, not totals.
Still missing: API and UI.

## v0.5: API and data path
CLI `--data ./data` now reads `./data/raw` (where the collector writes).
`/api/v1/strategy-lab`: GET `catalog`, `coverage`, `runs`, `runs/{id}`,
`runs/{id}/trades`, `runs/{id}/signals/{signal_id}`; POST `runs`. One run at a time,
synchronous. No authentication: keep the backend on localhost. UI not built yet.

## v1.0-rc: UI
Start: `cd backend && uvicorn app.main:create_app --factory --port 8000`, then `cd frontend && npm ci && npm run dev`;
open the printed URL and choose "Strategy lab" (`#lab`). Set the vite backend target
if the API is not on its default port.
Limits: thresholds are edited only in code (`Config`, `EventConfig`); trade inspection
shows raw signal features; price line is sampled once per second or less; the signal
study is mean forward return and hit rate only.

## Strategy Explorer (`#explorer`)
Historical: pick a recorded block (depth times only, unvalidated), Load and replay.
Live: taps the existing collector and its synchronized book (no second connection),
signals only, one shared session, polled every second, not persisted. Evaluation runs
inline in ingestion; watch `max_eval_ms`. Changing strategies needs Start again.

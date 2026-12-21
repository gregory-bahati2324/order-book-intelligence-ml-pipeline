# Offline data pipeline

> Growing a dataset from data downloaded on different days, with Parquet export for the GRU/LSTM notebooks: see [INCREMENTAL_DATASETS.md](INCREMENTAL_DATASETS.md) (`python -m app.ml prepare`).

```
data/raw  (collector, read-only here)
  depth + trades + baselines
        │ replay      OrderBookSynchronizer + FeatureEngine (the live classes)
        ▼
data/ml/features, mid_path, segments         one run id per (symbol, range, config, code, source files)
        │ labels      volatility-scaled first-passage on the mid path
        ▼
data/ml/movement_labels
        │ build       windows, chronological purged split, train-only normalization
        ▼
data/ml/sequences/<dataset_id>/              GRU input [batch, sequence_length, input_size]
```

## Windows PowerShell

```powershell
cd C:\order-book-intelligence\backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m pytest                                  # run this first

# 1. capture (leave running; separate window). Hours to days.
python -m app.ingestion.collector --symbol BTCUSDT --minutes 1440 --data-dir .\data

# 2. look at and check what was captured
python -m app.ml inspect --data-dir .\data
python -m app.ml validate-raw --symbols BTCUSDT --data-dir .\data

# 3. replay -> features (use a range that is already closed)
python -m app.ml replay --symbols BTCUSDT --start 2026-12-04T00:00 --end 2026-12-05T00:00 --data-dir .\data
python -m app.ml runs --data-dir .\data           # note the run_id

# 4. labels, 5. dataset (build also generates missing labels)
python -m app.ml labels --runs <run_id> --data-dir .\data
python -m app.ml build  --runs <run_id> --data-dir .\data      # prints dataset_id

# 6. check
python -m app.ml validate-dataset  --dataset <dataset_id> --data-dir .\data
python -m app.ml label-distribution --dataset <dataset_id> --data-dir .\data
python -m app.ml report --dataset <dataset_id> --out quality.json --data-dir .\data
```

Several symbols: `replay --symbols BTCUSDT ETHUSDT --workers 2`, then pass all run ids to `build`
for a shared dataset, or one symbol's run id for a symbol-specific one. The collector CLI captures
one symbol per process; the API runtime captures all of `OBIS_SYMBOLS`.

New configuration: `--config my.json` on `replay`, `labels` and `build`. Different settings give new ids;
nothing is overwritten. `--force` recomputes the same id.

```json
{
  "replay":   {"cadence_ms": 100, "warmup_ms": 60000, "max_book_age_ms": 1000, "check_trade_gaps": true},
  "features": {"baseline_min_span_ms": 60000},
  "extended": {"levels": 1000, "bands_bps": [1, 5, 10]},
  "labels":   {"horizons_ms": [1000, 3000, 5000, 10000], "primary_horizon_ms": 5000,
               "up_multiplier": 1.5, "down_multiplier": 1.5, "min_move_bps": 1.0,
               "round_trip_fee_bps": 10.0, "cost_multiple": 0.0},
  "dataset":  {"sequence_length": 100, "stride": 1, "embargo_ms": 300000, "normalization": "per_symbol"}
}
```

## Replay rules
* **Book:** the live synchronizer applies the Futures rules (`u < L` dropped, bridge `U <= L <= u`, then
  `pu == previous u`). Baselines are consumed in receive order; an unusable (too old) one is skipped.
* **Order:** depth by update id, trades by trade id, merged by non-decreasing event time `E`; trades first on ties.
  Stored timestamps are never modified.
* **Causality:** observation `t` contains only events with availability `<= t`. Observations are not usable (`warm=false`)
  before the baseline's local receive time, since a live system did not hold the book yet.
* **Clock:** features and labels use exchange time. Network and processing latency are NOT modelled; a live system
  sees each event somewhat later than `E`. `book_recv_ns` is stored so this can be studied.
* **Segments:** a depth gap, crossed/empty/invalid book, missing trade ids, or recorded storage loss ends the
  segment at `valid_end_ms`; the next one has a fresh FeatureEngine and a new warm-up.

## Resume, interrupt, speed
The unit of work is one source hour. After each hour its files and an engine checkpoint are written atomically.
Ctrl+C once stops at the next hour boundary (twice aborts); rerun the same command to continue. A resumed run
produces the same `output_digest` as an uninterrupted one. The run id includes the source file list, so if the
selected range is still being captured a rerun starts a new run: use closed ranges. `--speed N` only paces the run.
The checkpoint is a Python pickle: only load files this program wrote.

## Resources
Runs in its own process at below-normal priority and only reads `data/raw`. It still shares CPU and disk with a
collector on the same machine: watch the collector's queue-drop counters during the first heavy run.
`--workers` bounds parallel symbols. One source hour is held in memory at a time (all baselines of a symbol too);
`--batch-rows` sets the Parquet read batch. `iter_segments` holds each open segment in memory until it closes, so
labelling/building memory grows with segment length (a 24 h segment is ~864k rows x ~100 features, roughly
1 GB or more while being assembled). The dataset builder keeps integer indices per row and sample in RAM.
Progress lines (stderr, JSON) report hour, observations, elapsed time, CPU seconds and memory.

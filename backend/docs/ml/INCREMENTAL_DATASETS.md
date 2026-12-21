# Incremental dataset preparation and Parquet export

One command turns newly downloaded raw data into a grown, accumulated dataset, exported twice:
**normalized** and **not normalized**, as Parquet for the two training notebooks (Kaggle / Colab).
Feature engineering, labelling, windowing and splitting are the existing OBIS code, unchanged.

## Daily / weekly routine (Windows PowerShell)

```powershell
cd C:\order-book-intelligence\backend
.\.venv\Scripts\Activate.ps1
# 1. copy the newly downloaded raw files into data\raw (same folder layout as the collector writes)
# 2. preview, then run
python -m app.ml prepare --symbols BTCUSDT --dry-run
python -m app.ml prepare --symbols BTCUSDT --zip
```

`--symbols` defaults to every symbol found in `data/raw`. Add `--method impulse_onset` (and `--set name=value`)
for the impulse-onset labels, `--config my.json` for non-default settings (same file as `replay`/`build`; one
extra optional section `"incremental"`, below). Ctrl+C stops at the next hour boundary; run the same command
again to continue (finished units are kept).

Output:

```
data/ml/exports/<dataset_id>/
    normalized/       observations.parquet  samples.parquet  segments.parquet  manifest.json  normalization.json
    not_normalized/   observations.parquet  samples.parquet  segments.parquet  manifest.json
    obis_<dataset_id>_normalized.zip, obis_<dataset_id>_not_normalized.zip      (with --zip)
    export_summary.json
data/ml/exports/latest.json                 pointer to the newest export
data/ml/accumulated/<pipeline_id>/          ledger.json, history.jsonl, file_cache.json
```

Upload `normalized/` (or its zip) to Kaggle/Colab for notebook 1 and `not_normalized/` for notebook 2.
`python -m app.ml validate-export --dir data\ml\exports\<dataset_id>` re-checks an export.

## How incremental processing works

* A **unit** is one replay run (`replay_symbol`) over a block of consecutive new raw hours, followed by the
  existing labelling. Units of a symbol never overlap in time and are never modified.
* The **ledger** records, for every unit, its raw hours and a **content fingerprint** per hour (sha256 of every
  depth/trade/baseline file of that hour; file names and modification times do not matter, so renaming files
  re-processes nothing). Hours already covered by an active unit are skipped: no replay, no relabelling.
* The **accumulated dataset** (`sequences/<dataset_id>`, the existing builder) is rebuilt from all active units
  each run. This is cheap compared with replay, and it is what refits normalization on the (now larger) training
  split. A new `dataset_id`/export is created whenever the data changes; older ones are kept. Nothing is deleted
  or overwritten (`--force-export` moves the old export aside).
* **Overlap / changed data.** If an already processed hour gains or changes a file (typical: a still-open hour was
  downloaded, or a re-download), only the unit containing that hour is replayed again, together with the new data
  around it, and the old unit is marked `superseded` (kept on disk, excluded from the dataset). Identical events in
  duplicate files are dropped by the replay (it ignores repeated update ids and trade ids). If a changed hour belongs
  to a unit whose other raw hours were deleted, the unit is kept as processed and a warning is reported.
* **Raw data is only read.** It can be deleted after processing; the processed units stay in the dataset.
* The **pipeline id** hashes the replay configuration, feature/replay code, and label method + parameters. Changing
  any of them starts a separate accumulation (re-processing from raw) instead of mixing incompatible results.

### Gaps between collection sessions
No observation is ever created for missing time. The existing replay ends a *segment* (fresh feature engine,
new warm-up) at any depth-sequence break, aggregate-trade id gap, invalid book or recorded storage loss; the dataset
builder only accepts a window that is `sequence_length` consecutive 100 ms grid steps inside one segment. So a
window cannot cross a pause between days, a segment boundary or a unit boundary, and a long pause costs only the
warm-up and the unusable edges of each session. Sessions on different days all contribute to the same dataset.
`segments.parquet` lists every segment, the hole before it and its kind (`session_gap` if longer than
`session_gap_ms`, else `quality_break`).

Seams: the last ~horizon seconds of a unit have no complete label if no later data existed when it was processed,
and the first `sequence_length` steps of a continuation unit cannot form a window. This loses well under a minute
per seam; it is never filled in.

Cost: a new session has its own baseline and is replayed alone. A unit that *continues* an earlier capture session
(next hours of the same uninterrupted capture) must replay that session from its last baseline for context (only
the new hours are written), so for very long continuous captures prefer fewer, larger downloads.

### Configuration (`"incremental"` section or command-line flags)
| key | default | meaning |
|---|---|---|
| `merge_gap_hours` / `--merge-gap-hours` | 0 | missing raw hours tolerated inside one unit (the replay still splits at real breaks) |
| `max_unit_hours` / `--max-unit-hours` | 0 (unlimited) | cap on unit length; smaller units limit re-processing when an hour changes |
| `session_gap_ms` / `--session-gap-ms` | 300000 | threshold for labelling a hole `session_gap` in reports (reporting only) |
| `hash_files` / `--no-hash` | true | content fingerprints; `--no-hash` uses file size only (must stay the same for an accumulation) |
| `row_group_rows` | 131072 | Parquet row-group size |

Validity thresholds are the existing ones: `replay.cadence_ms` (100), `replay.max_book_age_ms` (1000),
`replay.warmup_ms` (60000), `replay.gap_pad_ms`, `dataset.sequence_length`, `dataset.embargo_ms`, `dataset.stride`.

## The two datasets

Identical samples, labels, timestamps, windows and train/val/test split (`samples.parquet` is byte-identical in both
folders; checked on every export). They differ only in the feature values of `observations.parquet`:

| | normalized | not normalized |
|---|---|---|
| values | existing pipeline: log1p / signed-log1p per feature, z-score with **training-window** statistics (per symbol), clip ±10 | the FeatureEngine outputs exactly as stored by the replay: no transform, no scaling, no clip |
| missing | 0 + `<name>__valid` mask | 0 + `<name>__valid` mask (same columns) |
| dtype | float32 | float32 (relative rounding error ≈ 6e-8) |

Both contain the same 130 columns in the order given in `manifest.features.columns` (base features, then masks).
Absolute price features are not model inputs in either variant (existing `EXCLUDED` list in
`feature_schema.py`: mid, bid/ask, microprice, absolute spread, cumulative CVD): inputs are bps, ratios and
log-flows, so a changing BTC price level does not enter the features. `manifest.normalization` (normalized variant)
also reports how far validation/test decision rows sit from training in training z-units.
In not-normalized rows that are not part of any window (warm-up) an undefined *required* feature is 0.

`observations.parquet`: `row_id, ts_ms (int64), timestamp (UTC), symbol, segment_id`, then the feature columns.
`samples.parquet`: `sample_id, split, end_row, start_row, ts_ms, timestamp, symbol, segment_id, label, label_name`
plus the other label columns (`label_<h>ms`, `impulse_start*`, or `movement_start_ts`, `confirmation_ts`,
`strength`). Those use future prices and are **never model inputs**. Sample `i` = rows `start_row..end_row` of
`observations.parquet`, target `label`. Classes: 0 DOWN, 1 NEUTRAL, 2 UP.

```python
import pandas as pd
obs = pd.read_parquet("observations.parquet"); samples = pd.read_parquet("samples.parquet")   # or polars
```

## Training notebooks
`notebooks/OBIS_1_Normalized_GRU_LSTM.ipynb` and `notebooks/OBIS_2_NotNormalized_GRU_LSTM.ipynb` (generated from one
template, so they differ only in the variant). Instructions for Kaggle and Colab are in the first cell. They train a
GRU and an LSTM, select the epoch on **validation** data (early stopping + checkpoint), and evaluate once on the
untouched test split.

## Existing code touched
* `pipeline.replay_symbol`: new optional `context_floor_ms` (default `None` = behaviour and run ids unchanged). Without
  it, a block starting after a pause replays the *previous* session from its baseline just to discard it.
* `config.load_configs`: accepts the optional `"incremental"` section.
* `cli.py`: commands `prepare` and `validate-export`.

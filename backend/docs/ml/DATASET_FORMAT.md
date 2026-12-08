# Storage and dataset format

## Intermediate tables (Parquet, zstd, schema version in file metadata)
`data/ml/<kind>/exchange=E/symbol=S/run=R[/labels=L]/date=D/hour=H/part.parquet`

| kind | content |
|---|---|
| `features` | exchange, symbol, ts, segment, last update id, book event/receive time, book age, mid, quotes, spread, warm, sync status (always `synced`: other states emit nothing), quality flags, feature version, one `f_<name>` column per feature (null = missing) |
| `mid_path` | segment, ts, mid at every applied book update |
| `segments` | segment, start, ready, valid_end, end reason. **Ignore feature rows after `valid_end_ms`.** |
| `movement_labels` | see LABEL_GENERATION.md; plus `summary.json` |
| `execution_candidates`, `execution_outcomes` | schemas only; nothing writes them in this phase |

One file per processed source hour, fixed name, replaced atomically: reruns cannot duplicate rows.
`data/ml/runs/<run_id>.json` records configuration, statistics, status and `output_digest`.
A file with another schema version or layout is refused.

## GRU dataset `data/ml/sequences/<dataset_id>/`
| file | content |
|---|---|
| `features.npy` | float32 `[rows, input_size]`, normalized; each observation stored once |
| `rows.npz` | `ts_ms`, `symbol_id`, `segment_id` per row |
| `samples_{train,val,test}.npz` | `end_row`, `ts_ms`, `symbol_id`, `label` (primary), `label_<h>ms`, `impulse_start` (primary), `impulse_start_<h>ms` |
| `impulses.npz` | one row per impulse start: `ts_ms`, `symbol_id`, `segment_id`, `horizon_ms`, `direction` |
| `normalization.json` | per-symbol or global mean/std, feature order, clip |
| `manifest.json` | columns, transforms, missing policy, cadence, sequence length, label and dataset config, symbols, split boundaries, counts, rejections, source runs and time range, versions, checksums |

Sample `i` = `features[end_row[i]-L+1 : end_row[i]+1]`, target `label[i]`. Windows are not flattened or duplicated
on disk. Processing order: transform → z-score with training statistics → clip ±10 → missing to 0 → append masks.

```python
from torch.utils.data import DataLoader          # install torch in the training phase
from app.ml.dataset import SequenceDataset

train = SequenceDataset(r"data\ml\sequences\<dataset_id>", "train")   # symbol="BTCUSDT" optional
x, y = train.materialize(0, 256)                  # [256, L, input_size], [256]
loader = DataLoader(train, batch_size=256, shuffle=True)   # shuffling WITHIN train is fine
```
`symbol_id` (index into `manifest["symbols"]`) is kept per sample for a shared multi-symbol model; it is not
a feature column. Sequence lengths 50/100/200 are chosen with `dataset.sequence_length`.
`horizon_ms=` selects another label. The splits were purged using the longest horizon, so all are safe.
At 100 ms stride 1, neighbouring windows overlap almost completely: sample counts greatly overstate independent
evidence. Consider `stride` 5–10, and judge models on separate time periods.

## Impulse starts

An *impulse start* is the first decision of a run of consecutive UP (or DOWN) labels, the same
"episode" the label explorer's Find buttons step through. Nothing is re-detected or relabelled;
the flag is read off the stored labels (`app/ml/impulses.py`).

- `impulse_start*` in the sample files is `+1` (UP start), `-1` (DOWN start) or `0`. It describes
  the sample's own decision and is derived from the label, so it **uses future prices: it is a
  label-side value, never a model input.**
- `impulses.npz` lists every start in the build, including decisions that did not become
  samples, so the explorer's markers and the training data can be compared one to one.

## Impulse-onset datasets (`--method impulse_onset`)

`manifest.json` has `label_method: "impulse_onset"` and `label_reach_ms` (how far past a decision its label can
depend on prices; the split purge and embargo use it). Differences from the first-passage layout:

* `samples_<split>.npz` additionally holds `movement_start_ts`, `confirmation_ts` and `strength`
  (0 small, 1 strong) per sample, `-1` for NEUTRAL. They are **label-side metadata that use future prices and
  are never model input**. `ts_ms < movement_start_ts` holds strictly for every UP/DOWN sample.
  `impulse_start*` (run starts of per-timestamp labels) is not written.
* `events.npz` lists every candidate of the build: `symbol_id`, `segment_id`, `movement_start_ts`, `onset_ts`,
  `sharp_ts`, `confirmation_ts`, `peak_ts`, `end_ts`, `duration_ms`, `direction` (+1/−1), `strength`, `outcome` (index into
  `OUTCOMES` of `labels_impulse.py`: movement, false_breakout, overlap_suppressed, incomplete), `peak_bps`,
  `sigma_bps`; `impulses.npz` is not written.
* `validate-dataset` also checks that no input sequence reaches `movement_start_ts` and that no NEUTRAL sample
  has a candidate start within its quiet horizon.

# Impulse onset labels (method `impulse_onset`, version 2.1.0)

The legacy labels (`LABEL_GENERATION.md`, method `first_passage`, version 1.0.0) ask for every 100 ms
timestamp: *which barrier is touched first?* That teaches a GRU what happened **after** a timestamp, and
labels almost every observation, so a trend produces hundreds of near-identical UP rows and every quiet
second produces ten independent NEUTRAL rows.

Impulse onset labels ask a sharper question: **does a sharp move start from this point and then carry on?**
Movements are found on the mid-price path first. Training decisions are then placed **before** each
movement, and NEUTRAL decisions only in quiet periods. The three classes are unchanged: `DOWN=0`,
`NEUTRAL=1`, `UP=2`. Strength (small / strong) is metadata, never a fourth class.

Both methods are kept and stored side by side (`movement_labels/` and `impulse_labels/`), so results can be
compared. The legacy code is untouched: its label ids did not change.

## The rule

A point P (the *origin*) is labelled **UP** when, in this order:

1. **Step 1, sharp.** The price moves away from P, upward, by the *sharp distance* **within the sharp time
   limit** (`sharp_window_ms`, default 1 s). A slower start is not sharp, however far it eventually goes.
2. **Step 2, continuation.** From there the move goes on **the same way** until it is the *significant
   distance* from P, within the *continuation time limit* (`continuation_window_ms`, default 10 s, counted from
   the sharp move), and **giving back at most the pullback allowed** on the way: `pullback_fraction` (default
   30%) of the sharp distance, measured from the running high.

**DOWN** is the mirror image. If the sharp move goes down first, the label is decided by whether *that* move
continues; whichever direction moves sharply first and then carries on gives the label.

If step 2 fails (the move stalls past the time limit, or pulls back more than allowed) the candidate is a
**false breakout**: not a movement, and not neutral either, so no decision near it is labelled. If the data
ends before step 2 can be judged it is `incomplete` and also excluded.

All distances are in basis points of P's price. Each is `max(multiplier × sigma, floor)`, where sigma is
volatility measured only from data **before** P. They never decrease along the chain: onset ≤ sharp ≤
significant ≤ strong.

### How it is found

For one direction on the mid path of a segment (UP shown):

* The origin is the lowest mid of the last `sharp_window_ms` (the latest one on ties): the last moment the
  price was at rest before it left. `origin_ts` is its time. Because the origin is searched only in that
  window, the sharp distance is by construction covered within the sharp time limit.
* `onset_ts`: first update at which the price is one *onset distance* from the origin.
* `sharp_ts`: first update at which it is one *sharp distance* from the origin.
* `confirmation_ts`: first update at which it is the *significant distance* from the origin, with the time
  and pullback conditions of step 2 satisfied. This is when the movement is confirmed. For candidates that
  were not confirmed the confirmation fields repeat the sharp crossing: nothing was confirmed.
* `movement_start_ts` is the origin (`start_reference = "origin"`, default and strictest: the model input ends
  before the price has left at all) or the onset crossing (`"onset"`: then the onset distance decides when
  the movement starts).
* After confirmation the movement is followed until the price gives back `reversal_fraction` of its gain, or
  `max_duration_ms` after the origin, or the end of the segment. The largest gain is `peak_bps` at `peak_ts`.
  `strength` is **strong** if `peak_bps` reached the strong distance, otherwise **small**.

### Overlaps

UP and DOWN candidates are found independently; their extents are `[movement_start_ts, peak_ts]`. If two
overlap, the one **confirmed first** is kept and the other becomes `overlap_suppressed` (not labelled, not
neutral). Touching ends do not overlap, so a reversal that starts exactly at the previous peak keeps both.
A false breakout occupies `[movement_start_ts, end_ts]`; a movement inside it that **only undoes it** (it does
not travel beyond the breakout's origin by at least the breakout's sharp distance) is suppressed too, because a
failed breakout giving its move back is not a new movement. A reversal that goes clearly past where the failed
move began is a movement of its own.

## Samples that become training data

* **UP / DOWN.** For each kept movement, `event_samples` decisions at or before
  `movement_start_ts − onset_lead_ms` (`event_sample_spacing_ms` apart). Each stores `movement_start_ts`,
  `confirmation_ts`, `strength` and `lead_ms`.
* **NEUTRAL.** A decision is neutral only if: it is warm and has `vol_lookback_ms` of history; its quiet future
  `neutral_horizon_ms` is fully known; no candidate (movement, false breakout, suppressed or incomplete)
  starts within `neutral_horizon_ms` after it, is in progress, or ended within `neutral_cooldown_ms` before
  it; and it is at least `neutral_spacing_ms` after the previous neutral decision. Everything else is simply not
  a training sample.
* If two movements want the same decision time, the earlier one keeps it.

## No leakage

* Every UP/DOWN decision time is **strictly before** `movement_start_ts` (`onset_lead_ms ≥ 1`), so a GRU
  sequence ending at that decision ends strictly before the movement starts. Dataset validation re-checks this
  for every sample (`validate_dataset`), and checks that no NEUTRAL sample has a candidate movement start in its
  quiet horizon.
* The label of a movement is fixed by prices up to its `confirmation_ts` (a test cuts the path there and gets
  the same movement). Peak and strength use the follow-through after that. All of it is used **only to decide
  the label**, never as input.
* `movement_start_ts`, `confirmation_ts` and `strength` are stored with each sample as **metadata**. They are
  not columns of `features.npy`; the feature matrix is exactly `normalize(transform(features))` with
  training-window statistics (a test asserts this). Features come from the unchanged `FeatureEngine` replay.
* Train/validation/test purge and embargo use the label's real reach (`max_duration_ms` + lead, or the
  neutral horizon), stored as `label_reach_ms`, not a fixed horizon.
* The explorer shows the last input time T and marks everything after it as "used only to decide the label".

## Parameters

Set them in the `"impulse_labels"` section of the config file (see `impulse_labels.example.json`, which equals
the defaults), or per run with `--set name=value` (repeatable). Unknown names and inconsistent combinations
are errors. Every parameter is also an editable field in the Label Explorer's *Compare parameter sets* panel.
Defaults are research starting points, **not validated on real markets**.

| Parameter | Default | Unit | Effect |
|---|---|---|---|
| **Volatility adjustment** | | | |
| `vol_method` | `realized` | | `realized` (root mean square of returns) or `atr` (average high-low range) |
| `vol_lookback_ms` | 60000 | ms | History before the origin used to measure sigma. Origins and decisions with less history are skipped |
| `vol_sample_ms` | 1000 | ms | Sampling step of the realized estimator / bar length for atr |
| `vol_horizon_ms` | 0 | ms | Time scale sigma is quoted for. 0 uses `sharp_window_ms` |
| **Onset** | | | |
| `start_reference` | `origin` | | `origin` or `onset`: whether `movement_start_ts` is the last moment of rest or the onset crossing |
| `onset_multiplier` | 0.5 | × sigma | Distance from the origin that counts as the first departure (`onset_ts`) |
| `onset_min_bps` | 0.5 | bps | Floor of the onset distance in quiet markets |
| **Step 1: sharp move** | | | |
| `sharp_multiplier` | 1.5 | × sigma | Distance that must be covered fast. Raise it to demand sharper moves |
| `sharp_min_bps` | 2.0 | bps | Floor of the sharp distance. Keeps tiny jumps out |
| `sharp_window_ms` | 1000 | ms | The sharp distance must be covered within this time of the origin. Also the window the origin is searched in |
| **Step 2: continuation** | | | |
| `significant_multiplier` | 3.0 | × sigma | Distance the move must carry on to. The main control of how many UP/DOWN movements there are |
| `significant_min_bps` | 4.0 | bps | Floor of the significant distance |
| `continuation_window_ms` | 10000 | ms | Time allowed, counted from the sharp move, to reach the significant distance. Otherwise the move stalled |
| `pullback_fraction` | 0.3 | fraction | Give-back allowed on the way, as a share of the sharp distance, from the running high. More than this is a false breakout. 0 allows none |
| `cost_multiple` | 0.0 | × (fee + spread) | If above 0, the significant distance is at least this multiple of fee plus spread. 0 disables |
| `round_trip_fee_bps` | 10.0 | bps | Fee assumption for the cost floor. No effect while `cost_multiple` is 0 |
| **Follow-through and strength** | | | |
| `max_duration_ms` | 20000 | ms | A confirmed movement is followed at most this long after its origin. Must be ≥ `sharp_window_ms + continuation_window_ms` |
| `reversal_fraction` | 0.5 | fraction | After confirmation the movement ends when this share of its gain is given back. Higher keeps trends with deep pullbacks whole |
| `strong_multiplier` | 5.0 | × sigma | Peak distance that makes a movement `strong` (metadata only). Not smaller than the significant distance |
| `strong_min_bps` | 8.0 | bps | Floor of the strong distance |
| **Movement samples** | | | |
| `onset_lead_ms` | 100 | ms | Decisions are at least this long before `movement_start_ts` (≥ 1) |
| `event_samples` | 1 | count | Decisions per movement, stepping back from the first |
| `event_sample_spacing_ms` | 500 | ms | Time between those decisions |
| **Neutral samples** | | | |
| `neutral_horizon_ms` | 5000 | ms | A neutral decision promises no movement starts within this time |
| `neutral_cooldown_ms` | 3000 | ms | No neutral decisions this soon after a candidate ends |
| `neutral_spacing_ms` | 5000 | ms | Minimum time between neutral decisions. Larger = fewer, more independent neutrals |

Consistency rules: onset ≤ sharp ≤ significant ≤ strong (multiplier and floor each); the two time limits are
positive and `max_duration_ms ≥ sharp_window_ms + continuation_window_ms`; `0 ≤ pullback_fraction < 1`;
`0 < reversal_fraction < 1`; `onset_lead_ms`, `event_samples`, `event_sample_spacing_ms` ≥ 1.

### Choosing values (read before training)

* The two-step rule is selective. On a **synthetic** random walk with clustered volatility (5.6 h; there is no
  momentum in it, so every rate below is chance and says nothing about a real market), most sharp moves do not
  carry on:

  | sharp × σ | significant × σ | pullback | movements / h | failed sharp moves / h | NEUTRAL decisions / h |
  |---|---|---|---|---|---|
  | 1.5 (default) | 3.0 (default) | 0.3 | 78 | 483 | 291 |
  | 1.5 | 3.0 | 0.5 | 104 | 371 | 282 |
  | 1.0 | 2.5 | 0.3 | 96 | 671 | 288 |
  | 2.0 | 4.0 | 0.3 | 43 | 308 | 339 |
  | 1.5 | 4.0 | 0.3 | 37 | 577 | 293 |

  Check the class balance in the explorer's comparison table on your own data. NEUTRAL can outnumber UP/DOWN
  several times over; raise `neutral_spacing_ms` or use class weights if that hurts training.
* `pullback_fraction` and the two time limits decide how "clean" a continuation must be. Looser values accept
  more movements and more noise.
* NEUTRAL is scarce in volatile markets by design: it needs a quiet stretch of `neutral_horizon_ms` +
  `neutral_cooldown_ms`.
* UP/DOWN here means "a sharp move that carried on for an unusually large distance given recent volatility",
  **not** "profitable". Set `cost_multiple` and your own fee for a cost floor. Labels use mid-price.
* Do not tune distances to flatter validation accuracy; choose them from the training period only.

## Using it

```
python -m app.ml labels --runs <run> --method impulse_onset [--config cfg.json] [--set sharp_window_ms=800]
python -m app.ml build  --runs <run> --method impulse_onset [--config cfg.json] [--set ...]
python -m app.ml validate-dataset --dataset <id>
```

Without `--method` the legacy first-passage labels are used exactly as before. A different parameter set gives
a different label id and never overwrites another. In the Labels page, **Impulse onset (v2)** shows the
movement start (dot), the end of the sharp move (ring), where it was confirmed (diamond), the peak (square) and
the movement (thick line) on the price line, rejected candidates, one movement in detail, and a comparison of
two parameter sets on the same window (detected live on the stored price path; nothing is stored). The
comparison prints the `--set` arguments to reproduce B.

## Stored data

`impulse_labels/exchange=…/symbol=…/run=…/labels=<id>/`: `summary.json`, `events/…/part.parquet` (every
candidate: `outcome` ∈ movement, false_breakout, overlap_suppressed, incomplete; `movement_start_ts`,
`origin_ts`, `onset_ts`, `sharp_ts`, `confirmation_ts`, `peak_ts`, `end_ts`, prices, `sigma_bps`, the
`onset_bps` / `sharp_bps` / `confirm_bps` (= significant) / `strong_bps` distances, `peak_bps`, `strength`,
`duration_ms`, `time_to_confirm_ms`) and `samples/…/part.parquet` (labelled decisions: `label`, `role`,
`event_id`, `movement_start_ts`, `confirmation_ts`, `lead_ms`, `strength`, `decision_mid`). In a built dataset:
`events.npz` and the extra per-sample arrays described in `DATASET_FORMAT.md`.

## Limitations

* Distances, time limits and defaults are not validated on real data.
* A movement's start is found with hindsight; that is the point of the label, and the reason it can never be
  an input.
* Suppressing overlaps and false-breakout snap-backs is conservative: some real reversals are dropped from
  training rather than risk a wrong label.
* The comparison preview reads no spread, so with `cost_multiple > 0` it uses the fee only.
* One decision time can carry one label; of two movements competing for it the earlier wins.
* The rule needs a sharp *first* move: a steady trend that never accelerates is not labelled, by design.

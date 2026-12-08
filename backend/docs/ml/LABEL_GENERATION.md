# Movement labels (legacy first-passage method, v1.0.0)

> A second method, **impulse onset labels** (v2.0.0, `IMPULSE_ONSET_LABELS.md`), finds where movements start
> instead of labelling every timestamp. This legacy method is unchanged and remains the default of
> `python -m app.ml labels`; use `--method impulse_onset` for the new one.

Classes: `DOWN=0`, `NEUTRAL=1`, `UP=2`; unlabelled = `-1` (never used for training).

For each warm observation at decision time `T`, mid `m0` (latest book at or before `T`), horizon `H`:

1. **Volatility, past data only**, over `vol_lookback_ms` (60 s), which must lie inside the same segment.
   * `realized` (default): sample mid every `vol_sample_ms` (1 s), `r_k` = log returns,
     `sigma_H = 1e4 * sqrt(mean(r_k^2)) * sqrt(H / sample)` bps.
   * `atr`: consecutive past bars of length `H`; mean of `(high - low) / open` in bps.
2. **Barriers** (bps): `up = max(up_multiplier*sigma_H, floor)`, `down = max(down_multiplier*sigma_H, floor)`,
   `floor = max(min_move_bps, cost_multiple * (round_trip_fee_bps + spread_bps_at_T))`.
   Prices: `m0*(1+up/1e4)`, `m0*(1-down/1e4)`.
3. **First passage** on every book update in `(T, T+H]` (not only the 100 ms grid). Touching counts.
   First upper → `UP`; first lower → `DOWN`; neither → `NEUTRAL`.
4. **Ambiguity:** if both barriers are first reached within the same `ambiguity_interval_ms` bucket after `T`,
   the label is dropped (default, status `ambiguous`) or made `NEUTRAL` (`ambiguity_policy: "neutral"`).
5. **Completeness:** `T + H <= valid_end_ms`, otherwise `incomplete_future_horizon`.

Movement before `T` cannot create a label: barriers are anchored at `m0` and only later updates are tested.
A trend that was already running can of course continue.

## Stored per (decision, horizon)
decision time and mid; future max, min, terminal price; first upper/lower crossing time; realized move (terminal, bps);
`max_up_bps`, `max_down_bps`; MFE/MAE (relative to the label: for `DOWN`, favourable = downward; for `NEUTRAL`,
favourable = upward by convention); time to move; `sigma_bps`; barrier widths and prices; label, status, ambiguity
flag; label config id and version.

## Choosing settings: read this before training
* Defaults (`1.5` multipliers, `min_move_bps=1`, cost floor **off**) are research starting points, not validated.
  `UP`/`DOWN` therefore means "unusually large for recent volatility", **not** "profitable". With the default cost
  floor off, many such moves will be smaller than trading fees. Set `cost_multiple` (e.g. 1.0) and your own
  `round_trip_fee_bps` to require moves beyond costs; expect far fewer directional labels.
* Do not tune multipliers to make accuracy look good. Choose them from the training period only.
* Labels use mid-price. Executable bid/ask belongs to the execution dataset.
* Samples next to data gaps are removed. If gaps cluster in violent markets, those periods are under-represented.

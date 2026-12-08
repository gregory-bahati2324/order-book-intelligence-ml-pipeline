# Feature dictionary

Generated from `app/ml/feature_schema.py` for the default research configuration.
101 features + 29 validity columns = **130 model inputs**. The column order
below is the tensor order; mask columns follow, named `<feature>__valid`, in the same relative order.
The authoritative order for any dataset is `columns` in its `manifest.json`.

All features are computed by the one `FeatureEngine` (`app/analytics/features.py`; additions in
`app/analytics/extended.py`) using only events already fed to it. Quantities are in base-asset units
and are made comparable across symbols by the transform plus per-symbol normalization.

**Missing policy.** `required`: a missing value rejects the observation and every window containing it.
`mask`: stored as 0 after normalization with `__valid = 0`.
**Transforms.** `log1p`: ln(1+x). `signed_log1p`: sign(x)·ln(1+|x|).

| col | name | formula | unit | window | transform | missing |
|---|---|---|---|---|---|---|
| 0 | `bid_qty_1` | Displayed quantity at the best quote | base asset | instant | log1p | required |
| 1 | `ask_qty_1` | Displayed quantity at the best quote | base asset | instant | log1p | required |
| 2 | `spread_bps` | 1e4·(ask−bid)/mid | bps | instant | log1p | required |
| 3 | `obi_1` | (ΣVbid−ΣVask)/(ΣVbid+ΣVask), top 1 levels | ratio −1..1 | instant | none | required |
| 4 | `obi_5` | (ΣVbid−ΣVask)/(ΣVbid+ΣVask), top 5 levels | ratio −1..1 | instant | none | required |
| 5 | `obi_10` | (ΣVbid−ΣVask)/(ΣVbid+ΣVask), top 10 levels | ratio −1..1 | instant | none | required |
| 6 | `obi_20` | (ΣVbid−ΣVask)/(ΣVbid+ΣVask), top 20 levels | ratio −1..1 | instant | none | required |
| 7 | `obi_weighted_10` | OBI over 10 levels, level i weighted exp(−0.3·i) | ratio | instant | none | required |
| 8 | `obi_bps` | OBI over levels within ±5 bps of mid (top 20 levels only) | ratio | instant | none | mask |
| 9 | `ofi_1000` | Sum of best-level order-flow increments (Cont et al.; see ../../../docs/ANALYTICS.md) | base asset | 1000 ms | signed_log1p | required |
| 10 | `ofi_scaled_1000` | OFI / mean touch depth (qbid+qask)/2 | ratio | 1000 ms | signed_log1p | mask |
| 11 | `buy_vol_1000` | Aggressive buy / sell trade quantity | base asset | 1000 ms | log1p | required |
| 12 | `sell_vol_1000` | Aggressive buy / sell trade quantity | base asset | 1000 ms | log1p | required |
| 13 | `delta_1000` | buy_vol − sell_vol | base asset | 1000 ms | signed_log1p | required |
| 14 | `delta_ratio_1000` | (buy−sell)/(buy+sell); undefined with no trades | ratio | 1000 ms | none | mask |
| 15 | `trades_1000` | Number of aggregate trades | count | 1000 ms | log1p | required |
| 16 | `ofi_5000` | Sum of best-level order-flow increments (Cont et al.; see ../../../docs/ANALYTICS.md) | base asset | 5000 ms | signed_log1p | required |
| 17 | `ofi_scaled_5000` | OFI / mean touch depth (qbid+qask)/2 | ratio | 5000 ms | signed_log1p | mask |
| 18 | `buy_vol_5000` | Aggressive buy / sell trade quantity | base asset | 5000 ms | log1p | required |
| 19 | `sell_vol_5000` | Aggressive buy / sell trade quantity | base asset | 5000 ms | log1p | required |
| 20 | `delta_5000` | buy_vol − sell_vol | base asset | 5000 ms | signed_log1p | required |
| 21 | `delta_ratio_5000` | (buy−sell)/(buy+sell); undefined with no trades | ratio | 5000 ms | none | mask |
| 22 | `trades_5000` | Number of aggregate trades | count | 5000 ms | log1p | required |
| 23 | `ofi_30000` | Sum of best-level order-flow increments (Cont et al.; see ../../../docs/ANALYTICS.md) | base asset | 30000 ms | signed_log1p | required |
| 24 | `ofi_scaled_30000` | OFI / mean touch depth (qbid+qask)/2 | ratio | 30000 ms | signed_log1p | mask |
| 25 | `buy_vol_30000` | Aggressive buy / sell trade quantity | base asset | 30000 ms | log1p | required |
| 26 | `sell_vol_30000` | Aggressive buy / sell trade quantity | base asset | 30000 ms | log1p | required |
| 27 | `delta_30000` | buy_vol − sell_vol | base asset | 30000 ms | signed_log1p | required |
| 28 | `delta_ratio_30000` | (buy−sell)/(buy+sell); undefined with no trades | ratio | 30000 ms | none | mask |
| 29 | `trades_30000` | Number of aggregate trades | count | 30000 ms | log1p | required |
| 30 | `book_events_per_s` | Book updates in the last second | 1/s | 1 s | log1p | required |
| 31 | `trades_per_s` | Aggregate trades in the last second | 1/s | 1 s | log1p | required |
| 32 | `momentum_bps` | 1e4·(mid_t−mid_{t−5s})/mid_{t−5s} (this is the 5 s return) | bps | 5 s | none | required |
| 33 | `liq_bid_added_5000` | Sum of positive displayed-size changes in the comparable top-20 region | base asset | 5 s | log1p | required |
| 34 | `liq_bid_withdrawn_5000` | Size decreases not explained by trades at that price (estimate) | base asset | 5 s | log1p | required |
| 35 | `liq_bid_executed_5000` | min(decrease, aggressive volume at price) (estimate) | base asset | 5 s | log1p | required |
| 36 | `liq_ask_added_5000` | Sum of positive displayed-size changes in the comparable top-20 region | base asset | 5 s | log1p | required |
| 37 | `liq_ask_withdrawn_5000` | Size decreases not explained by trades at that price (estimate) | base asset | 5 s | log1p | required |
| 38 | `liq_ask_executed_5000` | min(decrease, aggressive volume at price) (estimate) | base asset | 5 s | log1p | required |
| 39 | `liq_migration_bps` | Change of the displayed-liquidity centre of mass since previous book | bps | one update | signed_log1p | mask |
| 40 | `bid_hhi` | Σ share² of level sizes, top 20 | ratio | instant | none | required |
| 41 | `ask_hhi` | Σ share² of level sizes, top 20 | ratio | instant | none | required |
| 42 | `bid_walls` | Levels with size ≥ 3× median of top 20 | count | instant | none | required |
| 43 | `ask_walls` | Levels with size ≥ 3× median of top 20 | count | instant | none | required |
| 44 | `micro_dev_bps` | 1e4·(microprice−mid)/mid | bps | instant | none | required |
| 45 | `micro_depth5_dev_bps` | Same, using top-5 VWAPs (depth_weighted_microprice) | bps | instant | signed_log1p | required |
| 46 | `spread_change_bps` | 1e4·(spread_now−spread_prev_update)/mid | bps | one update | signed_log1p | required |
| 47 | `spread_vol_bps` | 1e4·sample std of absolute spread / mid | bps | 30 s | log1p | required |
| 48 | `spread_ratio_30000` | spread_bps / mean spread_bps over book updates (spread regime) | ratio | 30 s | log1p | required |
| 49 | `depth_bid_1bps` | Σ displayed size within 1 bps of mid on that side; undefined if the 1000-level list ends before the band edge | base asset | instant | log1p | mask |
| 50 | `depth_ask_1bps` | Σ displayed size within 1 bps of mid on that side; undefined if the 1000-level list ends before the band edge | base asset | instant | log1p | mask |
| 51 | `band_imb_1bps` | (bid−ask)/(bid+ask) of the two band depths | ratio | instant | none | mask |
| 52 | `depth_bid_5bps` | Σ displayed size within 5 bps of mid on that side; undefined if the 1000-level list ends before the band edge | base asset | instant | log1p | mask |
| 53 | `depth_ask_5bps` | Σ displayed size within 5 bps of mid on that side; undefined if the 1000-level list ends before the band edge | base asset | instant | log1p | mask |
| 54 | `band_imb_5bps` | (bid−ask)/(bid+ask) of the two band depths | ratio | instant | none | mask |
| 55 | `depth_bid_10bps` | Σ displayed size within 10 bps of mid on that side; undefined if the 1000-level list ends before the band edge | base asset | instant | log1p | mask |
| 56 | `depth_ask_10bps` | Σ displayed size within 10 bps of mid on that side; undefined if the 1000-level list ends before the band edge | base asset | instant | log1p | mask |
| 57 | `band_imb_10bps` | (bid−ask)/(bid+ask) of the two band depths | ratio | instant | none | mask |
| 58 | `largest_bid_dist_bps` | Distance from mid to the largest level within 10 bps (ties: nearer) | bps | instant | none | mask |
| 59 | `largest_bid_rel` | That size / median size of levels within 10 bps | ratio | instant | log1p | mask |
| 60 | `largest_ask_dist_bps` | Distance from mid to the largest level within 10 bps (ties: nearer) | bps | instant | none | mask |
| 61 | `largest_ask_rel` | That size / median size of levels within 10 bps | ratio | instant | log1p | mask |
| 62 | `bid_wall_nearest_bps` | Distance to the nearest wall; undefined without walls | bps | instant | log1p | mask |
| 63 | `bid_wall_max_ratio` | Largest wall size / median (0 without walls) | ratio | instant | log1p | required |
| 64 | `bid_wall_max_age_ms` | Longest continuous observation of a current wall PRICE LEVEL (not an order) | ms | since first seen | log1p | required |
| 65 | `bid_wall_replenish_30000` | Times a wall level fell and then rose ≥10 % while staying a wall | count | 30 s | log1p | required |
| 66 | `ask_wall_nearest_bps` | Distance to the nearest wall; undefined without walls | bps | instant | log1p | mask |
| 67 | `ask_wall_max_ratio` | Largest wall size / median (0 without walls) | ratio | instant | log1p | required |
| 68 | `ask_wall_max_age_ms` | Longest continuous observation of a current wall PRICE LEVEL (not an order) | ms | since first seen | log1p | required |
| 69 | `ask_wall_replenish_30000` | Times a wall level fell and then rose ≥10 % while staying a wall | count | 30 s | log1p | required |
| 70 | `depth_slope_bid` | Σ size of top 20 / distance of the 20th level | base asset per bps | instant | log1p | required |
| 71 | `withdraw_intensity_bid` | liq_withdrawn_5000 / current top-20 depth | ratio | 5 s | log1p | required |
| 72 | `replenish_ratio_bid` | added/(added+executed); undefined when nothing executed. Window-level, not matched per price | ratio | 5 s | none | mask |
| 73 | `depth_slope_ask` | Σ size of top 20 / distance of the 20th level | base asset per bps | instant | log1p | required |
| 74 | `withdraw_intensity_ask` | liq_withdrawn_5000 / current top-20 depth | ratio | 5 s | log1p | required |
| 75 | `replenish_ratio_ask` | added/(added+executed); undefined when nothing executed. Window-level, not matched per price | ratio | 5 s | none | mask |
| 76 | `obi_1_chg_1000` | OBI_1(t) − OBI_1(t−1000 ms) | ratio | 1000 ms | none | required |
| 77 | `obi_5_chg_1000` | OBI_5(t) − OBI_5(t−1000 ms) | ratio | 1000 ms | none | required |
| 78 | `micro_chg_bps_1000` | 1e4·(microprice_t − microprice_{t−w})/mid_t | bps | 1000 ms | signed_log1p | required |
| 79 | `obi_1_chg_5000` | OBI_1(t) − OBI_1(t−5000 ms) | ratio | 5000 ms | none | required |
| 80 | `obi_5_chg_5000` | OBI_5(t) − OBI_5(t−5000 ms) | ratio | 5000 ms | none | required |
| 81 | `micro_chg_bps_5000` | 1e4·(microprice_t − microprice_{t−w})/mid_t | bps | 5000 ms | signed_log1p | required |
| 82 | `ret_bps_1000` | 1e4·(mid_t−mid_{t−w})/mid_{t−w} | bps | 1000 ms | signed_log1p | required |
| 83 | `ret_bps_30000` | 1e4·(mid_t−mid_{t−w})/mid_{t−w} | bps | 30000 ms | signed_log1p | required |
| 84 | `rvol_bps_1000` | 1e4·sqrt(Σ r²), r = log mid return between consecutive book updates | bps | 1000 ms | log1p | required |
| 85 | `rvol_bps_5000` | 1e4·sqrt(Σ r²), r = log mid return between consecutive book updates | bps | 5000 ms | log1p | required |
| 86 | `rvol_bps_30000` | 1e4·sqrt(Σ r²), r = log mid return between consecutive book updates | bps | 30000 ms | log1p | required |
| 87 | `buy_count_per_s_5000` | Aggressive buy / sell trade count ÷ window seconds | 1/s | 5 s | log1p | required |
| 88 | `sell_count_per_s_5000` | Aggressive buy / sell trade count ÷ window seconds | 1/s | 5 s | log1p | required |
| 89 | `large_trade_ratio_5000` | max trade size in 5 s / mean size in 300 s; needs ≥20 trades | ratio | 5 s over 300 s | log1p | mask |
| 90 | `large_trade_count_5000` | Trades ≥5× the mean of PRIOR trades (300 s) at arrival | count | 5 s | log1p | required |
| 91 | `impact_bps_per_depth` | momentum_bps·sign(delta_5s) / (\|delta_5s\|/mean top-5 side depth); undefined if that ratio <0.05. Negative = price moved against the flow | bps per depth unit | 5 s | signed_log1p | mask |
| 92 | `bid_absorption_score` | Existing absorption heuristic score for that signal, 0 if inactive; not a probability | 0..1 | 5 s, baseline ≤300 s | none | required |
| 93 | `bid_absorption_duration_ms` | Time the signal has been continuously active at grid snapshots | ms | since onset | log1p | required |
| 94 | `ask_absorption_score` | Existing absorption heuristic score for that signal, 0 if inactive; not a probability | 0..1 | 5 s, baseline ≤300 s | none | required |
| 95 | `ask_absorption_duration_ms` | Time the signal has been continuously active at grid snapshots | ms | since onset | log1p | required |
| 96 | `sweep_levels_signed` | Levels consumed by an active sweep, + buy / − sell, else 0 | count | 5 s | signed_log1p | required |
| 97 | `sweep_move_bps_signed` | Price impact of the active sweep, signed, else 0 | bps | 5 s | signed_log1p | required |
| 98 | `book_rate_ratio_30000` | book updates in last 1 s / average per second over 30 s | ratio | 1 s vs 30 s | log1p | required |
| 99 | `pressure_score` | Existing rule-based pressure score; uncalibrated | −1..1 | mixed | none | mask |
| 100 | `pressure_quality` | Existing completeness·agreement·spread factor | 0..1 | mixed | none | mask |

## Engine outputs that are deliberately not model inputs
They remain available to the live system; raw `mid`, quotes and `spread_bps` are stored in `features/`.

| name | reason |
|---|---|
| `mid` | absolute price |
| `best_bid` | absolute price |
| `best_ask` | absolute price |
| `spread` | absolute price units (spread_bps is used) |
| `spread_change` | absolute price units (spread_change_bps is used) |
| `spread_vol` | absolute price units (spread_vol_bps is used) |
| `microprice` | absolute price |
| `microprice_dev` | absolute price units (micro_dev_bps is used) |
| `microprice_depth5` | absolute price |
| `cvd` | cumulative since segment start, non-stationary (delta_<window> is used) |

## Items from the request, and how they were treated
| Requested | Implemented as |
|---|---|
| Depth at price distances; cumulative liquidity in bps bands | `depth_*bps`, `band_imb_*` (bands 1/5/10 bps, configurable) |
| Distance to largest concentration / significant zones | `largest_*_dist_bps`, `*_wall_nearest_bps` |
| Relative wall size, persistence, age, replenishment | `*_wall_max_ratio`, `*_wall_max_age_ms`, `*_wall_replenish_*` |
| Withdrawal intensity; replenishment after execution | `withdraw_intensity_*`, `replenish_ratio_*` |
| Depth slope; imbalance and microprice changes | `depth_slope_*`, `obi_*_chg_*`, `micro_chg_bps_*` |
| Realized volatility, multi-window returns | `rvol_bps_*`, `ret_bps_*`, `momentum_bps` |
| Trade arrival and aggressive intensity | existing `trades_*`, `*_vol_*`; new `*_count_per_s_*` |
| Large trades; price move vs aggressive volume | `large_trade_*`, `impact_bps_per_depth` |
| Absorption strength/duration; sweep magnitude/impact | `*_absorption_*`, `sweep_*` |
| Spread regime; book stability / event-rate abnormality | `spread_ratio_30000`, `book_rate_ratio_30000` |

## Limits of these measurements
* Level-2 data: no order identities and no queue positions. "Wall age" is the age of a price level observation.
* Liquidity farther from mid than the REST baseline reached is only known once it updates. Observations whose widest
  band exceeds the baseline's price range carry the quality flag `band_beyond_baseline_range`; treat those band
  depths as lower bounds.
* Executed/withdrawn splits are estimates (depth and trade streams are not perfectly aligned).
* Warm-up (default 60 s) covers the 30 s windows and the 60 s absorption baseline minimum. The absorption and
  large-trade baselines keep lengthening up to 300 s of segment age, as they do live. A shorter warm-up rejects rows.
* Extended features are off in the live service (`FeatureConfig.extended=None`). Serving a future model requires
  enabling the same configuration live.

# Analytics reference (Phase 5)

All metrics live in `backend/app/analytics/`. They are pure/deterministic and are shared by the live
service, replay, and ML dataset generation through `FeatureEngine` (so training and serving features cannot
drift). Notation: bids/asks are lists of `(price, qty)` best-first; V = displayed quantity.
**Everything below measures *displayed* liquidity and *observed* trades. Nothing claims intent, genuineness
of orders, or future price direction.**

| Metric | Definition | Inputs | Update | Main limitations |
|---|---|---|---|---|
| **OBI_n** (`imbalance.py`) | `(ΣV_bid − ΣV_ask)/(ΣV_bid + ΣV_ask)` over top n levels, in [−1, 1]. n ∈ {1,5,10,20} (configurable) | book | every book event | Displayed ≠ executable; can be cancelled/spoofed. State, not flow. |
| Weighted OBI | level i (0-based) weighted by `exp(−decay·i)`; decay 0 = plain OBI | book | every event | Decay is a prior, not fitted. |
| OBI within X bps | OBI over levels priced within ±X bps of mid | book | every event | Sensitive to X; thin books give None. |
| **OFI** (`order_flow.py`) | Cont–Kukanov–Stoikov best-level OFI: `e_n = q^b_n·1[P^b_n ≥ P^b_{n−1}] − q^b_{n−1}·1[P^b_n ≤ P^b_{n−1}] − q^a_n·1[P^a_n ≤ P^a_{n−1}] + q^a_{n−1}·1[P^a_n ≥ P^a_{n−1}]`; windowed sum. `ofi_scaled` = windowed OFI / mean touch depth | consecutive top-of-book | **every** book event (sampling loses intermediate changes) | Best level only. None until one increment observed. Reset on resync. |
| **Trade delta** (`order_flow.py`) | aggressive buy vol − aggressive sell vol per window; ratio `(b−s)/(b+s)`; CVD = running total. `buyer_is_maker=true` ⇒ aggressive SELL | aggTrade | every trade | aggTrade merges fills of one taker order; hidden/iceberg size invisible; CVD resets with process. |
| **Microprice** (`microprice.py`) | `(P_ask·Q_bid + P_bid·Q_ask)/(Q_bid+Q_ask)`; depth variant uses top-n VWAPs | best quotes | every event | **Identity: `P_micro − P_mid = (spread/2)·OBI_1`** — it is a rescaled OBI_1 and adds no independent information. The pressure score therefore uses them as ONE input. Not Stoikov's fitted martingale microprice. |
| **Spread** (`spread.py`) | abs = ask−bid; bps = 1e4·abs/mid; change vs previous observation; rolling sample std | best quotes | every event | BTC perps are often pinned at one tick ⇒ std often 0; widening is the signal. |
| **Liquidity diff** (`liquidity.py`) | per side: added, withdrawn, executed (estimated), net, compared **only over the price region both top-N windows cover** (avoids false adds when levels slide into/out of the window). `executed ≈ min(decrease, aggressive volume traded at that price)` | consecutive books + trades | every event | Executed/withdrawn split is an estimate: depth and aggTrade are separate, unsynchronized streams. |
| Concentration | HHI `Σ s_i²` and top-level share over top n | book | every event | Depends on n. |
| Walls / persistence | wall: `q ≥ ratio·median(q over top n)` (default 3×); persistent: continuously present ≥ min_age_ms (5 s) | book | every event | A wall is displayed size only; not evidence it is genuine. |
| Migration | Δ of combined bid+ask center of mass (bps from mid) between updates | book | every event | Moves with any asymmetric change; context needed. |
| Unusual change | added/withdrawn volume with EWMA z-score ≥ 4 after 30-sample warm-up | liquidity diff | every event | Heavy-tailed data ⇒ some false positives; thresholds are config. |
| **Absorption** (`absorption.py`) | one-sided aggressive volume ≥ 3× baseline, dominance ≥ 0.6, price follow-through < 0.5 bps; passive-side depth holding (≥ 80 %) confirms. `ask_absorption` = buying absorbed, `bid_absorption` = selling absorbed | trades, mid, depth | at snapshot | Heuristic; hidden orders/other venues invisible; score is a ranking, **not a probability**; thresholds must be tuned. Silent until 60 s of trade history. |
| **Sweep** | dominant aggressive flow consuming ≥ 3 passive levels with ≥ 1 bps move | trades, books | at snapshot | Same caveats; levels measured against book at window start. |
| **Pressure score** (`pressure.py`) | 5 groups (book_depth, top_of_book[+microprice], order_flow, trade_flow, momentum), each in [−1,1], weighted mean over *available* groups. direction/strength/quality/contributions/labels. Quality = completeness × agreement × spread factor | features | at snapshot | **Uncalibrated, rule-based; not a probability.** Default weights are untuned priors; validate with the Phase 9 evaluation before relying on them. |

## Correlation handling (no double counting)
* OBI at 5/10/20 levels share most of their volume ⇒ **averaged into one group**, never summed (tested).
* Microprice ≡ OBI_1 up to scale ⇒ **one group** (`top_of_book`).
* OFI (flow) and OBI (state) and trade delta (executed flow) are genuinely different measurements, kept separate.
  They are still correlated in practice; the weights are a prior and should be re-fitted on data.

## Runtime contract (`FeatureEngine`)
`on_book` per applied event, `on_trade` per aggTrade, `snapshot(ts)` at publication cadence, `reset_book()` after
any resync/reconnect. No I/O, clocks or randomness (determinism is tested). Run it **outside** the ingestion loop.
Measured cost (sandbox, 25-level books): ~91 µs per book event, ~131 µs per snapshot.

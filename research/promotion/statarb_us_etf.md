# Promotion report: B_statarb (statarb_us_etf.toml)

**Decision: DROP: fails promotion; not tuned to pass**

Base run `560f4fc8-9ae5-b1f3-33b1-f94214d5b799`, 2005-01-04 to 2026-12-11 (5520 sessions, calendar XNYS). Sharpe -0.12, CAGR -0.0%, vol 0.3%, max drawdown -1.4%. 13 trials logged on this data snapshot.

| # | Gate | Result | Evidence |
|---|---|---|---|
| 1 | Hypothesis | PASS | research/hypotheses/B_statarb.md: written before any backtest of this strategy |
| 2 | In-sample, trial count | PASS | 13 trials; no in-sample fitting: parameters are the blueprint defaults |
| 3 | Purged CV / CPCV | FAIL | path Sharpe median -0.13, lower quartile -0.25, range -0.30 to -0.10 |
| 4 | Walk-forward | FAIL | OOS Sharpe -0.03 vs mean IS 0.18 (38 steps) |
| 5 | DSR / PBO | FAIL | DSR 0.013 (benchmark Sharpe 0.36 for 13 trials), PBO 0.507, t-stat -0.54 |
| 6 | Robustness | FAIL | plateau FAIL (worst formation -20%: -0.35 vs -0.12), 2x costs -0.18, sub-periods 0.18, -0.28, -0.31, crises PASS |
| 7 | Paper trading | PENDING | Milestone 3 |
| 8 | Live canary | PENDING | Milestone 5 |

## Parameter neighbourhood (annualised Sharpe)

| Variant | Sharpe |
|---|---|
| base | -0.12 |
| entry_z -20% | -0.05 |
| exit_z -20% | -0.11 |
| fdr_q -20% | 0.09 |
| max_half_life -20% | -0.12 |
| formation -20% | -0.35 |
| entry_z +20% | -0.25 |
| exit_z +20% | -0.09 |
| fdr_q +20% | -0.12 |
| max_half_life +20% | -0.12 |
| formation +20% | -0.02 |

## Crisis windows

| Window | Return | Max DD | Benchmark | Result |
|---|---|---|---|---|
| 2008 GFC (2008-09-01 to 2009-03-31) | 0.0% | 0.0% | -36.9% | PASS |
| 2018 Q4 (2018-10-01 to 2018-12-31) | -0.1% | -0.1% | -13.5% | PASS |
| 2020 COVID (2020-02-19 to 2020-04-30) | 0.0% | 0.0% | -13.2% | PASS |
| 2022 rates (2022-01-03 to 2022-10-14) | 0.0% | 0.0% | -23.8% | PASS |

## Gate rules

- **1_hypothesis**: research/hypotheses/<strategy>.md exists with thesis, expected sign and falsification criteria
- **2_in_sample**: trial count logged for the data snapshot; any calibration uses the training window only
- **3_cpcv**: CPCV (10 groups, 2 test groups, 9 paths, purge 21 sessions, embargo 1% of sessions): median path Sharpe > 0 and lower-quartile path Sharpe > 0 (our reading of 'acceptable dispersion')
- **4_walk_forward**: rolling 3y train / 6m test re-selection: aggregate OOS Sharpe >= 50% of mean IS Sharpe, IS > 0
- **5_overfitting**: DSR > 0.95 and PBO (CSCV, 16 blocks) < 0.2; t-stat reported (>= 3 needed only for new signals)
- **6_robustness**: every ±20% neighbour keeps >= 70% of base Sharpe; Sharpe > 0 at 2x costs; Sharpe > 0 in each third of the sample; drawdown inside each crisis window no worse than the max_drawdown limit

Notes: the neighbourhood is 2 values per parameter, so CPCV, walk-forward and PBO measure the risk of picking among close neighbours, not a broad search; the DSR uses every configuration logged on this data snapshot and floors the cross-trial Sharpe variance at the null sampling variance 1/(T-1). When the neighbours' Sharpe ratios are nearly equal, which configuration wins in-sample is close to a coin flip, so PBO sits near 0.5 even with little in-sample to out-of-sample decay; read it together with the walk-forward ratio.

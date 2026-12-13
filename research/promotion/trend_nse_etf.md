# Promotion report: A_trend (trend_nse_etf.toml)

**Decision: DROP: fails promotion; not tuned to pass**

Base run `1166e13f-bb01-300d-2ba6-0555539519bb`, 2010-01-05 to 2026-12-11 (4176 sessions, calendar XNSE). Sharpe 1.05, CAGR 7.4%, vol 7.0%, max drawdown -11.5%. 15 trials logged on this data snapshot.

| # | Gate | Result | Evidence |
|---|---|---|---|
| 1 | Hypothesis | PASS | research/hypotheses/A_trend.md: written after M1 had tested it; thesis and sign are the blueprint's, set before M1 |
| 2 | In-sample, trial count | PASS | 15 trials; no in-sample fitting: parameters are the blueprint defaults |
| 3 | Purged CV / CPCV | PASS | path Sharpe median 1.08, lower quartile 1.06, range 1.03 to 1.08 |
| 4 | Walk-forward | PASS | OOS Sharpe 1.04 vs mean IS 1.09 (28 steps) |
| 5 | DSR / PBO | FAIL | DSR 0.993 (benchmark Sharpe 0.44 for 15 trials), PBO 0.301, t-stat 4.26 |
| 6 | Robustness | PASS | plateau PASS (worst speeds +20%: 0.97 vs 1.05), 2x costs 0.92, sub-periods 0.87, 0.85, 1.40, crises PASS |
| 7 | Paper trading | PENDING | Milestone 3 |
| 8 | Live canary | PENDING | Milestone 5 |

## Parameter neighbourhood (annualised Sharpe)

| Variant | Sharpe |
|---|---|
| base | 1.05 |
| speeds -20% | 1.08 |
| tsmom_lookback -20% | 1.06 |
| vol_span -20% | 1.04 |
| forecast_cap -20% | 1.05 |
| buffer_frac -20% | 1.04 |
| speeds +20% | 0.97 |
| tsmom_lookback +20% | 1.00 |
| vol_span +20% | 1.05 |
| forecast_cap +20% | 1.04 |
| buffer_frac +20% | 1.05 |

## Crisis windows

| Window | Return | Max DD | Benchmark | Result |
|---|---|---|---|---|
| 2008 GFC (2008-09-01 to 2009-03-31) | n/a | n/a | n/a | N/A (before data) |
| 2018 Q4 (2018-09-01 to 2018-12-31) | -6.4% | -6.9% | -6.7% | PASS |
| 2020 COVID (2020-01-17 to 2020-04-30) | -3.2% | -6.2% | -20.4% | PASS |
| 2022 rates (2022-01-03 to 2022-06-30) | -7.3% | -9.2% | -8.6% | PASS |

## Gate rules

- **1_hypothesis**: research/hypotheses/<strategy>.md exists with thesis, expected sign and falsification criteria
- **2_in_sample**: trial count logged for the data snapshot; any calibration uses the training window only
- **3_cpcv**: CPCV (10 groups, 2 test groups, 9 paths, purge 21 sessions, embargo 1% of sessions): median path Sharpe > 0 and lower-quartile path Sharpe > 0 (our reading of 'acceptable dispersion')
- **4_walk_forward**: rolling 3y train / 6m test re-selection: aggregate OOS Sharpe >= 50% of mean IS Sharpe, IS > 0
- **5_overfitting**: DSR > 0.95 and PBO (CSCV, 16 blocks) < 0.2; t-stat reported (>= 3 needed only for new signals)
- **6_robustness**: every ±20% neighbour keeps >= 70% of base Sharpe; Sharpe > 0 at 2x costs; Sharpe > 0 in each third of the sample; drawdown inside each crisis window no worse than the max_drawdown limit

Notes: the neighbourhood is 2 values per parameter, so CPCV, walk-forward and PBO measure the risk of picking among close neighbours, not a broad search; the DSR uses every configuration logged on this data snapshot and floors the cross-trial Sharpe variance at the null sampling variance 1/(T-1). When the neighbours' Sharpe ratios are nearly equal, which configuration wins in-sample is close to a coin flip, so PBO sits near 0.5 even with little in-sample to out-of-sample decay; read it together with the walk-forward ratio.

# Promotion report: A_trend (trend_us_etf.toml)

**Decision: DROP: fails promotion; not tuned to pass**

Base run `083bf0ca-8636-3b72-7f2f-90e22f3de3f4`, 2005-01-04 to 2026-12-11 (5520 sessions, calendar XNYS). Sharpe 0.31, CAGR 2.3%, vol 8.8%, max drawdown -20.8%. 19 trials logged on this data snapshot.

| # | Gate | Result | Evidence |
|---|---|---|---|
| 1 | Hypothesis | PASS | research/hypotheses/A_trend.md: written after M1 had tested it; thesis and sign are the blueprint's, set before M1 |
| 2 | In-sample, trial count | PASS | 19 trials; no in-sample fitting: parameters are the blueprint defaults |
| 3 | Purged CV / CPCV | PASS | path Sharpe median 0.30, lower quartile 0.30, range 0.30 to 0.32 |
| 4 | Walk-forward | PASS | OOS Sharpe 0.23 vs mean IS 0.33 (38 steps) |
| 5 | DSR / PBO | FAIL | DSR 0.329 (benchmark Sharpe 0.40 for 19 trials), PBO 0.480, t-stat 1.43 |
| 6 | Robustness | FAIL | plateau PASS (worst tsmom_lookback +20%: 0.24 vs 0.31), 2x costs -0.07, sub-periods 0.29, 0.30, 0.34, crises PASS |
| 7 | Paper trading | PENDING | Milestone 3 |
| 8 | Live canary | PENDING | Milestone 5 |

## Parameter neighbourhood (annualised Sharpe)

| Variant | Sharpe |
|---|---|
| base | 0.31 |
| speeds -20% | 0.26 |
| tsmom_lookback -20% | 0.29 |
| vol_span -20% | 0.31 |
| forecast_cap -20% | 0.31 |
| buffer_frac -20% | 0.30 |
| speeds +20% | 0.32 |
| tsmom_lookback +20% | 0.24 |
| vol_span +20% | 0.29 |
| forecast_cap +20% | 0.30 |
| buffer_frac +20% | 0.31 |

## Crisis windows

| Window | Return | Max DD | Benchmark | Result |
|---|---|---|---|---|
| 2008 GFC (2008-09-01 to 2009-03-31) | 1.9% | -9.7% | -36.9% | PASS |
| 2018 Q4 (2018-10-01 to 2018-12-31) | -2.7% | -4.8% | -13.5% | PASS |
| 2020 COVID (2020-02-19 to 2020-04-30) | -2.1% | -5.5% | -13.2% | PASS |
| 2022 rates (2022-01-03 to 2022-10-14) | 17.6% | -8.8% | -23.8% | PASS |

## Gate rules

- **1_hypothesis**: research/hypotheses/<strategy>.md exists with thesis, expected sign and falsification criteria
- **2_in_sample**: trial count logged for the data snapshot; any calibration uses the training window only
- **3_cpcv**: CPCV (10 groups, 2 test groups, 9 paths, purge 21 sessions, embargo 1% of sessions): median path Sharpe > 0 and lower-quartile path Sharpe > 0 (our reading of 'acceptable dispersion')
- **4_walk_forward**: rolling 3y train / 6m test re-selection: aggregate OOS Sharpe >= 50% of mean IS Sharpe, IS > 0
- **5_overfitting**: DSR > 0.95 and PBO (CSCV, 16 blocks) < 0.2; t-stat reported (>= 3 needed only for new signals)
- **6_robustness**: every ±20% neighbour keeps >= 70% of base Sharpe; Sharpe > 0 at 2x costs; Sharpe > 0 in each third of the sample; drawdown inside each crisis window no worse than the max_drawdown limit

Notes: the neighbourhood is 2 values per parameter, so CPCV, walk-forward and PBO measure the risk of picking among close neighbours, not a broad search; the DSR uses every configuration logged on this data snapshot and floors the cross-trial Sharpe variance at the null sampling variance 1/(T-1). When the neighbours' Sharpe ratios are nearly equal, which configuration wins in-sample is close to a coin flip, so PBO sits near 0.5 even with little in-sample to out-of-sample decay; read it together with the walk-forward ratio.

# Hypothesis — Strategy A: diversified time-series momentum

**Retroactive:** written 2026-12-13, after Milestone 1 had already run Strategy A on all three markets. The thesis and
parameters are the blueprint's (§1.A, written before M1), so the stage-1 gate is recorded as met with that caveat.

## Thesis

Asset-class returns are positively autocorrelated at 1–12 month horizons because of under-reaction and de-risking
flows (Moskowitz, Ooi & Pedersen 2012; Hurst, Ooi & Pedersen 2017). A vol-targeted blend of EWMAC speeds and 12-month
TSMOM earns a positive, positively skewed return that tends to be strongest in prolonged crises.

## Expected sign and size

Positive net Sharpe of roughly 0.3–0.8 on a diversified futures-like universe; lower on an ETF-only universe (less
diversification, commission minimums at small capital). Positive monthly skew; gains in 2008 and 2022.

## What would falsify it

Out-of-sample Sharpe ≤ 0 across CPCV paths and walk-forward, or a negative return in most crisis windows.

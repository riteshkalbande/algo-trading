# Hypothesis — Strategy B: cointegrated ETF pairs, OU mean reversion

Written 2026-12-13, **before** Strategy B was coded or run on any data (promotion stage 1, blueprint §2.5).

## Thesis

Liquid US ETFs that share an economic driver (index variants, adjacent sectors, Treasury maturities, credit tiers,
precious metals) have log-price spreads that are pushed away from equilibrium by liquidity demand and revert as
liquidity providers are paid (Gatev, Goetzmann & Rouwenhorst 2006; Avellaneda & Lee 2010).

## Rules fixed in advance (blueprint §1.B, no tuning)

* Candidates: pairs within the same group tag; formation window 252 sessions on the total-return index, re-formed every
  21 sessions; prefilter return correlation ≥ 0.5.
* Engle–Granger: OLS of ln TR_A on ln TR_B, Dickey–Fuller test on the residual, p-values from a simulated null table;
  Benjamini–Hochberg FDR q < 0.05 across candidates.
* OU via AR(1) on the spread: tradeable only if 2 ≤ half-life ≤ 30 sessions.
* Entry |z| > 2.0, exit |z| < 0.5, stop |z| > 4.0, time stop 3 × half-life; relationship break (p > 0.10 at a
  re-formation) flattens and blacklists the pair for 60 sessions.
* Regime filter: no new entries when the volatility percentile > 90th, the HMM stress probability > 0.7, or average
  pairwise correlation is in its top decile.

## Expected sign and size

* **Expected sign: positive gross, small.** The edge is documented as decayed since the 1990s (Do & Faff 2010) and ETF
  spreads are arbitraged by creation/redemption, so a net Sharpe of 0–0.5 at low volatility is the realistic range.
* High hit rate (≥ 55 % of round trips), negative skew.
* **Likely failure modes:** too few pairs pass FDR in a small ETF universe; costs on two legs eat the edge; structural
  breaks (2008 credit, 2020 Treasuries, 2022 bond/equity correlation flip).

## What would falsify it

Out-of-sample (CPCV median, walk-forward) Sharpe ≤ 0, or a deflated Sharpe ≤ 0.95 after counting every configuration
tried. Per §4, a failing strategy is dropped, not re-tuned until it passes.

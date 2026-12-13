# Architecture & Strategies Blueprint
### Multi-Strategy Systematic Trading Platform — Python (quant/execution brain) · Node.js (gateway/broker middleware) · React (monitoring & kill-switch)

> **Status:** Milestones 1 and 2 implemented (see README.md): deterministic backtester, Strategy A, risk engine, regime module, Strategy B, validation suite and promotion reports (`research/promotion/`), and Strategy A presets for crypto (baseline / v2_fast / v3_breakout, compared side by side with `quant compare`), Strategy H (horizon forecasts with a cost + tax hurdle; failed its pre-registered test) and Strategy M (BTC risk-band DCA: v1 lost to plain DCA after tax, v2 with on-chain inputs beat DCA per cycle but not over the whole period, v3 frozen 2026-12-14 for a forward test). No strategy passed every §2.5 gate. M3–M5 not started.
> **Date:** 2026-12-12
> **Scope note:** This is an engineering blueprint, not investment advice. Return figures quoted below are *historical, literature-reported* ranges; they are gross of many real-world frictions and are not forecasts. Every strategy here can and will lose money in some regimes.

---

## Table of Contents
0. [Design Principles](#0-design-principles)
1. [Strategy Research & Selection](#1-strategy-research--selection)
2. [Essential Components](#2-essential-components)
3. [System Architecture](#3-system-architecture)
4. [Phased Implementation Roadmap](#4-phased-implementation-roadmap)
5. [Known Limitations & Honest Caveats](#5-known-limitations--honest-caveats)
6. [References](#6-references)
7. [Clarifying Questions](#7-clarifying-questions-before-milestone-1)

---

## 0. Design Principles

These are the rules every later decision is checked against.

| # | Principle | Consequence |
|---|-----------|-------------|
| P1 | **One signal codebase.** The exact same Python `Strategy` classes run in backtest, paper, and live. | Strategies never import a broker, a clock, or a DB driver. They receive a `Context` and return *forecasts*. Mode is injected. |
| P2 | **Python is the brain; Node holds the veto.** | Python decides *what* to hold and *how* to work orders. Node executes primitive commands, enforces hard limits independently, and owns the kill-switch. A bug in Python cannot bypass Node's limits. |
| P3 | **Defense in depth on risk.** | Three independent layers: Python portfolio risk → Node hard pre-trade gate → broker-side limits/dead-man switch. |
| P4 | **Broker is the source of truth for fills and positions.** | Internal state is continuously reconciled against the broker; trading is *gated* until reconciliation passes. |
| P5 | **Determinism and replayability.** | Every backtest is byte-reproducible from (data snapshot hash, config hash, git SHA, seed). Every live decision is replayable from the immutable decision log. |
| P6 | **Fail closed.** | Stale data, missed heartbeats, unreconciled state, or unknown order states ⇒ stop opening risk. Never "assume it's fine." |
| P7 | **Fewer, robust parameters.** | Prefer rules with literature support and plateau-shaped parameter sensitivity over optimized peaks. |
| P8 | **Edge is assumed to decay.** | Every strategy has a live-performance kill criterion defined *before* it trades. |

---

## 1. Strategy Research & Selection

### 1.0 Portfolio Construction Logic

The portfolio combines archetypes with **structurally different return sources and payoff shapes**, so their bad regimes don't coincide most of the time:

| Archetype | Payoff shape | Earns from | Typically hurt by |
|-----------|-------------|-----------|-------------------|
| A. Trend Following (TSMOM) | Positive skew, low win rate | Persistent moves, under-reaction & de-risking flows | Choppy, mean-reverting markets; sharp V-reversals |
| B. Statistical Arbitrage (pairs/residual MR) | Negative skew, high win rate | Temporary liquidity-driven mispricing | Correlation breakdown, crowded de-leveraging, structural breaks |
| C. Volatility Risk Premium (regime-filtered) | Strongly negative skew, very high win rate | Insurance premium paid by hedgers | Volatility spikes, gap moves |
| D. Order-Flow / Microstructure (execution alpha) | Many tiny edges | Short-horizon order-book pressure | Latency, adverse selection, fees |
| E. Carry / Basis (optional) | Mildly negative skew | Funding/carry differentials | Funding reversals, counterparty failure |

**Why this mix:** A (positive skew, "crisis alpha") partially hedges C (negative skew, crisis loser). B is approximately market-neutral. D reduces implementation cost across all of them. **Caveat:** in liquidity crises correlations spike — B, C and E can all lose together (e.g., Aug 2007, Mar 2020). The risk engine assumes **stressed correlations**, not average ones (§2.1).

**Initial risk budget (share of portfolio risk, not capital)** — to be re-fit after Milestone 2 validation:

| Strategy | Risk budget | Rationale |
|---|---|---|
| A. Trend | 40% | Most robust published evidence, positive skew |
| B. Stat Arb | 25% | Diversifier; edge has decayed historically, so kept moderate |
| C. VRP | 15% | Capped because of tail risk; sized by stress loss, not vol |
| E. Carry | 20% | Only if suitable venue/asset; otherwise redistributed to A/B |
| D. Microstructure | n/a | Execution overlay; measured in bps saved, not a risk budget |

---

### 1.A Strategy A — Diversified Time-Series Momentum / Trend Following (CTA-style)

**Archetype:** Trend Following / Time-Series Momentum.

**Core thesis.** Across asset classes, an asset's own past 1–12-month return positively predicts its next-month return (Moskowitz, Ooi & Pedersen 2012), a result documented back over a century in futures (Hurst, Ooi & Pedersen 2017). Proposed explanations: initial under-reaction to information, then delayed over-reaction; hedging and de-risking flows; slow-moving capital.

**Signal logic (continuous forecast, Carver-style blend of EWMA crossovers + 12-month TSMOM):**

```
Inputs per instrument i, daily close P_t, daily return r_t

Ex-ante volatility (no look-ahead):
    σ²_t = λ·σ²_{t-1} + (1-λ)·r²_t          λ chosen for ~32-day span
    σ_ann_t = σ_t · √252
    (Optional blend: 0.7·σ_short + 0.3·σ_long-run to reduce vol-estimate whipsaw)

Raw EWMAC forecasts for speed pairs (f,s) ∈ {(8,32), (16,64), (32,128), (64,256)}:
    raw_{f,s,t} = ( EMA_f(P)_t − EMA_s(P)_t ) / ( P_t · σ_t )      ← price-vol normalised

12-month TSMOM forecast:
    raw_tsmom_t = r_{t−252 → t} / ( σ_ann_t )

Scaling: each raw forecast is multiplied by a fixed scalar so that E[|F|] ≈ 10,
         estimated on the TRAINING window only, then capped to [−20, +20].

Combination:
    F_t = clip( FDM · Σ_k w_k · F_k,t , −20, +20 )
    w_k = equal weights to start (no optimisation — avoids overfitting)
    FDM = forecast diversification multiplier = 1 / √(wᵀ ρ w)  (ρ = forecast correlation)
```

**Position (contracts/shares):**

```
N*_t = (F_t / 10) · ( τ · NAV · W_i · IDM ) / ( σ_ann_t · P_t · M_i )

τ    = target annualised volatility of the strategy sleeve
W_i  = instrument weight (equal-risk to start)
IDM  = instrument diversification multiplier (capped at 2.5)
M_i  = contract multiplier (1 for shares/ETFs)
```

**Entry/exit:** No discrete entry/exit — position continuously tracks `N*`. A **no-trade buffer** suppresses churn: trade only when `|N*_t − N_held| > 0.1 · |average position|`, then trade to the buffer edge.
**Stops:** Deliberately *none* beyond the signal itself — the slow EWMAs act as the exit. Hard stops add path dependency and are a common overfitting surface. Portfolio-level circuit breakers (§2.2) still apply.
**Regime filter:** **Minimal by design.** Trend is the portfolio's crisis diversifier; filtering it by regime historically tends to remove the exact periods it earns. Only volatility scaling (inherent) and the portfolio vol cap throttle it.

**Asset class & timeframe suitability**

| Works (structural edge) | Fails / weak |
|---|---|
| Diversified liquid futures: equity indices, government bonds, FX, energies, metals, ags (30–100+ markets) | Single stocks (idiosyncratic noise, earnings gaps) |
| Daily bars, holding periods weeks–months | Intraday horizons (noise dominates, costs eat edge) |
| Liquid crypto majors (TSMOM documented by Liu & Tsyvinski 2021) — with higher vol and gap risk | Small universe: ETF-only proxies (SPY/TLT/GLD/DBC/UUP) give far less diversification and weaker Sharpe |

**Upside potential.** Literature-reported long-run gross Sharpe ratios for diversified multi-asset trend ~0.5–1.0; net-of-fee CTA indices lower (roughly 0.3–0.6). Win rate per trade typically 35–45% with average win/loss of ~2–3×. **Positive skew.** Best in prolonged directional regimes and slow-moving crises (2008, 2014 oil, 2022 rates/inflation).

**Downside & failure modes**
- **Sideways chop / range-bound markets** → repeated small whipsaw losses; multi-year flat-to-down periods are normal (e.g., 2011–2013, 2016–2018 were weak for many CTAs).
- **Sharp V-shaped reversals** (e.g., Mar–Apr 2020, policy-driven rebounds) catch the system on the wrong side.
- **Crowding** at major turning points; all CTAs reduce simultaneously.
- Expected max drawdown at 15–20% target vol: **20–30%**, multi-year.

**Associated risks**
| Risk | Severity | Mitigation |
|---|---|---|
| Slippage | Low–Medium (low turnover) | Buffering, trade at liquid sessions, limit chasing |
| Overfitting | Low if fixed literature parameters; High if speeds/stops are optimised | Fixed speed set; no per-instrument optimisation |
| Tail risk | Moderate (gaps against position) | Vol targeting, instrument caps, correlation-cluster caps |
| Latency sensitivity | Very low | Daily rebalancing is sufficient |
| Futures roll mishandling | Medium | Back-adjusted series for *signals*, actual contracts for *trading*, explicit roll calendar |

---

### 1.B Strategy B — Statistical Arbitrage: Cointegrated Pairs & Residual Mean Reversion

**Archetype:** Statistical Arbitrage / Relative-Value Mean Reversion.

**Core thesis.** Securities sharing common economic drivers (same sector, ETF vs constituents, share classes) have spreads that temporarily deviate due to liquidity demand and revert as liquidity providers are compensated (Gatev, Goetzmann & Rouwenhorst 2006; Avellaneda & Lee 2010). Returns have declined over time as the trade became crowded (Do & Faff 2010), so this is treated as a diversifier, not a core return engine.

**Signal logic**

```
Universe: liquid same-sector equities/ETFs (ADV filter, price > $5, borrowable)

Formation window (rolling, e.g. 252 trading days, training data only):
  1. Prefilter candidate pairs by sector and return correlation.
  2. Cointegration test: Engle–Granger ADF on residuals (or Johansen for baskets).
     Apply multiple-testing control (Benjamini–Hochberg FDR) — thousands of pairs ⇒
     many false positives at p<0.05 otherwise.
  3. Hedge ratio β: rolling OLS, or Kalman filter for time-varying β.

Spread:   s_t = ln P^A_t − β_t · ln P^B_t

Ornstein–Uhlenbeck fit via AR(1):  s_t = a + b · s_{t−1} + ε_t
  κ        = −ln(b) / Δt                 (mean-reversion speed)
  half-life = ln 2 / κ
  μ        = a / (1 − b)
  σ_eq     = σ_ε / √(1 − b²)

Z-score:  z_t = (s_t − μ) / σ_eq

Tradeable only if: 2 ≤ half-life ≤ 30 days, b < 1 significantly, FDR-adjusted q < 0.05

ENTRY:   z_t > +2.0  → short spread (short A, long β·B)
         z_t < −2.0  → long spread
EXIT:    |z_t| < 0.5 (or z crosses 0)
STOP:    |z_t| > 4.0                                  (divergence stop)
         holding time > 3 × half-life                  (time stop)
         rolling ADF p-value > 0.10                    (relationship break → flatten, blacklist 60d)
EVENTS:  no new entries within 2 days of either leg's earnings, M&A news,
         index rebalance, or ex-dividend date
```

**Residual (Avellaneda–Lee) variant for larger universes:** regress each stock's returns on sector ETF (or top-k PCA eigenportfolios), model the cumulative residual as OU, compute s-score; their published rule: open short at s > +1.25, open long at s < −1.25, close short at s < +0.75, close long at s > −0.50. Portfolio is dollar- and beta-neutral.

**Regime filter:** throttle when (a) cross-sectional average pairwise correlation spikes into its top decile, (b) market volatility percentile > 90th, or (c) the HMM stress state probability > 0.7 (§2.3). Mean-reversion strategies lose most when "everything moves together."

**Asset class & timeframe suitability**

| Works | Fails |
|---|---|
| Liquid large/mid-cap equities within sectors; ETF vs basket; dual-listed/share classes | Hard-to-borrow names (borrow cost/recall), small caps (spread costs) |
| Daily to multi-hour holding periods | Across unrelated sectors (spurious cointegration) |
| Crypto: spot vs perp, or correlated majors (with care) | Around corporate events; in trending regime shifts |

**Upside potential.** High win rate (often 60–70% of round trips), small average gain per trade. Gatev et al. reported meaningful excess returns over 1962–2002 that **declined in later sub-periods**; expect modest single-digit returns at low vol today after costs. Outperforms in range-bound, high-dispersion, liquidity-providing environments.

**Downside & failure modes**
- **Negative skew:** many small wins, occasional large loss when a spread *never* reverts (structural break: acquisition, guidance shock, sector rotation).
- **Correlation breakdown / crowded de-leveraging:** the Aug 2007 "quant quake" (Khandani & Lo) — stat-arb books unwound simultaneously, spreads diverged violently before recovering.
- **Short squeezes** on the short leg; **borrow recalls**.
- **Overnight gap risk** on single names.

**Associated risks**
| Risk | Severity | Mitigation |
|---|---|---|
| Slippage | High (two legs, higher turnover) | Leg-in via limit orders with simultaneous-ish fill logic; legging-risk timeout |
| Overfitting / data snooping | **Very high** (pair selection is a massive search) | FDR control, out-of-sample pair formation, DSR/PBO checks (§2.5) |
| Tail risk | High | Stop at |z|>4, per-pair loss cap, sector caps, stressed-correlation sizing |
| Latency | Low–Medium | Seconds are fine at daily/hourly horizon |
| Short-borrow cost & availability | Medium | Borrow-rate feed; exclude HTB names; include borrow in cost model |
| Survivorship bias in backtest | High | Point-in-time, delisting-inclusive universe |

---

### 1.C Strategy C — Volatility Risk Premium Harvesting with Regime Filtering

**Archetype:** Volatility Risk Premium (short volatility, defined-risk) + Regime Filter.

**Core thesis.** Option-implied variance on equity indices has, on average, exceeded subsequently realized variance (Carr & Wu 2009; Bollerslev, Tauchen & Zhou 2009). Option sellers earn this premium as compensation for bearing crash risk. The premium is real but is **payment for tail risk**, so the design goal is *surviving the tail*, not maximising carry.

**Implementation (ranked by risk; we use the first by default):**
1. **Defined-risk put credit spreads** on European, cash-settled index options (SPX or mini XSP — avoids early assignment and settlement-in-shares risk).
2. Delta-hedged short straddles/strangles (purer VRP exposure, needs active hedging — later milestone, if at all).
3. ❌ **Excluded:** naked short VIX futures / inverse-VIX ETPs. The Feb 2018 event (an inverse-VIX product terminated after a one-day VIX spike >100%) is the canonical example of unbounded short-vol failure.

**Signal logic**

```
Daily, after close:

Implied vol:        IV30_t   = VIX-style 30-day implied vol (or ATM IV from chain)
Forecast realised:  RVf_t    = HAR-RV forecast (Corsi 2009):
                    RV_{t+1} = c + β_d RV_d + β_w RV_w + β_m RV_m   (daily/weekly/monthly RV)
VRP estimate:       VRP_t    = IV30_t − RVf_t                       (vol points)

Term structure:     TS_t     = VIX_t / VIX3M_t        (<1 contango = normal, >1 backwardation = stress)
Vol percentile:     VP_t     = rank of 20d realised vol vs trailing 3y (expanding, no future data)

ENTRY (all required):
    VRP_t > 2 vol points
    TS_t  < 0.95            (contango; backwardation is a well-known stress signal)
    HMM stress probability < 0.5
    no FOMC/CPI/major macro event inside the first 2 trading days of the trade (configurable)
  → sell ~30–45 DTE put spread: short strike ≈ 16–20 delta, long strike ≈ 5–8 delta

EXIT (first hit):
    profit ≥ 50% of credit received
    DTE ≤ 21                (avoid gamma acceleration)
    loss ≥ 2 × credit received
    TS_t > 1.0 for 2 consecutive closes (regime flip → close all, no new entries)
    underlying closes through short strike
```

> **Provenance note:** the VRP *existence* and HAR-RV forecasting are peer-reviewed. The specific exit heuristics (50% profit, 21 DTE, 2× credit stop) are **practitioner conventions**, not peer-reviewed results. They are starting points to be validated, not truths.

**Sizing:** by **stress loss, not volatility**. Size so that the *maximum defined loss* of all open VRP positions ≤ 3% NAV, and a scenario of {underlying −20% gap, IV ×3} costs ≤ 5% NAV portfolio-wide.

**Asset class & timeframe suitability**

| Works | Fails |
|---|---|
| Liquid index options (SPX/XSP/NDX), 30–45 DTE | Single-stock options (jump/earnings risk, wider spreads) |
| Calm-to-moderate vol regimes in contango | Backwardated term structure, rising-vol regimes |
| Accounts with options approval and adequate margin | Small accounts where per-contract fees dominate |

**Upside potential.** Very high win rate (often 75–90% of trades profitable), steady small gains, Sharpe can look excellent **until** a tail event — the sample Sharpe of short-vol strategies is a notoriously poor estimator of risk. Outperforms in calm, slowly grinding-up or range-bound markets with elevated-but-falling IV.

**Downside & failure modes**
- **Volatility spikes:** Feb 2018, Mar 2020, and the Aug 5, 2024 VIX intraday spike — losses arrive in days and can erase many months of premium.
- **Gap risk:** overnight/weekend gaps jump straight through the short strike; stops don't execute at the stop price.
- **Liquidity evaporation:** option spreads widen dramatically exactly when you need to exit.
- **Margin expansion:** broker margin requirements can increase intraday in stress.

**Associated risks**
| Risk | Severity | Mitigation |
|---|---|---|
| Tail risk | **Extreme** | Defined-risk only, stress-loss sizing, 15% risk budget cap, regime filter |
| Slippage | High (wide option spreads) | Limit orders near mid with bounded chase; never market orders on options |
| Overfitting | Medium (few independent tail events in any sample) | Stress tests on historical crisis windows; parameter plateaus |
| Latency | Low | EOD/near-close decisions |
| Model risk (IV surface, greeks) | Medium | Use broker/vendor greeks plus independent Black-Scholes check; alarm on divergence |

---

### 1.D Strategy D — Order-Flow Imbalance & Microstructure (Execution Alpha Overlay)

**Archetype:** Market Microstructure / Order-Flow.

**Honest framing.** As a **standalone** alpha, sub-second order-flow signals are dominated by co-located HFT firms; a retail stack with tens–hundreds of ms of latency will mostly be adversely selected. **Recommended primary use:** an *execution overlay* that decides passive vs aggressive order placement for strategies A–C, measured by implementation shortfall saved (bps). **Optional secondary use:** a small standalone module on crypto venues, where L2 data is free via WebSocket and the engine can run in the venue's cloud region — only after the overlay proves the data and fill models.

**Core thesis.** Short-horizon price changes are approximately linear in **order-flow imbalance (OFI)**, with slope inversely proportional to market depth (Cont, Kukanov & Stoikov 2014). Best-level queue imbalance predicts the direction of the next mid-price move (Gould & Bonart 2016). The **micro-price** is a better short-horizon fair-value estimate than mid (Stoikov 2018).

**Signal logic**

```
Best bid/ask prices P^b, P^a and sizes q^b, q^a at event n:

OFI event contribution (Cont–Kukanov–Stoikov):
  e_n =  1{P^b_n ≥ P^b_{n−1}}·q^b_n − 1{P^b_n ≤ P^b_{n−1}}·q^b_{n−1}
       − 1{P^a_n ≤ P^a_{n−1}}·q^a_n + 1{P^a_n ≥ P^a_{n−1}}·q^a_{n−1}

OFI over window k:      OFI_k = Σ_{n∈k} e_n
Price impact model:     ΔMid_k ≈ β_k · OFI_k / D_k     (D_k = average depth; fitted rolling)

Queue imbalance:        I_t = (q^b − q^a) / (q^b + q^a)  ∈ [−1, 1]
Weighted mid (first-order fair value; Stoikov's micro-price refines it with a
Markov model of imbalance + spread):  WM_t = P^a·(q^b/(q^b+q^a)) + P^b·(q^a/(q^b+q^a))

EXECUTION OVERLAY RULE (per child order, BUY shown; mirror for SELL):
  if I_t > +0.6  or OFI z-score > +2   → price is likely to tick up → cross the spread / peg at ask
  if I_t < −0.3                         → rest passively at bid, improve if spread > 1 tick
  else                                  → peg at bid + (fraction of spread), re-evaluate each Δt
  Always bounded by the parent order's max-chase (bps) and deadline.
```

**Asset class & timeframe suitability**

| Works | Fails |
|---|---|
| Liquid, large-tick instruments where queue dynamics matter (index ETFs, major futures, top crypto pairs) | Small-tick, fragmented markets without consolidated L2 access |
| Horizons of seconds to minutes as an execution timing aid | Standalone HFT alpha from retail latency |
| Crypto venues with full-depth WebSocket feeds | Venues where maker/taker fee tiers exceed the predicted edge |

**Upside potential.** As overlay: typical goal is saving a few bps per trade vs naive marketable orders — compounding meaningfully for higher-turnover strategies (B). As standalone: very high trade count, tiny edge per trade, profitability almost entirely determined by fees and latency.

**Downside & failure modes**
- **Adverse selection:** passive fills happen disproportionately when price is about to move against you.
- **Spoofing/layering** distorts displayed imbalance.
- **Latency drift** (network jitter, GC pauses) silently destroys edge.
- **Data gaps** (dropped WebSocket messages) corrupt book state → wrong signals.

**Associated risks**
| Risk | Severity | Mitigation |
|---|---|---|
| Latency sensitivity | **Extreme** | Overlay only at first; measure tick-to-decision latency continuously |
| Backtest fill realism | **Very high** — queue-position modelling is notoriously optimistic | Conservative fill model: passive fill only when price trades *through* the level; compare to live fill rates |
| Overfitting on tick data | High | Few features, out-of-day validation, stable coefficient checks |
| Fees | High | Fee-tier-aware decision threshold |

---

### 1.E Strategy E (Optional) — Carry / Basis

**Archetype:** Carry. Carry — the return earned if prices stay unchanged — predicts returns across asset classes (Koijen, Moskowitz, Pedersen & Vrugt 2018).

**Concrete candidate (crypto, if selected market):** delta-neutral **perpetual funding / cash-and-carry**: long spot, short perpetual when annualised funding minus costs exceeds a threshold.

```
fund_ann_t = mean(funding rate over last 3 periods) × periods_per_year
ENTRY: fund_ann_t − (fees + expected slippage, annualised over expected hold) > 8%
EXIT:  fund_ann_t < 2%  or  funding negative for 2 consecutive periods
Margin: short-perp leg kept at ≤ 2× effective leverage; auto-top-up from spot collateral
```
**Alternative (futures/FX):** rank instruments by carry (roll yield / rate differential), long-short top vs bottom tercile, vol-scaled.

**Failure modes:** funding flips negative in sell-offs; liquidation of the short leg on a squeeze if margin is thin; **exchange counterparty failure** (FTX, Nov 2022) — the dominant risk. FX carry suffers sharp "carry crashes" during risk-off unwinds.
**Mitigations:** venue diversification and per-venue exposure caps, no idle balances on exchanges beyond working capital, liquidation-distance monitoring.

---

### 1.F Strategy Comparison Matrix

| | A Trend | B Stat Arb | C VRP | D Microstructure | E Carry |
|---|---|---|---|---|---|
| Horizon | Weeks–months | Days | 2–6 weeks | Seconds–minutes | Days–weeks |
| Skew | **+** | − | **− −** | ~0 | − |
| Win rate | 35–45% | 60–70% | 75–90% | 50–55% | 60–75% |
| Turnover | Low | High | Low–Med | Very high | Low |
| Overfit risk | Low | Very high | Medium | High | Low–Med |
| Latency sensitivity | None | Low | Low | Extreme | Low |
| Crisis behaviour | Often gains | Loses | Loses badly | Neutral/fails | Loses |
| Min data needed | Daily OHLC | Daily + borrow + events | Options chains + VIX term | L1/L2 order book | Funding rates + spot/perp |

---

## 2. Essential Components

### 2.1 Dynamic Position Sizing & Portfolio Risk

**Layer 1 — Volatility targeting (per instrument).** Already embedded in each strategy (`N* ∝ τ / σ`). Volatility targeting has historically improved Sharpe ratios and reduced tail outcomes for risk assets (Harvey et al. 2018; Moreira & Muir 2017), largely because volatility clusters.

ATR variant (for instruments with gappy intraday data):
```
ATR_n = EMA_n( max(H−L, |H−C_{t−1}|, |L−C_{t−1}|) )
shares = (risk_per_trade · NAV) / (k · ATR_n)          k ≈ 2–3
```

**Layer 2 — Fractional-Kelly cap.** For a strategy with annualised excess return μ and vol σ, the continuous-time Kelly leverage is `f* = μ/σ²`, which implies a **Kelly-optimal volatility equal to the Sharpe ratio** (`σ_Kelly = SR`). Because SR estimates are noisy and decay, we cap:
```
SR_haircut = 0.5 × backtest_SR            (conservative decay/overfit haircut)
τ_strategy ≤ 0.25 × SR_haircut            (quarter-Kelly on haircut SR)
τ_strategy ≤ τ_configured                 (user-chosen hard ceiling)
```
Example: backtest SR 1.0 → haircut 0.5 → quarter-Kelly vol cap 12.5%. Over-betting relative to Kelly *reduces* long-run growth while increasing drawdowns — that asymmetry is why we stay well below it.

**Layer 3 — Cross-strategy correlation & portfolio vol control.**
```
Σ_t = Ledoit–Wolf-shrunk EWMA covariance of strategy (and instrument) returns
σ_p = √( wᵀ Σ_t w )                        (current portfolio vol)
σ_p_stress = √( wᵀ Σ_stress w )            (Σ_stress: correlations pushed toward crisis values,
                                            e.g. max of current and 2008/2020 window estimates)

If σ_p > 1.2 · τ_portfolio  OR  σ_p_stress > 1.5 · τ_portfolio:
    scale all target positions by τ_portfolio / max(σ_p, σ_p_stress/1.25)
If rolling 60d correlation between any two strategy sleeves > 0.6:
    combined risk budget of the pair reduced by 30% until it falls back below 0.5
```

**Layer 4 — Concentration limits (hard, enforced in Python AND Node):**

| Limit | Default (configurable) |
|---|---|
| Max gross exposure | 2.0× NAV (futures notional counted at notional) |
| Max net exposure | 1.0× NAV |
| Max per-symbol gross | 20% NAV |
| Max per-sector / correlated cluster | 35% NAV |
| Max per-venue balance (crypto) | 25% NAV |
| Max position as % of ADV | 1% |
| Max VRP defined loss | 3% NAV |

### 2.2 Hard Risk Guardrails & Kill-Switches

**Pre-trade checks (Node gateway, independent of Python — every order):**

| Check | Rule | Action on breach |
|---|---|---|
| Fat-finger quantity | qty ≤ max_qty[symbol] and ≤ 1% ADV | Reject + alert |
| Fat-finger notional | notional ≤ max_order_notional (e.g., 5% NAV) | Reject + alert |
| Price collar | limit price within ±X bps of NBBO/last (X per asset class) | Reject |
| Position-after-fill | resulting position within per-symbol/sector limits | Reject |
| Order rate | ≤ N orders/min per strategy and globally | Throttle, then halt strategy |
| Duplicate | same `client_order_id` already seen | Return existing order (idempotent) |
| Symbol whitelist | symbol ∈ tradable universe | Reject |
| Halt flag | global or strategy HALT set | Reject everything except risk-reducing |
| Session | market open / not in auction-only window (unless allowed) | Reject or queue |

**Circuit breakers (Python risk engine monitors; Node enforces the flag):**

| Breaker | Trigger (default) | Action | Re-arm |
|---|---|---|---|
| Daily soft | Daily PnL (realised + MTM) ≤ −2% NAV | No new risk; cancel working entry orders | Next session auto |
| Daily hard | ≤ −3% NAV | **Flatten all & halt** | Manual, operator + reason |
| Weekly | ≤ −6% NAV | Halt; manual review | Manual |
| Strategy DD | Strategy drawdown > 99th pct of its validated DD distribution | Disable that strategy | Manual after review |
| Live-vs-backtest drift | Rolling 60d live SR < (expected − 2 SE) | Halve allocation; flag for review | Manual |
| Reconciliation | Internal vs broker position mismatch | Halt affected symbol; full halt if > 1 symbol | Auto when reconciled |
| Data staleness | Last tick age > threshold per symbol | Freeze strategies using that symbol | Auto when fresh |

**Heartbeat monitoring.**
- Python engine writes `hb:engine` every 1 s (Redis key with 5 s TTL) including loop lag and last processed event id.
- Node watchdog: if `hb:engine` missing > 5 s → set `HALT_NEW`, cancel all working orders (positions kept — configurable to flatten). If missing > 60 s during market hours → page operator.
- Market data heartbeat per feed; broker connection heartbeat; DB write latency.
- Dashboard shows a live "freshness" strip for every component; **any red ⇒ trading visibly blocked.**
- Clock sync: chrony/NTP; alert if skew vs broker server time > 250 ms.

**The kill-switch — layered, each layer independent of the ones above it:**

| Layer | Mechanism | Depends on |
|---|---|---|
| L1 | React "**FLATTEN ALL & HALT**" button → `POST /api/v1/kill` (confirm dialog + TOTP re-auth) | Dashboard, Node |
| L2 | Physical button (USB macro pad / Stream Deck) or CLI `halt` → local-only authenticated endpoint on Node | Node only |
| L3 | **Independent "reaper" script** with its *own* trade-only API key that talks *directly* to the broker: cancel-all + close-all. Bypasses Node, Python and Redis entirely. | Broker API only |
| L4 | Broker-native dead-man / cancel-on-disconnect where offered (e.g., some crypto venues support "cancel all after N seconds" or cancel-on-disconnect); gateway refreshes it continuously | Broker |
| L5 | Runbook: log in to broker web/mobile UI, close positions, **revoke API keys** | Human |

**Kill sequence (L1/L2), executed by Node without consulting Python:**
1. Set `HALT=ALL` in memory **and** Redis (persisted), reject all new non-reducing orders instantly.
2. Cancel all working orders (bulk cancel endpoint where available; parallel per-order cancels otherwise, priority over everything in the rate limiter).
3. Wait for cancel acks (timeout 5 s → retry → escalate alert).
4. Flatten: marketable limit orders with wide collar (or market orders where the venue supports them safely); options closed as spreads.
5. Verify flat via broker position query; publish `KILL_COMPLETE` with residual positions (if any) and page operator.
6. System stays halted until manual re-arm with a written reason (logged immutably).

### 2.3 Regime Detection

Three complementary detectors, all computed **strictly causally** (only data up to t):

**(a) Volatility percentile.** `VP_t` = percentile of 20-day realised vol within trailing 3–5 years (expanding window early on). Buckets: calm (<40th), normal (40–80th), elevated (80–95th), extreme (>95th).

**(b) Trend breadth.** `B_t` = fraction of universe instruments with positive combined trend forecast, or % of equities above 200-day MA. Low breadth with falling index ⇒ broad risk-off.

**(c) Hidden Markov Model.** 2–3 state Gaussian HMM (Hamilton 1989; Ang & Bekaert 2002) on features `[daily index return, log realised vol, VIX/VIX3M]`.
- Fit on the training window only; re-fit walk-forward (e.g., quarterly).
- **Use forward-filtered probabilities `p(s_t | y_1..t)` only.** Smoothed probabilities or full-sample Viterbi paths use future data — a classic, silent look-ahead bug.
- Resolve label switching by ordering states by variance after each fit.
- Hysteresis: switch regime only if the new state has p > 0.7 for 3 consecutive days.

**Throttle matrix** (multipliers on each strategy's risk budget; values themselves must be validated out-of-sample — they're another overfitting surface):

| Regime | A Trend | B Stat Arb | C VRP | E Carry |
|---|---|---|---|---|
| Calm, contango | 1.0 | 1.0 | 1.0 | 1.0 |
| Elevated vol | 1.0 (vol scaling handles it) | 0.5 | 0.5, no new entries if TS>0.95 | 0.5 |
| Stress (HMM stress p>0.7, TS>1, VP>95th) | 1.0 | 0.25 new / hold existing w/ stops | **0 new; close or hedge** | 0.25 |

### 2.4 Execution & Market Microstructure

**Order-intent model.** Python emits *parent orders* (target delta + execution algo + urgency + max chase + deadline). Python's execution module breaks them into *child commands* (`NEW`, `REPLACE`, `CANCEL`) sent to Node. This keeps the chasing algorithm in one language so the **backtester simulates the same logic** used live.

**Idempotent order state machine (Node OMS):**

```mermaid
stateDiagram-v2
    [*] --> PENDING_NEW: command received (client_order_id)
    PENDING_NEW --> REJECTED: risk gate / broker reject
    PENDING_NEW --> ACKED: broker ack
    PENDING_NEW --> UNKNOWN: timeout, no ack
    UNKNOWN --> ACKED: reconcile finds order
    UNKNOWN --> REJECTED: reconcile finds nothing (safe to retry with SAME id)
    ACKED --> PARTIALLY_FILLED: fill
    PARTIALLY_FILLED --> PARTIALLY_FILLED: fill
    PARTIALLY_FILLED --> FILLED: remaining = 0
    ACKED --> FILLED: full fill
    ACKED --> PENDING_REPLACE: replace sent
    PARTIALLY_FILLED --> PENDING_REPLACE: replace sent
    PENDING_REPLACE --> ACKED: replace ack
    PENDING_REPLACE --> PARTIALLY_FILLED: fill raced replace
    ACKED --> PENDING_CANCEL: cancel sent
    PARTIALLY_FILLED --> PENDING_CANCEL: cancel sent
    PENDING_CANCEL --> CANCELED: cancel ack
    PENDING_CANCEL --> FILLED: fill raced cancel
    ACKED --> EXPIRED: TIF end
    FILLED --> [*]
    CANCELED --> [*]
    REJECTED --> [*]
    EXPIRED --> [*]
```

- **Deterministic `client_order_id`** = `hash(strategy_id, decision_id, leg, child_seq)` — retries reuse the same id, so the broker (or our OMS) de-duplicates. Never generate a fresh id on retry.
- Transitions are validated against the table above; an illegal transition raises a `STATE_ANOMALY` risk event and halts the symbol.
- Every transition is appended to `order_events` (immutable) *before* acknowledging the message.
- Fills are keyed by broker `execution_id` — duplicate fill messages are ignored.

**Smart limit-order chasing (default algo for A, B, C):**
```
Start:  BUY → limit at bid + α·spread (α=0 passive … 0.5 mid), overlay D may adjust α
Every Δt (e.g., 5–15 s) not filled:
    reprice toward the touch by one step, bounded by:
        |limit − arrival_mid| ≤ max_chase_bps
        elapsed ≤ deadline
At deadline:  urgency=HIGH → cross with marketable limit (collar applies)
              urgency=LOW  → cancel; re-evaluate next cycle
Never: market orders on options or illiquid symbols. Marketable limits with collars instead.
```

**Partial-fill reconciliation.** Python tracks `filled_qty` per parent; residuals below minimum lot are dropped; on any `UNKNOWN`/disconnect, parent orders freeze until the reconciler confirms the true filled quantity. Positions are derived from fills, then **compared to broker positions every N seconds and on every reconnect**.

**WebSocket disconnect recovery.**
1. Detect: missed heartbeat/ping, sequence gap, or socket close.
2. Immediately mark connection `DEGRADED` → `HALT_NEW` for that broker.
3. Reconnect with exponential backoff + full jitter (cap 30 s); re-authenticate; re-subscribe.
4. Order books: discard local book, rebuild from snapshot + buffered deltas (validate sequence continuity).
5. **REST reconcile** open orders, fills since `last_seen_exec_time − 60 s`, and positions.
6. Only after reconcile passes: clear `HALT_NEW`. Log the whole episode with durations.

**Broker rate-limit handling.** Token bucket per (broker, endpoint class) configured from broker docs, with **priority queues: kill/cancel > risk-reducing > replace > new**. On HTTP 429 / rate errors: honour `Retry-After`, shrink bucket by 50% for 60 s, alert if sustained.

**Transaction-cost analysis (TCA).** For each parent: arrival price, VWAP during execution, implementation shortfall (Perold 1988) split into delay, spread, impact, and opportunity cost. Feeds back into the backtest cost model calibration.

### 2.5 Realistic Backtesting & Validation Pipeline

**Engine design.**
- **Event-driven core** with a simulated clock; events processed in strict `(timestamp, sequence)` order. No wall-clock, no network, seeded RNG ⇒ deterministic.
- **Point-in-time data access:** strategies receive a `PointInTimeView` that raises if code requests data with `ts > now`. Bars are labelled by **bar close time**; a signal computed on bar `t`'s close can only execute at bar `t+1` (open or VWAP, configurable).
- A vectorised fast path is permitted for research sweeps, but **promotion requires the event-driven run of the identical strategy class.**
- **Run manifest** stored with every backtest: git SHA, config hash, data snapshot hash, seed, library versions, cost-model version.

**Cost model (all components on by default):**
```
cost = commission(qty, venue fee schedule)
     + half_spread · |qty| · P                       (from historical quotes or spread model)
     + impact: Y · σ_daily · √(|qty| / ADV) · |qty| · P     (square-root law; Y≈0.5–1, calibrated by TCA)
     + borrow fees (shorts), financing/funding, exchange & regulatory fees
     + options: fill at mid ± k·half_spread (k≈0.5–1), per-contract fees
Stress test: every strategy must remain viable at 2× costs.
```

**Data integrity rules:** survivorship-bias-free, delisting-inclusive universes; point-in-time index membership; corporate-action adjusted for signals but **actual traded prices for fills**; futures continuous contracts back-adjusted for signals, actual contracts traded with explicit roll schedule; everything stored in UTC with exchange calendars.

**Validation protocol (promotion gates):**

| Stage | Method | Gate |
|---|---|---|
| 1. Hypothesis | Written thesis + expected sign *before* testing | Documented in `research/hypotheses/` |
| 2. In-sample | Fit on training period only | Logged trial count (for DSR) |
| 3. Purged K-fold CV | Purge training samples whose label horizon overlaps test fold; embargo ~1–2% of samples after each test fold (López de Prado 2018). Use CPCV for a distribution of OOS paths | OOS SR distribution median > 0 with acceptable dispersion |
| 4. Walk-forward | Rolling or anchored re-fit, e.g., 3y train / 6m test, stepping 6m | Aggregate OOS SR ≥ 50% of IS SR |
| 5. Overfitting statistics | **Deflated Sharpe Ratio** (Bailey & López de Prado 2014) accounting for number of trials; **Probability of Backtest Overfitting** via CSCV (Bailey et al. 2017); t-stat ≥ 3 for genuinely new signals (Harvey, Liu & Zhu 2016) | DSR > 0.95; PBO < 0.2 |
| 6. Robustness | Parameter neighbourhood ±20% retains ≥ 70% of SR (plateau, not peak); 2× cost stress; sub-period stability; crisis-window replay (2008, 2018, 2020, 2022) | All pass |
| 7. Paper trading | ≥ 4–8 weeks (strategy-dependent), same code, live data, simulated or broker-paper fills | Signal parity 100%; fill/cost tracking within tolerance |
| 8. Live canary | Minimum capital, 1–3 months | Live metrics inside backtest confidence bands |

**Paper-to-live parity (the key engineering guarantee):**
- Strategy, portfolio, risk, and execution-algo code are the same Python package in all modes. Only three adapters swap: `Clock` (sim vs real), `DataFeed` (replay vs live stream), `Broker` (SimBroker vs Node gateway via Redis).
- **Shadow backtest:** every night, replay the day's recorded live market data through the backtester with the day's starting state. Signals and target positions must match **exactly**; fills/costs must match within tolerance. Any signal mismatch is a P1 bug.
- Shared **contract fixtures** (`contracts/scenarios/*.json`) — e.g., "partial fill then cancel race" — run against both the Python SimBroker and the Node OMS in CI so the simulator's behaviour can't drift from the real OMS.

### 2.6 Observability & Auditability

**Immutable logs.**
- `decision_log`: for every strategy evaluation — inputs digest (data snapshot ids), features, raw/combined forecasts, regime state, risk adjustments, target position, resulting parent orders, and code version. Enough to **replay and explain any trade**.
- `order_events`, `fills`, `risk_events`, `kill_switch_events`, `config_changes`: append-only (DB-level `REVOKE UPDATE, DELETE`, plus a trigger that raises on modification) with a **hash chain** (`row_hash = H(prev_hash ‖ row)`) for tamper evidence. Nightly export of the chain head to a separate location.
- Structured JSON logs: `structlog` (Python), `pino` (Node), correlated by `trace_id = decision_id`.

**Real-time PnL attribution.**
- By strategy × instrument × day; decomposed into **signal PnL** (at arrival/decision prices), **execution cost** (vs arrival), **fees**, **financing/funding/borrow**.
- Live vs expected: rolling realised vol vs target, rolling SR vs backtest band, turnover vs expected.

**Latency telemetry (histograms, p50/p95/p99):** market-data receive → strategy decision; decision → Redis publish; Redis → Node; Node → broker send; broker ack; ack → fill; event-loop lag (Node) and loop lag (Python asyncio).

**Stack:** OpenTelemetry traces + Prometheus metrics + Grafana dashboards (ops); the React dashboard focuses on trading control and PnL.

**Alerting** (Telegram bot / Discord webhook / generic webhook; dedup + rate-limited):

| Severity | Examples | Channel |
|---|---|---|
| P1 — page | Kill-switch fired, hard circuit breaker, reconciliation mismatch, heartbeat loss in market hours, residual position after flatten | Telegram + Discord + repeat until ack |
| P2 — urgent | Soft breaker, WS degraded > 60 s, rate-limit sustained, strategy disabled | Telegram |
| P3 — info | Daily PnL summary, fills digest, nightly parity report | Discord |

---

## 3. System Architecture

### 3.1 Component Overview

```mermaid
flowchart LR
    subgraph EXT[External]
        BRK[(Broker / Exchange APIs<br/>REST + WebSocket)]
        VND[(Market data vendors)]
    end

    subgraph PY[Python Quant Engine]
        ING[Ingestor<br/>historical + vendor data]
        ENG[Strategy Runtime<br/>strategies · regime · portfolio · risk · exec algos]
        BT[Backtester / Validation<br/>same strategy code]
    end

    subgraph RD[Redis 7 — Streams]
        S1[[md.*]]
        S2[[cmd.orders]]
        S3[[evt.orders / evt.account]]
        S4[[ctl.system / hb.*]]
    end

    subgraph ND[Node.js Gateway - TypeScript]
        ADP[Broker adapters]
        OMS[OMS state machine<br/>+ reconciler]
        RG[Hard risk gate<br/>+ rate limiter]
        KS[Kill-switch + watchdog]
        API[REST + WS API<br/>auth, RBAC]
    end

    subgraph UI[React Dashboard]
        DASH[PnL · positions · risk · health<br/>FLATTEN ALL & HALT]
    end

    DB[(PostgreSQL 16 + TimescaleDB<br/>bars · ledger · decisions)]
    VAULT[(Secrets vault)]
    REAPER[Independent reaper script<br/>own API key]

    VND --> ING --> DB
    BRK <--> ADP
    ADP --> S1 --> ENG
    ENG --> S2 --> RG --> OMS --> ADP
    OMS --> S3 --> ENG
    ENG --> S4
    KS --> S4
    KS --> OMS
    OMS --> DB
    ENG --> DB
    BT --> DB
    API <--> DASH
    API --> KS
    VAULT -.keys.-> ADP
    REAPER -.direct.-> BRK
```

**Responsibility split**

| Concern | Owner | Why |
|---|---|---|
| Signals, regime, sizing, portfolio risk, execution algorithms | Python | Single implementation shared with backtester (parity) |
| Broker connectivity, order state machine, reconciliation, rate limits | Node | Event-loop I/O strength; one place holds broker credentials |
| Hard pre-trade limits, halt flags, kill-switch, heartbeat watchdog | Node | Independent veto that doesn't trust Python |
| Historical/vendor data ingestion | Python | Best vendor SDK & data-tooling support |
| UI, operator actions | React via Node API | Zero secrets in frontend |

### 3.2 Inter-Service Communication

**Choice: Redis Streams** (not Pub/Sub) for everything that matters.
- Streams are persistent, ordered, replayable, and support consumer groups with explicit acks (`XREADGROUP` / `XACK`) and pending-entry recovery (`XAUTOCLAIM`). Pub/Sub is fire-and-forget — a consumer that blinks loses messages, which is unacceptable for orders and fills.
- Pub/Sub used only for ephemeral UI fan-out (e.g., tick prices to dashboard).
- Delivery is **at-least-once** ⇒ every consumer is idempotent (dedupe on `event_id` / `client_order_id` / `execution_id`).
- Considered alternatives: gRPC (tight coupling, no replay); NATS JetStream or Kafka (excellent, but more operational weight than needed at this scale). Revisit if throughput or multi-host fan-out demands it.

**Streams & contracts**

| Stream | Producer → Consumer | Payload (schema in `contracts/`) |
|---|---|---|
| `md.bar.{tf}` / `md.quote` / `md.book` | Node adapters → Python | Normalised bars, top-of-book, book deltas with sequence numbers |
| `cmd.orders` | Python → Node | `OrderCommand {cmd_id, client_order_id, type: NEW/REPLACE/CANCEL, symbol, side, qty, limit, tif, strategy_id, decision_id, reduce_only}` |
| `evt.orders` | Node → Python, DB writer | `OrderEvent {event_id, client_order_id, broker_order_id, state, filled_qty, avg_px, exec_id?, ts_broker, ts_recv}` |
| `evt.account` | Node → Python | Positions, balances, margin snapshots |
| `evt.risk` | Python & Node → all | Breaker trips, anomalies, reconciliation results |
| `ctl.system` | Node (operator/kill) → all | `HALT_NEW`, `HALT_ALL`, `RESUME`, `STRATEGY_ENABLE/DISABLE` |
| `hb.{service}` | each → watchdog | Heartbeats with loop lag & last event id |

**Schema management:** JSON Schema files in `contracts/` are the single source of truth; generate Pydantic v2 models (Python) and TypeScript types + Zod validators (Node). Every message carries `schema_version`. CI fails if generated code is stale.

**Dashboard transport:** React ↔ Node via HTTPS REST (commands) and WebSocket (live updates). The browser never talks to Redis, the DB, or brokers.

### 3.3 Repository Structure (monorepo)

```
algo-trading/
├── ARCHITECTURE_AND_STRATEGIES.md
├── contracts/                     # Single source of truth for messages
│   ├── schemas/*.json             # OrderCommand, OrderEvent, Bar, RiskEvent, ...
│   ├── scenarios/*.json           # OMS conformance scenarios (run vs SimBroker AND Node OMS)
│   └── codegen/                   # → engine/src/quant/contracts, gateway/src/contracts
├── engine/                        # Python 3.12
│   ├── pyproject.toml             # uv-managed; numpy, polars, statsmodels, scikit-learn,
│   │                              # hmmlearn, arch, pydantic, redis, asyncpg, structlog
│   ├── src/quant/
│   │   ├── core/                  # Clock, events, Context, PointInTimeView, typed ids, Money/Decimal
│   │   ├── data/                  # loaders, calendars, corporate actions, futures rolls, ingest
│   │   ├── features/              # vol estimators, EWMAC, OU fit, HAR-RV, OFI
│   │   ├── strategies/
│   │   │   ├── base.py            # Strategy interface: on_bar(ctx) -> Forecasts
│   │   │   ├── trend/  stat_arb/  vrp/  microstructure/  carry/
│   │   ├── regime/                # vol percentile, breadth, HMM (forward-filter only)
│   │   ├── portfolio/             # sizing, covariance (Ledoit–Wolf), allocator, buffering
│   │   ├── risk/                  # limits, breakers, stress scenarios
│   │   ├── execution/             # parent orders, chasing algo, cost models, SimBroker
│   │   ├── backtest/              # event engine, walk-forward, purged CV, CPCV, DSR, PBO, reports
│   │   ├── runtime/               # paper/live runner, Redis bus adapter, heartbeat
│   │   └── contracts/             # generated
│   └── tests/                     # unit, property (hypothesis), golden, look-ahead tests
├── gateway/                       # Node 24 LTS, TypeScript, Fastify
│   ├── src/
│   │   ├── adapters/              # one folder per broker: rest, ws, mapping, rate limits
│   │   ├── oms/                   # state machine, idempotency store, reconciler
│   │   ├── risk/                  # hard pre-trade gate, halt flags
│   │   ├── killswitch/            # kill sequence, watchdog
│   │   ├── api/                   # REST + WS for dashboard, auth, RBAC
│   │   ├── persistence/           # ledger writer (append-only)
│   │   ├── telemetry/             # pino, prom-client, OpenTelemetry
│   │   └── contracts/             # generated
│   └── test/                      # vitest; conformance scenarios; chaos tests
├── dashboard/                     # React + Vite + TypeScript
│   └── src/  (pages: Overview, Strategies, Positions, Orders, Risk, Health, Audit; KillSwitch component)
├── ops/
│   ├── reaper/                    # independent flatten script (own key, minimal deps)
│   ├── runbooks/                  # kill, reconnect, reconciliation mismatch, broker outage
│   └── alerts/                    # Telegram/Discord routing
├── infra/
│   ├── docker-compose.yml         # postgres+timescale, redis, engine, gateway, dashboard, grafana
│   ├── migrations/                # SQL migrations (versioned)
│   └── grafana/
├── research/                      # notebooks (read-only access to prod data), hypothesis log
└── .github/workflows/             # lint, type-check, tests, codegen-drift, parity checks
```

### 3.4 Database Schema (PostgreSQL 16 + TimescaleDB)

Money/quantity columns use `NUMERIC`, never floating point. All timestamps `TIMESTAMPTZ` in UTC.

```sql
-- ── Reference data ───────────────────────────────────────────────
CREATE TABLE instruments (
  instrument_id   BIGSERIAL PRIMARY KEY,
  symbol          TEXT NOT NULL,
  venue           TEXT NOT NULL,
  asset_class     TEXT NOT NULL,             -- equity, etf, future, option, crypto_spot, crypto_perp
  currency        TEXT NOT NULL,
  multiplier      NUMERIC NOT NULL DEFAULT 1,
  tick_size       NUMERIC NOT NULL,
  lot_size        NUMERIC NOT NULL,
  sector          TEXT,
  expiry          DATE,                      -- futures/options
  strike          NUMERIC, option_right CHAR(1),
  underlying_id   BIGINT REFERENCES instruments,
  valid_from      TIMESTAMPTZ NOT NULL,      -- point-in-time validity
  valid_to        TIMESTAMPTZ,
  UNIQUE (symbol, venue, valid_from)
);

-- ── Market data (hypertables) ────────────────────────────────────
CREATE TABLE bars (
  instrument_id BIGINT NOT NULL REFERENCES instruments,
  timeframe     TEXT   NOT NULL,             -- '1m','1h','1d'
  ts            TIMESTAMPTZ NOT NULL,        -- bar CLOSE time
  open NUMERIC, high NUMERIC, low NUMERIC, close NUMERIC,
  volume NUMERIC, vwap NUMERIC,
  source        TEXT NOT NULL,
  snapshot_id   BIGINT NOT NULL,             -- data snapshot for reproducibility
  PRIMARY KEY (instrument_id, timeframe, ts, source)
);
SELECT create_hypertable('bars', 'ts', chunk_time_interval => INTERVAL '30 days');
-- compression policy on chunks older than 7 days

CREATE TABLE quotes (                         -- top-of-book, optional
  instrument_id BIGINT NOT NULL, ts TIMESTAMPTZ NOT NULL,
  bid NUMERIC, bid_size NUMERIC, ask NUMERIC, ask_size NUMERIC, seq BIGINT
);
SELECT create_hypertable('quotes', 'ts', chunk_time_interval => INTERVAL '1 day');

CREATE TABLE corporate_actions (instrument_id BIGINT, ex_date DATE, action TEXT, ratio NUMERIC, cash NUMERIC);
CREATE TABLE data_snapshots   (snapshot_id BIGSERIAL PRIMARY KEY, created_at TIMESTAMPTZ, content_hash TEXT, description TEXT);

-- ── Decision & order ledger (append-only, hash-chained) ─────────
CREATE TABLE decisions (
  decision_id    UUID PRIMARY KEY,
  ts             TIMESTAMPTZ NOT NULL,
  mode           TEXT NOT NULL,              -- backtest | paper | live
  strategy_id    TEXT NOT NULL,
  code_version   TEXT NOT NULL,              -- git sha
  config_hash    TEXT NOT NULL,
  inputs_digest  TEXT NOT NULL,
  regime         JSONB,
  forecasts      JSONB NOT NULL,
  target_position JSONB NOT NULL,
  risk_adjustments JSONB,
  prev_hash      TEXT, row_hash TEXT NOT NULL
);

CREATE TABLE orders (                         -- one row per order; current state is derived
  client_order_id TEXT PRIMARY KEY,           -- deterministic
  broker_order_id TEXT,
  decision_id     UUID REFERENCES decisions,
  parent_id       TEXT,
  strategy_id     TEXT NOT NULL,
  instrument_id   BIGINT NOT NULL REFERENCES instruments,
  side            TEXT NOT NULL CHECK (side IN ('BUY','SELL')),
  qty             NUMERIC NOT NULL CHECK (qty > 0),
  order_type      TEXT NOT NULL, limit_px NUMERIC, tif TEXT NOT NULL,
  reduce_only     BOOLEAN NOT NULL DEFAULT false,
  created_at      TIMESTAMPTZ NOT NULL
);

CREATE TABLE order_events (                   -- immutable state transitions
  event_id        UUID PRIMARY KEY,
  client_order_id TEXT NOT NULL REFERENCES orders,
  seq             INT  NOT NULL,              -- per-order monotonic
  from_state      TEXT, to_state TEXT NOT NULL,
  filled_qty      NUMERIC NOT NULL, avg_px NUMERIC,
  reason          TEXT,
  ts_broker       TIMESTAMPTZ, ts_recv TIMESTAMPTZ NOT NULL,
  raw             JSONB,                      -- broker payload, for forensics
  prev_hash TEXT, row_hash TEXT NOT NULL,
  UNIQUE (client_order_id, seq)
);

CREATE TABLE fills (
  exec_id         TEXT PRIMARY KEY,           -- broker execution id ⇒ dedupe
  client_order_id TEXT NOT NULL REFERENCES orders,
  qty NUMERIC NOT NULL, px NUMERIC NOT NULL,
  fee NUMERIC NOT NULL, fee_ccy TEXT NOT NULL, liquidity TEXT,  -- maker/taker
  ts  TIMESTAMPTZ NOT NULL,
  prev_hash TEXT, row_hash TEXT NOT NULL
);

CREATE TABLE position_snapshots (            -- internal vs broker, for reconciliation
  ts TIMESTAMPTZ NOT NULL, instrument_id BIGINT NOT NULL, strategy_id TEXT,
  internal_qty NUMERIC NOT NULL, broker_qty NUMERIC, avg_cost NUMERIC,
  reconciled BOOLEAN NOT NULL
);
SELECT create_hypertable('position_snapshots', 'ts');

CREATE TABLE pnl_attribution (
  ts TIMESTAMPTZ NOT NULL, strategy_id TEXT NOT NULL, instrument_id BIGINT NOT NULL,
  signal_pnl NUMERIC, execution_cost NUMERIC, fees NUMERIC, financing NUMERIC, total NUMERIC
);
SELECT create_hypertable('pnl_attribution', 'ts');

CREATE TABLE risk_events     (event_id UUID PRIMARY KEY, ts TIMESTAMPTZ, kind TEXT, severity TEXT, detail JSONB, prev_hash TEXT, row_hash TEXT);
CREATE TABLE control_events  (event_id UUID PRIMARY KEY, ts TIMESTAMPTZ, actor TEXT, action TEXT, reason TEXT, prev_hash TEXT, row_hash TEXT);
CREATE TABLE backtest_runs   (run_id UUID PRIMARY KEY, git_sha TEXT, config_hash TEXT, snapshot_id BIGINT, seed BIGINT, metrics JSONB, trials_count INT, created_at TIMESTAMPTZ);

-- ── Immutability enforcement ─────────────────────────────────────
REVOKE UPDATE, DELETE ON decisions, order_events, fills, risk_events, control_events FROM app_writer;
-- plus BEFORE UPDATE OR DELETE trigger raising an exception on these tables
```

Separate DB roles: `app_writer` (INSERT only on ledger tables), `app_reader` (dashboard/research), `migrator` (DDL). Research notebooks get read-only access.

### 3.5 Security Architecture

| Area | Control |
|---|---|
| **Broker API keys** | Stored in a secrets manager (HashiCorp Vault / cloud KMS-backed secret store; minimum viable: `sops` + `age`-encrypted file decrypted at boot into memory only). Never in `.env` committed files, never in logs (redaction in pino/structlog). |
| **Key scoping** | **Trade-only, withdrawal-disabled** keys. Separate keys per environment (paper/live) and a separate key for the reaper. |
| **IP whitelisting** | Broker/exchange keys restricted to the server's static egress IP. |
| **Who holds keys** | Only Node gateway (and the reaper). Python never holds broker trading keys. Frontend holds **zero** secrets. |
| **Network** | Dashboard and API reachable only over a private network (Tailscale/WireGuard) — not exposed to the public internet. Redis and Postgres bound to private interfaces with auth + TLS. |
| **Operator auth** | OIDC or local accounts with mandatory TOTP; short-lived sessions in `httpOnly`, `Secure`, `SameSite=Strict` cookies; CSRF tokens on state-changing routes. Roles: `viewer`, `operator` (halt/resume), `admin` (config). |
| **Dangerous actions** | Kill, resume, strategy enable, limit changes ⇒ re-auth with TOTP + typed reason; logged to `control_events`. Resume after hard breaker requires `admin`. |
| **Config changes** | Risk limits live in versioned config files; changes via PR + review; runtime only allows *tightening* without restart. |
| **Supply chain** | Lockfiles (`uv.lock`, `package-lock.json`), Dependabot/Renovate, `pip-audit` / `npm audit` in CI, pinned base images. |
| **Host** | Production runs on a Linux VPS/cloud VM (not a laptop, not a cloud-synced folder): automatic security updates, SSH keys only, firewall default-deny, disk encryption, off-host backups of the ledger. |

---

## 4. Phased Implementation Roadmap

Each milestone ends with **objective, automated exit criteria**. No milestone touches real capital until Milestone 5.

### Milestone 1 — Deterministic Backtester & Data Foundation
**Build:** `contracts/` (initial schemas), `engine/core` (clock, events, PointInTimeView, Decimal money), `engine/data` (bar loader, calendars, adjustments, snapshot hashing), cost model v1, event-driven backtest engine, metrics/report (SR, Sortino, max DD, turnover, cost drag), **Strategy A (trend)** on a daily universe, Postgres/Timescale via docker-compose with migrations for reference + bars + backtest_runs.
**Exit criteria:**
- Golden test: same manifest ⇒ byte-identical results across two runs and two machines.
- **Look-ahead test:** shifting future data (e.g., randomising all bars after t) does not change any decision at or before t.
- Hand-computed fixture tests for EWMA vol, EWMAC, forecast scaling, position sizing, buffering.
- Cost model unit tests; trend backtest reproduces qualitative literature behaviour (positive skew, crisis-period gains) on a diversified universe.

### Milestone 2 — Portfolio, Risk Engine & Validation Pipeline
**Build:** portfolio allocator (risk budgets, IDM, Ledoit–Wolf covariance, stressed-correlation scaling), fractional-Kelly caps, concentration limits, circuit breakers (simulated), regime module (vol percentile, breadth, forward-filtered HMM), **Strategy B (stat arb)**, validation suite: walk-forward, purged K-fold + embargo, CPCV, DSR, PBO, parameter-plateau scans, crisis replays, trial-count logging.
**Exit criteria:**
- Property-based tests: no combination of signals can produce an order violating any limit.
- HMM look-ahead test: regime at t is unchanged when data after t is removed.
- Each strategy has a promotion report with all §2.5 gates evaluated (pass/fail recorded honestly — failing strategies are dropped, not tuned until they pass).

### Milestone 3 — Risk-Guarded Paper Trading (Python ↔ Redis ↔ Node)
**Build:** Redis Streams bus adapters; Node gateway: one broker adapter (paper account), OMS state machine, idempotency store, reconciler, hard risk gate, rate limiter, heartbeat watchdog, ledger writer; Python runtime in `paper` mode with the **unchanged** strategy code; nightly shadow-backtest parity job; OMS conformance scenarios running against SimBroker and Node OMS in CI.
**Exit criteria:**
- 2+ weeks continuous paper trading with zero unreconciled position mismatches.
- Nightly parity: signals/targets 100% identical to shadow backtest.
- Chaos tests pass: kill Python mid-order, drop broker WS, duplicate every Redis message, delay acks, simulate 429s — system ends in a consistent, reconciled state each time with no duplicate orders.

### Milestone 4 — Dashboard, Kill-Switch & Observability
**Build:** React dashboard (overview, strategies, positions, orders, risk, health, audit log); auth + TOTP + RBAC; kill-switch L1–L3 (UI, local physical/CLI endpoint, independent reaper) and L4 where the broker supports it; runbooks; PnL attribution; latency telemetry; Prometheus/Grafana; Telegram/Discord alerting; hash-chain verification job.
**Exit criteria:**
- **Kill drill:** in paper, from button press to broker-confirmed flat within a defined SLA (target < 10 s for liquid instruments), verified by automated test; reaper flattens with gateway and engine both stopped.
- Every P1 alert path tested end-to-end.
- Any trade on the dashboard can be traced to its decision record and replayed.

### Milestone 5 — Controlled Live Deployment & Remaining Strategies
**Build:** production hardening (VPS, secrets manager, IP whitelisting, backups), live broker adapter with trade-only key, **canary go-live** with Strategy A (then B) at minimum size; Strategy C (VRP) and D (execution overlay) through M1–M4 gates in paper first; capital ramp policy.
**Capital ramp (example):** canary (smallest size the broker allows / a small, loss-tolerable fraction of intended capital) for ≥ 1 month → 25% → 50% → 100%, each step requiring live metrics within backtest confidence bands, zero P1 incidents, and TCA costs ≤ modelled costs × 1.25.
**Exit criteria:** go-live checklist signed (reconciliation clean, kill drill passed on live account with a tiny position, alerts verified, runbooks rehearsed); first month live inside expected bands.

---

## 5. Known Limitations & Honest Caveats

1. **Published edges decay.** Most anomalies weaken after publication and as capital crowds in. The haircut SR and live-drift kill criteria exist because of this.
2. **Small-capital realities.** Diversified trend needs many instruments; with small capital, futures contract granularity (or ETF-only universes) severely limits diversification. Micro futures help but don't fully solve it.
3. **Short volatility can look perfect for years.** No backtest Sharpe for Strategy C should be trusted without stress-loss sizing.
4. **Microstructure is mostly an execution tool here.** Standalone sub-second alpha from this stack is unlikely to survive costs and latency.
5. **Regulatory/broker constraints** (e.g., pattern-day-trader rules for small US margin accounts, options approval levels, short-sale borrow, local tax treatment) can change which strategies are even legal or practical for you.
6. **Infrastructure:** do not run the live system from a laptop or a cloud-synced folder (OneDrive/Dropbox file locks, sleep, updates). Develop locally; deploy to a server.

---

## 6. References

**Trend / momentum / carry**
- Moskowitz, T., Ooi, Y. H., & Pedersen, L. H. (2012). Time Series Momentum. *Journal of Financial Economics*.
- Hurst, B., Ooi, Y. H., & Pedersen, L. H. (2017). A Century of Evidence on Trend-Following Investing. *Journal of Portfolio Management*.
- Baltas, N., & Kosowski, R. (2013). Momentum Strategies in Futures Markets and Trend-Following Funds. Working paper.
- Daniel, K., & Moskowitz, T. (2016). Momentum Crashes. *Journal of Financial Economics*.
- Liu, Y., & Tsyvinski, A. (2021). Risks and Returns of Cryptocurrency. *Review of Financial Studies*.
- Koijen, R., Moskowitz, T., Pedersen, L. H., & Vrugt, E. (2018). Carry. *Journal of Financial Economics*.
- Carver, R. (2015). *Systematic Trading*. Harriman House; (2023) *Advanced Futures Trading Strategies*.

**Statistical arbitrage**
- Gatev, E., Goetzmann, W., & Rouwenhorst, K. G. (2006). Pairs Trading: Performance of a Relative-Value Arbitrage Rule. *Review of Financial Studies*.
- Avellaneda, M., & Lee, J.-H. (2010). Statistical Arbitrage in the U.S. Equities Market. *Quantitative Finance*.
- Do, B., & Faff, R. (2010). Does Simple Pairs Trading Still Work? *Financial Analysts Journal*.
- Khandani, A., & Lo, A. (2011). What Happened to the Quants in August 2007? *Journal of Financial Markets*.
- Lehmann, B. (1990). Fads, Martingales, and Market Efficiency. *Quarterly Journal of Economics*.

**Volatility**
- Carr, P., & Wu, L. (2009). Variance Risk Premiums. *Review of Financial Studies*.
- Bollerslev, T., Tauchen, G., & Zhou, H. (2009). Expected Stock Returns and Variance Risk Premia. *Review of Financial Studies*.
- Corsi, F. (2009). A Simple Approximate Long-Memory Model of Realized Volatility. *Journal of Financial Econometrics*.
- Moreira, A., & Muir, T. (2017). Volatility-Managed Portfolios. *Journal of Finance*.
- Harvey, C., Hoyle, E., Korgaonkar, R., Rattray, S., Sargaison, M., & Van Hemert, O. (2018). The Impact of Volatility Targeting. *Journal of Portfolio Management*.

**Microstructure & execution**
- Cont, R., Kukanov, A., & Stoikov, S. (2014). The Price Impact of Order Book Events. *Journal of Financial Econometrics*.
- Gould, M., & Bonart, J. (2016). Queue Imbalance as a One-Tick-Ahead Price Predictor in a Limit Order Book. *Market Microstructure and Liquidity*.
- Stoikov, S. (2018). The Micro-Price. *Quantitative Finance*.
- Avellaneda, M., & Stoikov, S. (2008). High-Frequency Trading in a Limit Order Book. *Quantitative Finance*.
- Almgren, R., & Chriss, N. (2001). Optimal Execution of Portfolio Transactions. *Journal of Risk*.
- Perold, A. (1988). The Implementation Shortfall. *Journal of Portfolio Management*.
- Tóth, B., et al. (2011). Anomalous Price Impact and the Critical Nature of Liquidity in Financial Markets. *Physical Review X*.

**Regimes, risk & validation**
- Hamilton, J. (1989). A New Approach to the Economic Analysis of Nonstationary Time Series and the Business Cycle. *Econometrica*.
- Ang, A., & Bekaert, G. (2002). International Asset Allocation with Regime Shifts. *Review of Financial Studies*.
- Ledoit, O., & Wolf, M. (2004). Honey, I Shrunk the Sample Covariance Matrix. *Journal of Portfolio Management*.
- MacLean, L., Thorp, E., & Ziemba, W. (2011). *The Kelly Capital Growth Investment Criterion*. World Scientific.
- López de Prado, M. (2018). *Advances in Financial Machine Learning*. Wiley.
- Bailey, D., & López de Prado, M. (2014). The Deflated Sharpe Ratio. *Journal of Portfolio Management*.
- Bailey, D., Borwein, J., López de Prado, M., & Zhu, Q. J. (2017). The Probability of Backtest Overfitting. *Journal of Computational Finance*.
- Harvey, C., Liu, Y., & Zhu, H. (2016). …and the Cross-Section of Expected Returns. *Review of Financial Studies*.

---

## 7. Clarifying Questions (before Milestone 1)

1. **Markets, jurisdiction & broker.** Which markets will you trade and where are you based (tax residency / regulator)? Which broker(s) or exchange(s) do you already have or prefer — e.g., Interactive Brokers, Alpaca, a crypto venue (Binance/Bybit/Kraken/Coinbase), or a regional broker API such as Zerodha Kite Connect? This decides the first adapter, which strategies are feasible (futures? options approval? shorting?), and whether broker-side dead-man switches exist.

2. **Capital & constraints.** Roughly what capital range will go live eventually, and what's the canary amount you're comfortable losing entirely? Is margin/leverage allowed, are you subject to pattern-day-trader-type rules, and what options approval level do you have? With small capital, the instrument universe for Strategy A has to be designed around contract sizes (micro futures vs ETFs).

3. **Data feeds & budget.** What data do you have now, and what's your monthly data budget? Specifically: (a) daily history depth for trend (ideally 10+ years, survivorship-free for equities), (b) options chains + VIX term structure for VRP, (c) L1/L2 order-book data for the microstructure overlay. Free sources are fine for research, but not for production signals.

4. **Risk appetite (your decision, not mine).** What annualised portfolio volatility target and maximum tolerable drawdown should the system be designed around (e.g., 10% vol / −15% max DD vs 20% vol / −30%)? And the daily loss limits for the soft/hard circuit breakers?

5. **Infrastructure & operating model.** Where will it run in production (VPS/cloud region, or a home server), and how hands-on will you be during market hours? This sets the latency budget (whether Strategy D standalone is viable at all), alerting escalation, and whether the watchdog should *cancel-only* or *flatten* when the engine dies while you're unavailable.

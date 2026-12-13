# M_riskband: macro risk-band DCA for BTC (pre-registration, 2026-12-13)

Written before any backtest of this strategy. Owner's request: use a risk-band dynamic DCA for crypto. The idea follows
public descriptions of a well-known crypto analyst's "risk metric": a 0–1 valuation score, buying more in low bands and
scaling out in high ones. That metric's exact formula is not public. This is our own price-only composite, not a
replica, and it uses no on-chain data (MVRV and similar need paid APIs).

## Thesis

BTC's price swings around a slowly flattening long-run trend (a power law in time since its genesis block). Buying
heavily when price sits low against that trend and its own moving averages, and selling in tranches when it sits high,
should do better than buying the same amount every week. It should also have smaller drawdowns than putting everything
in at once.

Under Indian crypto tax (31.2 %, no loss set-off), a strategy that trades about weekly and rarely sells should lose less
to tax than an active one. A guard that never sells at a loss avoids realising losses that can't be set off.

## Risk score (fixed now)

The score is computed daily from BTC-INR closes, using only data up to that day:

1. **Log regression (weight 0.50).** On every Sunday, refit log10(close) = a + b·log10(t) by OLS over all closes so far,
   where t = days since 2009-01-03. The fit is used until the next refit. The component is the residual
   log10(close) − fit, ranked against the residuals of every earlier close under the current fit.
2. **Moving-average ratio (weight 0.25).** SMA50 / SMA350 of the close, ranked against its own history.
3. **Mayer multiple (weight 0.25).** Close / SMA200, ranked against its own history.

Each "rank" is the empirical percentile: the share of earlier values ≤ today's, in [0, 1]. A component needs at least
365 earlier values before it counts. The score is the weighted mean of the three ranks and exists only once all three
do (first around September 2016).

Percentile ranks stand in for the "diminishing upper band". A later, smaller bubble can still rank near 1 without
reaching the first bubble's residual.

## Trading rules (fixed now)

* Decisions are taken at Sunday's close and filled at Monday's open; the account starts in cash.
* Base unit B = 1 % of starting capital a week.
* **Buy bands.** Each week, buy k·B of BTC, with k depending on the score:

| Score | k |
|---|---|
| < 0.1 | 5 |
| 0.1–0.2 | 4 |
| 0.2–0.3 | 3 |
| 0.3–0.4 | 2 |
| 0.4–0.5 | 1 |

  Buying stops when cash runs out; 2 % of NAV is always kept for fees.
* **Sell bands.**
  * Five tranches: 0.5–0.6, 0.6–0.7, 0.7–0.8, 0.8–0.9 and 0.9–1.0.
  * When the score first reaches a band in the current cycle, the strategy sells j/15 of the reference stack, with j = 1
    for 0.5–0.6 up to j = 5 for 0.9–1.0. Skipped lower bands are sold at the same time.
  * The reference stack is the holding when the cycle's first sell band was reached.
  * All five tranches add up to the whole stack (1 + 2 + 3 + 4 + 5 = 15).
  * The cycle re-arms, and its reference stack resets, when the score falls below 0.4.
* **Tax guard.**
  * Lots are matched FIFO, as the tax ledger does. A sale goes ahead only for the lots, in FIFO order, whose cost basis
    × 1.05 is below the current price; it stops at the first lot that fails.
  * A lot's cost is its fill quantity at the next session's open, which the strategy learns on the next bar.
  * Unsold tranches don't carry over.
* The 1 % TDS stays a receivable (the engine already credits it back), so cash briefly falls after a sale.
* Long-only, BTC only, risk engine off. The engine's existing crypto cost model applies (0.2 % taker fee + GST, 10 bps
  half spread, impact).

## Test protocol (fixed now)

* Test window: 2017-01-01 → latest bar (2026-12-11), ₹10 lakh start. Nothing is fitted except the expanding-window
  pieces above. The parameters are taken as given, not tuned.
* Compared on the same window, all through the same engine, costs and Indian tax ledger (FY settlement, crypto
  31.2 %, no set-off):
  1. **Risk-band DCA**, B = 1 % (primary).
  2. **Plain DCA:** buy B every week until the cash is used up, never sell.
  3. **Lump sum:** everything into BTC on the first day.
  4. Sensitivity: risk-band DCA with B = 0.5 % and 2 %.
* Reported for each:
  * pre-tax and after-tax liquidated value;
  * max drawdown of the account;
  * average share of the account in BTC;
  * number of buys and sells, and sells blocked by the guard;
  * tax paid;
  * the score's path, with band entries.

**Success.**
1. Risk-band DCA beats plain DCA on after-tax liquidated value.
2. Its max drawdown is smaller than lump sum's.

It does not have to beat lump sum. Lump sum has more money in BTC for longer, and in a market that rose about 100× it
will usually win on final value. That comparison is reported, not hidden.

**Secondary check (no success criterion).** ETH with the same rules over 2020-01-01 →, since ETH-INR data starts only in
November 2017. It is reported to show whether the rules carry over.

**Falsification.** If risk-band DCA does no better after tax than plain DCA, the band timing adds nothing, and that is
reported as the result.

## Results (2026-12-13): FAILED criterion 1, passed criterion 2

Test window 2017-01-01 → 2026-12-11, ₹10 lakh start, everything through the same engine, costs and tax ledger. There
were 8 trials: BTC had the three modes and two base sizes; ETH had the three modes. Command:
`python -m quant riskband --config config/riskband_crypto_btc.toml --base-fracs 0.005,0.02`.

| BTC | Pre-tax | After tax (sold at end) | Max DD | Avg in BTC | Buys / sells | Tax |
|---|---|---|---|---|---|---|
| **Risk-band DCA (B = 1 %)** | ₹1.15 cr | **₹0.72 cr** | **−55 %** | 42 % | 259 / 20 | ₹26L |
| Plain DCA | ₹2.14 cr | **₹1.50 cr** | −79 % | 93 % | 102 / 0 | ₹63L |
| Lump sum | ₹6.26 cr | ₹4.34 cr | −81 % | 100 % | 1 / 0 | ₹1.92 cr |
| Risk-band, B = 0.5 % | ₹0.89 cr | ₹0.58 cr | −53 % | 31 % | 291 / 20 | ₹21L |
| Risk-band, B = 2 % | ₹1.22 cr | ₹0.76 cr | −56 % | 53 % | 196 / 20 | ₹27L |

The guard cut short 3 sales.

* **Criterion 1 (beat plain DCA after tax): FAILED.** Risk-band DCA ended with less than half of plain DCA's value, at
  every base size tried.
* **Criterion 2 (smaller max drawdown than lump sum): passed**, −55 % against −81 %.
* **Post-hoc check: the smaller drawdown isn't just lower exposure.** A static 42 % BTC bought on day one, the same
  average exposure, ended at ₹1.92 cr after tax but with a −76 % drawdown, because it drifts towards all-BTC. The
  bands did cut drawdowns, and they cost about ₹1.2 cr against that static mix.

ETH (secondary, 2020-01-01 →):

| ETH | After tax | Max DD |
|---|---|---|
| Risk-band DCA | ₹14.1L | −55 % |
| Plain DCA | ₹32.2L | −78 % |
| Lump sum | ₹95.5L | −78 % |

Same pattern as BTC.

**Why it failed (diagnosis, not a fix).** Year by year for BTC:

| Year | Score range | Bought | Avg in BTC |
|---|---|---|---|
| 2017 | 0.64–1.00 | nothing | 0 % (missed the ~10× run) |
| 2018 | 0.00–0.99 | ₹9.8L | 27 % |
| 2019 | 0.00–0.78 | ₹3.8L | 89 % |
| 2020 | 0.07–0.86 | ₹1.6L | 93 %, sold out by year end |
| 2021 | 0.37–0.97 | ₹0.8L | 2 % (missed the run) |
| 2022 | 0.01–0.46 | ₹19.8L | 14 % |
| 2023 | 0.08–0.58 | ₹13.0L | 60 % |
| 2024 | 0.32–0.74 | ₹2.2L | 60 % |
| 2025 | 0.26–0.71 | ₹3.2L | 39 % |
| 2026 | 0.06–0.37 | ₹18.0L | 37 % |

1. **The scale-out starts too early.** The score enters 0.5–0.8 well before a cycle top, so most of the stack is gone
   before the strongest leg.
2. **The regression residual drifts down over time as returns diminish.** Ranked against its own history, the score
   reads "hot" early in the sample and "cold" late. On 2026-12-11 the regression component is at its lowest rank ever
   (0.00). With data only from September 2014, the log-log fit spans a narrow range of log(time), which makes this
   worse.
3. **Buying at 1–5 % of the starting account a week deploys cash slowly.** After each scale-out, the cash waits for a
   deep bear market.

**Conclusion.** Under the M2 rule, the strategy is not promoted and these parameters are not tuned after the fact. Its
real strengths:
* it buys heavily in bear markets (2018, 2022, 2026);
* it sells little, so it paid ₹26L in tax against ₹63L for plain DCA, and no sale realised a loss;
* its drawdowns were much smaller.

In a market that rose about 60× over the window, time out of the market cost more than those strengths saved. A
redesign, such as a scale-out that starts only near 0.8, or a fit on BTC's full history from 2010, would be a new
hypothesis with its own pre-registration and a higher trial count. It would be designed knowing this result.

## Owner's comparison (2026-12-14, post-hoc, owner-directed)

**The owner's objection.** Starting on 2017-01-01 with an empty account, when the score was already 0.89, denies the
strategy its accumulation phase.

**The owner's assumption** (`deploy_by_half = "first"`):
* in the first cycle, all cash is invested by the time the score crosses up through 0.5;
* a run that starts with the score already in band j has, by that assumption, already sold the tranches 1..j: it holds
  (1 − (1 + … + j)/15) of a full stack and the rest in cash;
* those virtual earlier sales carry no tax;
* later cycles follow the pre-registered rules.

**Method.** Every run is through the same engine, costs and tax ledger, with ₹10L, after tax and sold at the window's
end. Each window starts fresh:
* every 1 January from 2017 to 2026, run to that year's end, to the end of its BTC cycle, and to today;
* each cycle on its own, trough to trough;
* the whole period.

There were 107 runs (not in the trial log: run in parallel with out_root=None).

**Cycles.** Each cycle ends at the lowest close after an all-time high that was followed by a fall of 60 % or more:
* 2018-12-15 (−81 %);
* 2022-11-21 (−74 %);
* 2026-12-05 (−64 %, only the low so far).

Cycle 1 starts on 2016-10-01, when the score first exists. Script: `research/scripts/riskband_windows.py`.

### Each cycle, started fresh at its start

| Cycle | Risk-band | Plain DCA | Hold | Max DD band / hold | Avg in BTC, band |
|---|---|---|---|---|---|
| 1: 2016-10 → 2018-12 (score at start 0.50) | **−2 %** | +51 % | +319 % | −29 % / −81 % | 17 % |
| 2: 2018-12 → 2022-11 (start 0.00) | **+348 %** | +103 % | +304 % | −49 % / −74 % | 41 % |
| 3: 2022-11 → 2026-12 (start 0.05) | **+97 %** | +29 % | +133 % | −47 % / −64 % | 64 % |

Started at a cycle low, the 5× and 4× buys use almost all the cash before the score reaches 0.5, so the owner's rule
changes nothing in cycles 2 and 3; the pre-registered rules give the same result. In cycle 1 the scale-out finished
early in 2017, long before the December top, and the cash was then spent during the 2018 fall.

### Fresh start each 1 January (after tax)

| Start | Score | That year: band / hold / DCA | To cycle end: band / hold / DCA | To 2026-12-11: band / hold / DCA |
|---|---|---|---|---|
| 2017 | 0.89 | +5 / +831 / +215 % | −32 / +164 / +12 % | +640 / +4241 / +1400 % |
| 2018 | 0.98 | −33 / −74 / −23 % | −39 / −76 / −26 % | +619 / +212 / +577 % |
| 2019 | 0.01 | +56 / +54 / +5 % | +312 / +239 / +95 % | +678 / +963 / +475 % |
| 2020 | 0.13 | +117 / +201 / +68 % | +99 / +96 / +9 % | +490 / +482 / +189 % |
| 2021 | 0.86 | +6 / +29 / +1 % | −37 / −46 / −50 % | +83 / +54 / +45 % |
| 2022 | 0.46 | −36 / −60 / −16 % | −40 / −62 / −18 % | +76 / +15 / +73 % |
| 2023 | 0.08 | +49 / +105 / +20 % | +66 / +128 / +21 % | +78 / +145 / +29 % |
| 2024 | 0.57 | +66 / +80 / +18 % | −2 / +6 / −38 % | +6 / +12 / −33 % |
| 2025 | 0.68 | −3 / −7 / −5 % | −50 / −52 / −48 % | −46 / −48 / −43 % |
| 2026 | 0.27 | −35 / −47 / −17 % | −40 / −51 / −20 % | −35 / −47 / −17 % |

| Band strategy wins | Against plain DCA | Against hold |
|---|---|---|
| To cycle end | 5 of 10 | 7 of 10 |
| To today | 7 of 10 | 6 of 10 |

Its max drawdown was smaller than hold's from every start.

* **Ending at a cycle low flatters holding less BTC.** Both the cycle ends and "today" sit at or near bear-market lows,
  so these windows favour a strategy that holds less BTC at the end. Within single years it beats hold in falling years
  and trails in rising ones.
* **Plain DCA in a one-year window** invests only about half the cash.

**What this changes.**
* The pre-registered verdict, from the 2017 start, stands as recorded.
* The 2017 start was the strategy's worst case.
* Started at a cycle low, the band rules beat plain DCA in both full cycles and beat holding in cycle 2, with
  drawdowns about 25 points smaller.
* Started in a hot market they trail: in 2017 the score sat in the sell bands for the whole run.
* The result depends heavily on where in the cycle one starts. Ten annual starts and three cycles are not enough
  evidence to promote it.

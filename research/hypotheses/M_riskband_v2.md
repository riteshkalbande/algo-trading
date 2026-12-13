# M_riskband v2: risk score from full BTC history plus on-chain data (pre-registration, 2026-12-14)

Written before any backtest of v2. It follows `M_riskband_dca.md`: v1 failed against plain DCA. It also follows the
owner's comparison with a published on-chain risk chart.

**What v1 got wrong.** v1's score matched that chart from mid-2018 on, but read 0.89–0.99 through 2017 where the chart
read 0.35–0.7. The cause: v1 ranks each measure against its own history, which started only in September 2014, so in
2017 every rally ranked as the most expensive ever.

v2 changes the **inputs only**. The trading rules, band table, tax guard and costs are v1's, unchanged.

The chart is not a target. Its history is very likely computed with today's settings, so matching it would build in
hindsight.

## Data

* **Source.** The Coin Metrics community API (free, CC BY-NC 4.0, git-ignored, rebuilt with
  `python -m quant fetch-coinmetrics`). Daily BTC from 2010: PriceUSD, CapMrktCurUSD, CapMVRVCur, IssTotUSD.
* **Excluded.** Realized cap and fees are paid-only; realized cap = market cap / MVRV.
* **Timing.** The score at a decision on day t uses Coin Metrics rows dated t−1 or earlier: a one-day lag, so a
  daily value is never used before its day has ended. Trading still uses the BTC-INR bars, fills and costs as before.

## Score (fixed now)

Five components, each ranked against all its earlier values (empirical percentile, at least 365 earlier values),
**equal weights of 0.2**. Equal weights are the least-tuned choice.

1. **Log-regression residual** of log10(PriceUSD) on log10(days since 2009-01-03), refit weekly on all history (v1's
   method, now from 2010).
2. **SMA50 / SMA350** of PriceUSD.
3. **Mayer multiple:** PriceUSD / SMA200.
4. **MVRV Z-score:** (market cap − realized cap) / standard deviation of market cap over all history so far.
5. **Puell multiple:** daily issuance in USD / its 365-day average.

The score exists once all five do (around mid-2012).

Nothing is fitted on future data. The regression, averages, standard deviation and ranks all use expanding or
trailing windows. Each test window is therefore "fitted only on data before it" by construction.

## Test protocol (fixed now)

* **Trading.** BTC-INR from the existing data (from 2014-09-17), ₹10 lakh, same engine, costs and Indian tax ledger
  (FY settlement, 31.2 %, no set-off), after tax with everything sold at the window's end.
* **Rules, both reported:**
  * v1's pre-registered trading rules (primary);
  * the owner's assumption, all cash in by the time the score reaches 0.5 in the first cycle (secondary).
* **Benchmarks:** buy-and-hold and plain weekly DCA (1 % of the start a week), same windows.
* **Windows**, each started fresh:
  * the three cycles, low to low: 2015-01-14 → 2018-12-15 → 2022-11-21 → 2026-12-05;
  * every 1 January 2015–2026, to that year's end, to its cycle's end and to the latest bar;
  * the whole period from 2015-01-14.
* **v1 on the same windows.** v1's score only exists from 2016-09, so v1's cycle 1 is reported from 2016-10-01.

**Success** (all three needed):
1. v2 (primary rules) beats plain DCA after tax in **each** of the three cycles.
2. v2 beats plain DCA after tax over the whole period from 2015-01-14.
3. v2's max drawdown is smaller than buy-and-hold's in each cycle.

**Reported, not criteria:**
* v2 against v1 and against buy-and-hold;
* v2's score at the same 17 dates where the owner's chart was read by eye (2026-12-13 table), with the correlation.

**Falsification.** If v2 fails criterion 1 or 2, better inputs did not rescue the band rules, and the strategy family
is dropped rather than tuned further.

## Results (2026-12-14): FAILED criterion 2; criteria 1 and 3 passed

There were 226 window runs plus 12 post-hoc diagnostic runs. None of these runs is in the trial log: they ran in
parallel with out_root=None. Script: `research/scripts/riskband_windows.py`. Data: the Coin Metrics file fetched
2026-12-14 (6,190 rows, 2010-01-01 → 2026-12-12). ₹10L, after tax, everything sold at each window's end.

**Score against the owner's chart** (17 dates read by eye). Correlation: v1 0.90, v2 **0.95**.
* v2 roughly halves v1's 2017 error: Jan 2017 reads 0.62 against the chart's ~0.35 (v1 0.89); Jun 2017 reads 0.82
  against ~0.60 (v1 0.98).
* v2 still runs 0.1–0.2 hot in mid-cycle rallies (2019-06, 2020-12, 2024). The likely cause is scaling: percentile
  ranks against the chart's raw averages, the chart's being set with hindsight.
* Today: v2 0.12, chart 0.081.

**Each cycle, started fresh at its low** (pre-registered rules):

| Cycle | v2 | v1 | Plain DCA | Hold | Max DD v2 / hold |
|---|---|---|---|---|---|
| 1: 2015-01 → 2018-12 | **+1103 %** | −38 % (from 2016-10) | +624 % | +1139 % | −29 % / −81 % |
| 2: 2018-12 → 2022-11 | **+334 %** | +348 % | +103 % | +304 % | −40 % / −74 % |
| 3: 2022-11 → 2026-12 | **+71 %** | +97 % | +29 % | +133 % | −51 % / −64 % |

**Whole period from 2015-01-14:**

| | After tax | Max DD | Avg in BTC |
|---|---|---|---|
| v2 | **+1,759 %** | −29 % | 26 % |
| Plain DCA | +12,776 % | −81 % | 93 % |
| Hold | +22,393 % | −81 % | 100 % |

* **Criterion 1 (beat DCA in each cycle): passed**, 3 of 3.
* **Criterion 2 (beat DCA over the whole period): FAILED**, by a wide margin.
* **Criterion 3 (smaller drawdown than hold in each cycle): passed**, 3 of 3.

Under the falsification rule, the pre-registered v2 is not promoted.

**Owner's assumption** (all in by 0.5 in the first cycle), fresh start each 1 January to that cycle's end: v2 beat
plain DCA from 8 of 12 starts, against 6 of 12 under the primary rules. From 2017 it reached +211 % against hold's
+164 %: v2's January 2017 score of 0.62 keeps 12/15 of the stack and sells the rest higher during 2017.

**Why criterion 2 failed.** The weekly base is 1 % of the *starting* account. After a scale-out the account is many
times larger and mostly cash, and ₹10–50k a week can't redeploy it: the account averaged 26 % in BTC from 2015.

Post-hoc diagnostics, whole period to 2026-12-11, after tax. They are not pre-registered, and every one of them was
designed after seeing all the data:

| Start | Fixed base (pre-reg) | Base = 1 % of current account | All in by 0.5 every cycle | Both | DCA | Hold |
|---|---|---|---|---|---|---|
| 2015-01-14 | +1,759 % (DD −29 %) | +10,329 % (−59 %) | +6,608 % (−61 %) | +7,067 % (−63 %) | +12,776 % | +22,393 % |
| 2017-01-01 | +587 % (−52 %) | +664 % (−59 %) | +1,700 % (−62 %) | +1,676 % (−63 %) | +1,400 % | +4,241 % |
| 2019-01-01 | +580 % (−38 %) | +757 % (−59 %) | +867 % (−45 %) | +791 % (−59 %) | +475 % | +963 % |

With sizing that scales, the band strategy comes close to plain DCA or beats it, still with smaller drawdowns than
holding. It never beat holding over a multi-cycle window.

**Conclusion and what can still be tested honestly.** The pre-registered v2 failed. A v3 that fixes the sizing would
be designed knowing every cycle in the data, so no historical backtest can validate it. The only clean test left is
forward:
1. freeze v3's rules now;
2. run it as M3 paper trading;
3. judge it on data that didn't exist when it was designed.

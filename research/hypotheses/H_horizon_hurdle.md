# Hypothesis H — horizon forecasts with a cost-and-tax hurdle

**Written 2026-12-13, before any backtest.** Owner's brief: a bot that makes daily, weekly and monthly forecasts and
trades only when a forecast crosses a threshold. The threshold is a hurdle rate: brokerage + exchange fees + STT +
slippage + tax drag. A predicted 0.15 % move on an asset with 0.20 % round-trip costs is skipped. Owner's choices:
crypto, NSE and US ETFs; up to 100 % of the account when a signal fires; backtest now, paper-trade in M3.

## Thesis

Strategy A loses most of its edge to taxes. Under India's crypto rule (30 % + cess on every gain, no loss set-off),
each profitable sale is taxed while losing trades reduce nothing. A bot that trades only when the expected move clears
costs and expected tax should trade far less, and keep more after tax, than one that trades on every signal change.

## Model (fixed now)

**Rules per horizon** (h in sessions; 24x7 crypto uses calendar days):

| Horizon | h (exchange / 24x7) | Rules (Strategy A building blocks) |
|---|---|---|
| daily | 1 / 1 | EWMAC 2/8, 4/16 |
| weekly | 5 / 7 | EWMAC 8/32, breakout 20 |
| monthly | 21 / 30 | EWMAC 16/64, 32/128, breakout 40, 12-month TSMOM |

Each rule is scaled to E|F| = 10 and capped at ±20. The horizon signal x_h is the mean of its rules (capped ±20).

**Expected move:** E[R_h] = β_h · (x_h / 10) · σ_d · √h, with σ_d the EWMA daily vol. β_h is fitted once on the training
window, pooled across instruments, by OLS through the origin of y = R(t→t+h) / (σ_d √h) on x_h / 10. There is no
intercept, so the model forecasts timing and never assumes a market's past drift will continue. If β_h ≤ 0, that
horizon is switched off.

**Hurdle** (per instrument, per horizon, at the slot's trade size):
* c = round-trip cost from the engine's cost model: fees, GST, STT, stamp, exchange/SEBI fees, spread and impact.
* Tax drag on an expected gain, with today's Indian rules and 4 % cess:
  * crypto: 31.2 %, no set-off, so drag = τ · E[max(R, 0)] (R ~ normal(E[R_h], σ_d√h));
  * NSE ETFs: STCG 20.8 %, with set-off, so drag = τ · max(E[R_h], 0);
  * US ETFs for an Indian resident: short-term at slab, assumed 31.2 %, with set-off.
* A horizon fires **long** if E[R_h] − drag_h ≥ m · c, and fires **exit** if E[R_h] ≤ −m · c (an avoided loss is not
  taxed, so no tax term). m = 1.0 is the primary setting.

**Positions** (long-only in all three markets, spot or cash):
* Flat → long a full slot when any horizon fires long and none fires exit.
* Long → flat when any horizon fires exit and none fires long.
* Otherwise nothing is traded, with no rebalancing for price drift.
* Slot = an instrument's share of 98 % of the account (2 % kept for fees): BTC alone 100 %; the 8 coins BTC 40 % and
  the others 60 %/7; US and NSE ETFs equal shares.
* The risk engine is off for these backtests, because the owner chose up to 100 %, which the 10 % drawdown halt and
  1 % position limit would block. M3 needs limits chosen for this strategy.

## Tax ledger (fixed now)

FIFO lots per instrument, with today's rules applied to every year; tax is settled at each financial year end (31 March).
* Crypto: every positive sale gain at 31.2 %, losses ignored.
* NSE: ≤ 12 months STCG 20.8 %, > 12 months LTCG 13 % above ₹1.25 lakh a year. ST losses offset ST then LT gains,
  LT losses offset LT gains only, carried forward 8 years.
* US: ≤ 24 months at 31.2 %, > 24 months 13 %, same set-off rules, no exemption. Currency effects are ignored.

The tax paid is taken out of the account at the year end. The final value is reported both held and **liquidated**
(everything sold on the last day and taxed). Buy-and-hold gets the same ledger. TDS stays a receivable, not a cost.

## Test protocol (fixed now)

* Training (rule scalars, β_h): data up to 2018-12-31. Test: 2019-01-01 → latest bar. No refits.
* Configs: BTC alone, the 8 coins, NSE ETFs, US ETFs; ₹10 lakh (crypto, NSE) and $100k (US).
* Compared on the same test window: H at m = 1.0; H without a hurdle (m = 0, no tax term: trade on any signal
  crossing zero); H at m = 1.5 and 2.0 (sensitivity); equal-weight buy-and-hold.
* Reported for each: pre-tax and after-tax liquidated value, after-tax CAGR, max drawdown, number of trades, trades
  by triggering horizon, and the total tax paid.

**Success:**
1. H at m = 1 beats H without a hurdle on after-tax liquidated value in at least 3 of the 4 configs.
2. Its after-tax result is compared honestly with buy-and-hold. No claim of beating buy-and-hold is made unless it does,
   after tax, out of sample.

**Expected:** few or no daily-horizon trades in crypto (a 1-day expected move is tiny next to 0.9 % round-trip costs
plus the no-set-off tax drag), mostly monthly-horizon trades, and turnover far below Strategy A's.

**Falsification:** if the hurdle version does no better after tax than the no-hurdle version, the hurdle adds nothing
and the result is reported as such.

## Results (2026-12-13): FAILED the pre-registered test

Test window 2019-01-01 → 2026-12-11, about 7.95 years. No refits. 24 trials across the 4 configs: the
pre-registered m = 1, 0, 1.5 and 2.0, plus the two post-hoc diagnostics below. Code: `quant horizon`,
`research/scripts/horizon_hurdle.py`.

Fitted β_h (training ≤ 2018), daily / weekly / monthly:

| Config | daily | weekly | monthly |
|---|---|---|---|
| BTC | 0.11 | 0.29 | 0.72 |
| 8 coins | 0.09 | 0.22 | 0.70 |
| NSE | ≤ 0 (off) | 0.03 | 0.06 |
| US | ≤ 0 (off) | 0.02 | 0.10 |

Daily trend had no predictive slope in either ETF market.

After-tax value, everything sold on the last day:

| Config (start) | m = 1 | no hurdle (m = 0) | m = 1.5 | m = 2 | buy-and-hold |
|---|---|---|---|---|---|
| BTC (₹10L) | ₹81.8L | ₹61.2L | ₹85.2L | ₹69.9L | **₹114.4L** |
| 8 coins (₹10L) | **₹249.4L** | ₹196.3L | ₹204.6L | ₹156.1L | ₹176.3L |
| NSE ETFs (₹10L) | ₹21.3L | ₹22.0L | ₹17.6L | ₹17.8L | **₹27.5L** |
| US ETFs ($100k) | $144.9k | $144.9k | $138.7k | $135.9k | **$178.1k** |

Max drawdown before tax at m = 1, against buy-and-hold:

| Config | m = 1 | buy-and-hold |
|---|---|---|
| BTC | −52 % | −74 % |
| 8 coins | −66 % | −80 % |
| NSE | −17 % | −21 % |
| US | −12 % | −21 % |

After tax at m = 1, BTC's drawdown is −61 % and the 8 coins' is −74 %.

Tax paid at m = 1:

| Config | Tax paid | Pre-tax final value |
|---|---|---|
| BTC | ₹56.9L | ₹210.7L |
| 8 coins | ₹226.7L | ₹690.9L |

Trades:

| Config | Fills at m = 1 | Fills at m = 0 | Daily-horizon triggers |
|---|---|---|---|
| BTC | 54 | 42 | 3 |
| 8 coins | 382 | 404 | 11 |
| NSE | 66 | 311 | 0 |
| US | 395 | 557 | 0 |

Monthly and weekly signals made almost all trades.

**Success criterion 1: FAILED.** m = 1 beat no-hurdle on after-tax value in 2 of 4 configs (BTC and the 8 coins). It
lost slightly on NSE and tied on US.

**Post-hoc diagnostics (not pre-registered, reported so the failure is understood, not to rescue it):**

* **m = 0 changed two things at once.** With no hurdle, every horizon fires every day, so entering needs all three
  long and exiting needs all three short. That is a stricter consensus rule, and the crypto gap comes mostly from it.
* **m = 0.01 isolates the cost hurdle.** It keeps "no fire" possible but makes the hurdle tiny. After-tax value at
  m = 1 against m = 0.01:
  * BTC: ₹81.8L against ₹79.6L (+3 %)
  * 8 coins: ₹249.4L against ₹243.7L (+2 %)
  * NSE: ₹21.3L against ₹22.1L (−4 %)
  * US: equal

  The hurdle cut trades by 20–80 % but barely changed after-tax money. The trades it skipped were small ones.
* **The tax term in the hurdle (m = 1, hurdle tax regime `none`, ledger unchanged)** gave these after-tax values:
  * BTC: ₹86.3L (better than with the term)
  * 8 coins: ₹246.5L
  * NSE: ₹23.3L (better than with the term)
  * US: equal

  Adding expected tax to the hurdle did not help consistently.

**Criterion 2: buy-and-hold.** H beat buy-and-hold after tax only on the 8 coins. This result is suspect: the 8 coins
are today's survivors, picked in hindsight. It also came with a −74 % after-tax drawdown. On BTC alone, NSE and US,
buy-and-hold ended higher after tax. H's drawdowns were smaller in every config.

**Conclusion.** The hurdle does what it says: daily forecasts almost never clear costs, so it trades less. But it
adds nothing measurable after tax, and the pre-registered test failed. Under the M2 rule, H is not promoted and is not
tuned until it passes. Its returns come from the same monthly trend signal as Strategy A. Under Indian crypto tax
(31.2 %, no set-off), any strategy that sells often hands about a third of each gain to tax every year, while
buy-and-hold defers it. That, more than costs, is why active crypto strategies trail holding after tax.

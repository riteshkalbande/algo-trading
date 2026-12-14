# T_trendline: trendline break-and-retest (pre-registration, 2026-12-15)

Written before any backtest of this strategy. Owner's request: a deterministic trendline strategy that enters on a
break of a clean trendline followed by a retest that holds. It sizes from the stop distance at 1–2 % equity risk and
exits either at a horizontal support/resistance level or on a trendline trailing stop.

## Thesis

A trendline that price has respected many times, with no candle (wick included) crossing it, marks where sellers (a
falling line) or buyers (a rising line) have kept stepping in. When a bar *closes* through such a line and a later pullback
to the line holds on a closing basis, the side that defended it has given up. Entering after the retest, with a stop
just beyond an opposing line, gives a trade whose loss is small and known in advance, against a move that often runs
to the next horizontal level.

Literature support for chart-pattern trading is weak and mixed (Lo, Mamaysky & Wang 2000 find some information in
patterns; most later work finds little after costs). The prior is therefore **no edge after costs**. This test is
meant to find out, not to confirm.

## Rules (fixed now = the defaults of `TrendlineConfig`, `strategies/trendline/`)

* **Timeframes.** The execution timeframe is the engine's daily bar (1D). Higher timeframes 1W and 1M are built from
  the daily bars, and a higher-timeframe bar is used only once its period has ended (no look-ahead). The repo has no
  intraday data, so 4H / 1H / 15m are supported by the module but not tested here.
* **Pivots.** A swing high (low) is a bar whose high (low) is strictly above (below) the 3 bars before it and at least
  as high (low) as the 3 after it. It becomes known only when the 3rd bar after it closes.
* **Lines.** Candidates connect two of the last 8 confirmed swing highs (falling lines) or swing lows (rising lines) on
  each timeframe, at least 5 bars apart. Time is measured in UTC seconds, so a line has one value at any time on any
  timeframe. A candidate is valid only if no bar from its first anchor to now crosses it, wicks included. Candidates
  are ranked by touches within 0.1 × ATR(14), then by later second anchor, then by steepness. The best 3 per side and
  timeframe are kept. Lines anchored at the last pivot of the previous best line ("steeper continuation") are
  candidates as well.
* **Registry.** A line that was never broken is dropped the first time a wick crosses it without the close crossing
  it. A broken line stays for 60 daily bars after its break (secondary retests, opposing lines). At most 12 lines per
  timeframe.
* **Entry state machine** (per line, evaluated on daily closes only):
  * `IDLE → BROKEN`: a close beyond the line: above a falling line (long setup), below a rising line (short setup).
  * `BROKEN → RETESTING`: within 15 bars after the break, a bar's low (long) or high (short) comes within
    0.25 × ATR(14) of the line.
  * `RETESTING → CONFIRMED`: that bar closes on the break side of the line. The signal enters at the next fill
    (the run's fill rule: next open for US and crypto, next close for NSE).
  * If the retest bar closes back across the line, the setup is invalidated and the line resets to `IDLE`.
  * If no retest happens within 15 bars, the setup expires.
  * One entry per line. While a position is open in a symbol, new signals in it are ignored.
* **Stop.** The nearest valid opposing line (rising for a long, falling for a short) at the confirmation bar,
  ± 0.25 × ATR. If there is none: the line through the last swing pivot before the break and the retest bar's
  extreme, if it slopes the right way; otherwise the retest bar's extreme ± 0.25 × ATR.
* **Size.** quantity = floor(equity × 1.5 % / (|entry − stop| × multiplier)), in whole lots, with the confirmation close
  as the entry estimate. If that rounds to zero lots and one lot would risk more than 2 %, the trade is skipped.
  Notional is capped at 100 % of equity (spot).
* **Exits.**
  * Primary: `SR_TARGET`. The take-profit is the nearest horizontal level (clusters of swing highs/lows within
    0.25 × ATR, at least 2 touches) that gives reward/risk ≥ 1.5, moved 2 ticks inward. With no such level the trade
    is skipped.
  * Secondary: `TRENDLINE_TRAIL`. No take-profit. The stop follows the opposing line and moves to a line through
    newer higher lows (lower highs for shorts) as they form, 0.1 × ATR beyond it, never loosening. The position also
    exits if a bar closes across that line.
  * The engine has no resting stop or limit orders yet. A stop, target or close-across seen at a bar's close is
    exited at the next fill. That is the honest daily-bar version; it is worse than a resting stop in a fast move.
* **Direction.** Shorts only where the config allows shorting (`sizing.allow_short`); NSE cash and crypto spot are
  long-only.
* The M2 risk engine is off for this sleeve, like Strategy M ([risk] enabled = false), because sizing comes from the
  stop. The independent pre-trade gate still checks every paper order.

## Test protocol (fixed now)

* Markets, windows and costs as Strategy A's configs (`config/trendline_us_etf.toml`, `trendline_nse_etf.toml`,
  `trendline_crypto_inr.toml` copy their [run], [sizing] and [costs]):
  * US ETFs 2005-01-03 →;
  * NSE ETFs 2010-01-04 →;
  * crypto INR majors 2016-01-01 →.
  Latest bar at test time; each market is a separate backtest in its own currency.
* Two runs per market: `SR_TARGET` (primary) and `TRENDLINE_TRAIL`. **That is 6 trials**, reported with their count.
* Reported for each run:
  * net Sharpe and CAGR at 1× and 2× costs;
  * max drawdown;
  * number of trades, hit rate, average reward/risk achieved;
  * average time in market;
  * the same figures for buy-and-hold and Strategy A over the same window.

**Success (all three):**
1. Net Sharpe of the primary run > 0 in at least 2 of the 3 markets at 1× costs.
2. It stays > 0 at 2× costs in those markets.
3. Max drawdown no worse than buy-and-hold's in the same market.

**Falsification.** Net Sharpe ≤ 0 in 2 or more markets, or positive only at 1× costs. Then the strategy is dropped,
not tuned (blueprint M2 rule). Changing any number above after seeing results makes a new hypothesis (T v2), not a fix.

## Addendum, 2026-12-15: BTC alone (written before the first run)

The owner asked for a BTC backtest first. BTC is part of the crypto INR basket above, so this run is extra, and it
does not replace the 3-market test or count toward its success rule.

* Config `config/trendline_crypto_btc.toml`: Strategy A's BTC window and costs (`trend_crypto_btc.toml`: from
  2016-12-12, ₹10 lakh, next open, 0.2 % fee + GST, spread, impact, 1 % TDS as a receivable). Long-only, same rules.
* Two more trials: SR_TARGET (7) and TRENDLINE_TRAIL (8), plus each at 2× costs (cost stress, not new rules).
* Reported: the figures listed above, plus the after-tax account (`[tax] regime = "crypto_in"`: 31.2 % on each
  sale's gain, losses not set off), against buy-and-hold BTC and Strategy A on BTC over the same window.
* **Pass on BTC** (all three): net Sharpe > 0 at 1× and at 2× costs, and max drawdown no worse than buy-and-hold's.
  Beating buy-and-hold is not required, but the after-tax gap is reported. A fail is recorded, not tuned.

## Results: BTC alone (2026-12-15, data to 2026-12-11)

Run with `research/scripts/trendline_report.py config/trendline_crypto_btc.toml config/trend_crypto_btc.toml`
(outputs in `engine/results/`, uncommitted). 2016-12-12 → 2026-12-11, ₹10 lakh. After tax = 31.2 % on each sale's
gain, no loss set-off, everything sold at the end. This BTC data snapshot now has 36 distinct configs in the trial
log, most of them from earlier BTC research. T added 4 (2 exit modes × 1×/2× costs), each run before and after the fix
below.

| run | Sharpe | CAGR | max DD | trades | hit rate | avg R | time in market | after tax |
|---|---|---|---|---|---|---|---|---|
| T SR_TARGET (primary), 1× costs | 0.42 | 1.3 % | −9.9 % | 12 | 33 % | 0.84 | 12 % | ₹10.5 lakh |
| T SR_TARGET, 2× costs | 0.37 | 1.2 % | −10.4 % | 12 | 33 % | 0.75 | 12 % | ₹10.3 lakh |
| T TRENDLINE_TRAIL, 1× costs | 0.87 | 9.2 % | −26.2 % | 36 | 42 % | 2.30 | 33 % | ₹18.0 lakh |
| T TRENDLINE_TRAIL, 2× costs | 0.84 | 8.8 % | −27.3 % | 36 | 36 % | 2.23 | 33 % | ₹17.5 lakh |
| Strategy A on BTC (risk engine on) | 1.02 | 7.4 % | −14.6 % | – | – | – | 99 % (small sizes) | ₹14.3 lakh |
| Buy and hold BTC | 0.99 | 55.4 % | −81.4 % | 1 | – | – | 100 % | ₹5.70 crore |

**Bug found from the trade list, fixed after the first run.** In the first run the trailing line was redrawn only from
one fixed anchor. Once a redraw from it was crossed, the line never moved again, so a long opened on 2020-04-01 kept its
entry stop (₹2.6 lakh) through the 2022 crash and was still open in 2026 (trail run: Sharpe 0.40, CAGR 4.9 %, max DD
−28.1 %, 9 trades, 80 % time in market). The fix (`TrendlineTrail` redraws from the most recent earlier swing that
gives a clean line, keeping the redraw only if it is at least as tight) implements the rule as written; no parameter
changed. SR_TARGET was unaffected. The fix improved the result, and it was made after seeing results, so weigh the
trail numbers with that in mind.

**Verdict on BTC:** the addendum's three checks pass for both exit modes (Sharpe > 0 at 1× and 2× costs; drawdown far
smaller than buy-and-hold's). That is a weak bar, and the details matter more:

* **The primary rule (SR_TARGET) barely earns anything:** 1.3 % a year, in the market 12 % of the time, 12 trades in
  ten years. The S/R target often leaves no level with reward/risk ≥ 1.5, so most setups are skipped.
* **The trail result rests on one trade.** 2020-07-14 → 2021-01-22 made ₹12.4 lakh of the ₹14.1 lakh profit, and
  2019-03-31 → 06-04 another ₹2.9 lakh. The other 34 trades lost ₹1.7 lakh net.
* Strategy A on BTC has a higher Sharpe (1.02) with about half the drawdown. Buy-and-hold ends ~30× richer after tax,
  at the cost of an 81 % drawdown.
* Gaps hurt: exits are at the next open, so some losses exceed 1 R (worst −1.75 R).

Not promoted. The pre-registered 3-market test (US ETFs, NSE ETFs, crypto INR basket) has not been run, and it decides
the strategy. These BTC numbers must not be used to change any rule before that run.

## Note before the 3-market run (2026-12-15)

Fixed before running, because the protocol above leaves them open:
* "Buy-and-hold" for success rule 3 means an equal-weight basket of the same universe, bought on the start date
  (instruments that list later are bought when they list), on the total-return index. The market's benchmark
  (SPY, NIFTYBEES, BTC) is shown as well. If the two disagree on rule 3, both are reported and the basket decides.
* After tax is shown for information only (not a success rule): US ETFs `foreign_in`, NSE `equity_in`, crypto
  `crypto_in` (see `backtest/tax.py`).
* The code includes the trailing-stop fix made after the BTC run (it affects TRENDLINE_TRAIL only).

## Results: the pre-registered 3-market test (2026-12-15, data to 2026-12-11)

`research/scripts/trendline_report.py` for each market (outputs in `engine/results/`, uncommitted). Trial log: the
US snapshot now has 29 distinct configs, NSE 25, crypto INR 37 (most from earlier strategies). T added 4 in each
(2 exit modes × 1×/2× costs). Strategy A uses the market's own config with the risk engine on. Buy-and-hold is the
equal-weight basket, as fixed before the run.

| market | run | Sharpe 1× / 2× | CAGR 1× | max DD | trades | median R | after tax |
|---|---|---|---|---|---|---|---|
| US ETFs (2005 →, $100k) | **T SR_TARGET** | **−0.70 / −0.92** | −11.1 % | −93.3 % | 1 316 | −0.89 | ~$0 |
| | T TRENDLINE_TRAIL | −0.11 / −0.31 | −3.7 % | −67.3 % | 2 504 | −0.28 | ~$0 |
| | Strategy A | 0.31 | 2.3 % | −20.8 % | – | – | $75.9k |
| | buy and hold (basket / SPY) | 0.61 / 0.62 | 6.6 % / 10.4 % | −33.6 % / −55.2 % | – | – | $367k / $771k |
| NSE ETFs (2010 →, ₹10 lakh) | **T SR_TARGET** | **0.11 / 0.00** | 0.6 % | −39.7 % | 121 | −0.03 | ₹10.8 lakh |
| | T TRENDLINE_TRAIL | 0.55 / 0.39 | 5.7 % | −32.1 % | 354 | 0.00 | ₹21.0 lakh |
| | Strategy A | 1.05 | 7.4 % | −11.5 % | – | – | ₹26.8 lakh |
| | buy and hold (basket / NIFTYBEES) | 1.06 / 0.74 | 12.3 % / 11.0 % | −24.2 % / −36.3 % | – | – | ₹60.7 lakh / ₹50.6 lakh |
| Crypto INR (2016 →, ₹10 lakh) | **T SR_TARGET** | **0.46 / 0.30** | 6.8 % | −35.1 % | 146 | −0.91 | ₹9.9 lakh |
| | T TRENDLINE_TRAIL | 1.11 / 1.00 | 46.5 % | −56.9 % | 338 | −0.23 | ₹1.31 crore |
| | Strategy A | 1.29 | 13.2 % | −18.7 % | – | – | ₹22.2 lakh |
| | buy and hold (basket / BTC) | 0.93 / 1.03 | 50.2 % / 58.1 % | −87.9 % / −81.4 % | – | – | ₹5.97 crore / ₹10.4 crore |

**Scored against the rules (primary = SR_TARGET):**
1. Sharpe > 0 at 1× in at least 2 of 3 markets: NSE 0.11 and crypto 0.46 yes, US −0.70 no. **Pass** (2 of 3).
2. Still > 0 at 2× in those markets: crypto 0.30 yes, NSE 0.00 (CAGR −0.3 %) no. **Fail.**
3. Max drawdown no worse than buy-and-hold: crypto −35 % vs −88 % yes, NSE −40 % vs −24 % no. **Fail.**

**Verdict: falsified.** NSE is positive only at 1× costs, which is the pre-registered falsification condition.
Strategy T is **dropped, not tuned**. The trailing-stop variant is not a rescue: it was the secondary trial, it
loses in the US, and in crypto its result rests on a few coins and trades (DOGE made ₹3.9 crore of its ₹6.5 crore
profit; the top 3 trades made half). Promoting it after seeing this table would be choosing the best of several
trials, which the deflated-Sharpe rule exists to stop. Any change (exit rule, a gap filter, a portfolio heat cap,
a no-shorts rule for US) is a new hypothesis, T v2, with its own pre-registration and the trial count carried over.

**What the runs show:**
* **US: shorting a rising market.** 913 short trades lost $84k; 403 longs made $2.5k. With 17 correlated ETFs,
  2× gross leverage and no portfolio limit, several shorts lost at the same time.
* **Tight stops plus daily exits.** For 10 % of US trades the stop was within 0.21 % of the price. The 1.5 % risk then
  sizes the position to the 100 % notional cap, and a stop seen at the close is filled at the next open, past the
  stop: 296 of 1 316 trades lost more than 1.5 R, and 83 entries opened already beyond their stop.
* **The S/R target rarely finds room.** In crypto and NSE most losing trades are stopped near −1 R (median R −0.9 in
  crypto) while targets cap the winners, so the edge is thin and costs remove it.

**Fixes made during this run (code, not rules):** the engine adapter crashed when a universe symbol had no data yet
in a short run (`adapter.py`; full-period results unchanged). The report script mis-counted trades when a position
flipped from short to long in one fill, and float dust in crypto quantities broke it; it now accounts trades by cash
flow with exact quantities. Headline numbers (Sharpe, CAGR, drawdown) were unchanged by both.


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

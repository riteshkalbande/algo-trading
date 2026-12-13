# M_riskband v3: frozen 2026-12-14, forward test only

v3 was designed **after** every BTC cycle in the data had been seen: v1 and v2 backtests, the owner's year-by-year
and per-cycle comparisons, and the v2 sizing diagnostics. No historical backtest can validate it. Its only valid test
is forward, on data that didn't exist when it was frozen.

## Frozen rules

**Config:** `engine/config/riskband_crypto_btc_v3.toml`.
* config_hash `697472d08ce1ea585d77eb31397a220851908c2bd2ca97b087bb7c74e552aaea`
* `strategies/riskband/strategy.py` sha256 (LF) `a40d84af89b1ba0bdb1305dcd10d6bc5418ffe6bc449223135dac1a21bb6d4bf`

`tests/test_riskband.py::FrozenV3Test` fails if either hash changes. A change that alters decisions means a new
version (v4) with a new freeze date, never an edit to v3.

The engine's cost model, fills and tax ledger are not locked: a change there must be noted in the forward log.

* **Score: v2's, unchanged** (`M_riskband_v2.md`). Five components, each ranked against its own history (expanding
  percentile, at least 365 earlier values), equal weights of 0.2:
  * the log-regression residual of USD price on time since genesis;
  * SMA50 / SMA350;
  * the Mayer multiple;
  * the MVRV Z-score;
  * the Puell multiple.

  The inputs are Coin Metrics daily data from 2010, used with a one-day lag.
* **Decisions:** at the close every Sunday, filled at Monday's open. BTC only, long only, with 2 % of the account kept
  in cash.
* **Buys:** below 0.5 the strategy buys k × base, k = 5, 4, 3, 2, 1 for the bands 0–0.1 … 0.4–0.5.
  **The base is 1 % of the current account** (v1/v2 used the starting account).
* **All in by 0.5, every cycle:**
  * The first weekly score of 0.5 or more in a cycle takes the holding to (1 − (1 + … + j)/15) of the full stack
    (held BTC plus all usable cash), where j is the band reached, so 14/15 in the 0.5–0.6 band.
  * The bands up to j count as sold.
  * The scale-out then sells j/15 of that stack the first time each higher band is reached.
  * Below 0.4 the cycle re-arms.
* **Tax guard:** FIFO lots, and no lot is sold unless the price is above its cost × 1.05.
* **Costs and tax:** the engine's crypto_spot costs (0.2 % taker + GST, 10 bps half spread, impact); 1 % TDS as a
  receivable; Indian tax at 31.2 % with no set-off, settled each financial year.

## Forward test (fixed now)

* **Start.** The first decision after the freeze, Sunday 2026-12-20, using data up to 2026-12-19. The paper account
  is ₹10 lakh; M3 may scale it to the owner's paper allocation. Proportions are what's compared.
* **Benchmarks started the same day:** plain weekly DCA of 1 % of the starting account, and buy-and-hold. Same engine,
  costs and tax.
* **Each week after Sunday's close:**
  1. refresh the data: `fetch-yahoo` for the crypto universe and `fetch-coinmetrics`;
  2. run `python ../research/scripts/riskband_forward.py` from `engine/`.

  The script appends every new decision, as first computed, to `engine/results/forward/riskband_v3.jsonl` (git-ignored,
  append-only). That log, not a later recomputation, is the record: Coin Metrics may revise past values. The script
  flags any logged decision a recomputation would now change.
* **Decisive evaluation** happens at whichever comes first:
  * the first re-arm after the forward start that follows at least one sale (the score has risen into the sell bands,
    then fallen below 0.4);
  * 2030-12-31.

  Annual check-ins are reported but decide nothing.
* **Success** (both needed):
  1. v3 after tax, everything sold on the evaluation date, is at least plain DCA's.
  2. v3's max drawdown is smaller than buy-and-hold's.
* **Reported, not criteria:** v3 against buy-and-hold after tax, and the time in BTC.
* **Failure, or a decision-changing bug fix,** ends the v3 test. A fix restarts the clock under a new version.
* **Promotion.** Passing makes v3 a candidate for the blueprint's promotion process; it doesn't make it live.
  Going live is the owner's action.

## In-sample reference (not evidence)

What v3 would have done on the history it was designed from, run 2026-12-14. Shown only so its behaviour is known;
it says nothing about how it will do forward. Results are below.

| Window (after tax, ₹10L) | v3 | Plain DCA | Hold | Max DD v3 / DCA / hold |
|---|---|---|---|---|
| Cycle 1: 2015-01-14 → 2018-12-15 | +431 % | **+624 %** | +1,139 % | −63 / −81 / −81 % |
| Cycle 2: 2018-12-15 → 2022-11-21 | **+233 %** | +103 % | +304 % | −49 / −74 / −74 % |
| Cycle 3: 2022-11-21 → 2026-12-05 | **+68 %** | +29 % | +133 % | −59 / −63 / −64 % |
| From 2015-01-14 to 2026-12-11 | +7,067 % | **+12,776 %** | +22,393 % | −63 / −81 / −81 % |
| From 2017-01-01 | **+1,676 %** | +1,400 % | +4,241 % | −63 / −79 / −81 % |
| From 2019-01-01 | **+791 %** | +475 % | +963 % | −59 / −74 / −74 % |

**Read with care.**
* **In-sample, v3 would have failed its own criterion 1 in cycle 1 and from 2015.** Sizing by the current account
  makes it redeploy fast. In early 2018 it bought 1–5 % of the account a week as the price fell from ₹12.5L to ₹2.3L,
  so it was fully invested well before the low.
* **v2's fixed base did better in cycle 1** (+1,103 %, DD −29 %) because it bought slowly. It failed over the whole
  period because it never caught up.
* **The sizing is a bet on which history repeats.** Fast redeployment pays when bear markets are short or shallow
  (2019–2026); slow redeployment pays when the fall after a top is long and deep (2018).
* **The forward test decides.** v3 is not re-chosen on this table: choosing between these after looking would be more
  fitting to history.
* **Drawdowns were smaller than holding's in every window**, but by less than v2's, because v3 holds more BTC.

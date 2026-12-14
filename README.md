# algo-trading — M1 deterministic backtester + Strategy A (trend); M2 risk engine, regime, Strategy B, validation; crypto trend presets; M3 paper-trading runtime; Strategy T (trendline break-and-retest, untested on real data)

Blueprint: [ARCHITECTURE_AND_STRATEGIES.md](ARCHITECTURE_AND_STRATEGIES.md). M1 choices: **15 % vol target**, CSV loader +
optional free Yahoo fetch, Postgres/Timescale via docker-compose (file results by default), and three markets, each a
**separate backtest in its own currency** (combining them with FX is the M2 allocator's job):

| Market | Config | Instruments | Rules |
|---|---|---|---|
| US ETFs (USD) | `trend_us_etf.toml` | 17 ETFs | long/short, ≤ 2× gross, US commission + SEC fee, next-open fills |
| NSE cash ETFs (INR) | `trend_nse_etf.toml` | 11 ETFs | long-only (no overnight cash shorts), ≤ 1×, STT/stamp/exchange/SEBI/GST/DP, next-close fills |
| Crypto, Indian venue (INR) | `trend_crypto_inr.toml` | 8 coins vs INR | spot long-only, ≤ 1×, 0.2 % taker + GST, 1 % TDS on sells from 2022-07-01, 24×7 / 365-day year |

Milestone 3 adds a paper-trading runtime (below). It connects only to a simulated venue or an Interactive Brokers
**paper** account: the adapter refuses live ports and live account ids. Nothing here places real trades.

## Layout

```
contracts/schemas/     Bar, OrderCommand, OrderEvent, Fill, Decision, BacktestRun, RiskLimits, RiskEvent, ControlCommand,
                       AccountSnapshot, Heartbeat (JSON Schema, decimals as strings)
contracts/oms_transitions.json   the order state machine (shared with the future Node OMS)
contracts/scenarios/   20 OMS conformance scenarios (the Node OMS must pass the same files)
infra/                 docker-compose.yml (Timescale pg16, 127.0.0.1:55432; optional Redis 7, profile "bus") +
                       migrations 0001-0003; windows/register_paper_tasks.ps1 (scheduled tasks; you run it)
engine/src/quant/
  core/                SimClock, event queue, PointInTimeView (raises on look-ahead), Decimal money, canonical hashing,
                       detmath.py (exp / log / normal CDF and quantile without libm, so results match across machines)
  data/                XNYS / XNSE / 24x7 calendars, CSV loader, causal total-return series, snapshot hash,
                       synthetic data, Yahoo fetch + logged vendor-artifact repairs (repair.py)
  features/            EWMA vol (+ long-run blend), EMA/EWMAC, TSMOM, continuous breakout, volume thrust (research only)
  strategies/trend/    Strategy A: 4 EWMAC speeds + 12m TSMOM, scaled to E|F|=10, capped ±20, FDM; presets.py:
                       baseline / v2_fast (EWMAC 4/16..32/128) / v3_breakout (+ 20- and 40-day breakouts)
  strategies/horizon/  Strategy H (research, failed its test): daily / weekly / monthly expected moves, traded only past
                       a round-trip cost + expected-tax hurdle; long-only, slots of up to 100 % of the account
  strategies/riskband/ Strategy M (research, failed vs plain DCA): 0-1 price-only BTC risk score (expanding log-log
                       regression residual, SMA50/350, Mayer multiple; percentile ranks), weekly band DCA, tranche
                       scale-out, FIFO "never sell at a loss" tax guard; plain_dca / lump_sum benchmark modes
  strategies/trendline/ Strategy T (pre-registered, not yet backtested on real data): multi-timeframe trendlines
                       (1M/1W over 1D), fractal pivots, zero-intersection rule, ATR touch scoring, break -> retest ->
                       confirm state machine, stop at the opposing line, S/R-cluster target or trendline trail
  strategies/statarb/  Strategy B: Engle-Granger pairs within groups, BH-FDR, OU half-life, z-score rules; simulated
                       Engle-Granger null table (eg_null_t252.json, regenerate with `python -m quant gen-eg-table`)
  regime/ (M2)         detector.py: vol percentile, breadth, average correlation, forward-filtered 2-state HMM with
                       hysteresis -> calm / normal / elevated / stress and per-sleeve throttles; hmm.py: Baum-Welch
  validation/ (M2)     stats.py (PSR, deflated Sharpe), cv.py (purged K-fold, CPCV, CSCV-PBO, walk-forward),
                       promote.py (all blueprint §2.5 gates -> promotion.md / .json)
  portfolio/           sizing.py: vol-targeted N*, 10 % no-trade buffer, gross scaling
                       covariance.py: Ledoit-Wolf constant-correlation shrinkage, stressed correlation, σ_p, IDM
                       allocator.py: sleeve risk budgets, quarter-Kelly cap, pair-correlation cut, portfolio vol control
  risk/ (M2)           limits.py (owner's limits), breakers.py (simulated circuit breakers), constrain.py (target
                       shaping), gate.py (independent pre-trade gate the M3 OMS and Node gateway will call)
  execution/           cost model v1 with fee schedules us_equity / nse_equity_delivery / crypto_spot (spread, √-impact,
                       borrow, margin interest common), TDS receivable, SimBroker (no fills on zero-volume sessions)
  backtest/            event engine, metrics, manifest, report writer, calibration (training window only), runner,
                       compare.py (latest signals of the three presets side by side, with their backtests),
                       tax.py (Indian after-tax ledger: FIFO lots, crypto / NSE / foreign rules, FY settlement)
  persistence/pg.py    migrate / load snapshot / register run (optional psycopg)
  oms/ (M3)            states.py (transition table), ledger.py (append-only hash-chained JSONL), oms.py (order manager:
                       idempotent, rebuilt from the ledger), ratelimit.py (token bucket + priority queue), reconcile.py
  brokers/ (M3)        base.py (adapter interface), sim.py (simulated venue with fault injection), ib.py (IB, paper only)
  runtime/ (M3)        bus.py (SQLite / Redis Streams), gateway.py, paper.py (runner, replay broker), parity.py,
                       feed.py, scenarios.py (conformance runner), cli_paper.py (`quant paper ...`)
engine/config/         universe + run configs (TOML); paper/*.example.toml (copy outside the repo and fill in)
engine/tests/          225 tests: golden, look-ahead, hand-computed fixtures, fee schedules, TDS, lots, repairs, accounting,
                       risk engine (Ledoit-Wolf vs the paper's formula, breakers, gate, 5 000-scenario property test),
                       regime (HMM look-ahead exit test), Strategy B, validation statistics, two-sleeve engine,
                       trend presets and compare; M3: OMS, ledger, bus, conformance scenarios, paper loop, parity,
                       shadow backtest, chaos tests, IB adapter against a fake IB session
research/              hypotheses/ (written before testing), promotion/ (one report per strategy and market),
                       scripts/ (event studies and variant / volatility experiments; outputs are not committed)
data/                  CSV data (synthetic/ generated; yahoo/, yahoo_us_wide/, nse/, crypto_inr/ when fetched)
```

The engine uses only the Python standard library (3.12+). That's on purpose: pure-Python `+ - * / sqrt` is bit-identical on
every IEEE-754 machine, which is what makes byte-identical results possible.

## Commands (from `engine/`)

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -t .                       # full suite, ~1 min
python -m quant synth --out ../data/synthetic                    # seeded synthetic data
python -m quant backtest --config config/trend_synthetic.toml    # -> results/<run_id>/
python -m quant fetch-yahoo --universe config/universe_us_etf.toml --out ../data/yahoo
python -m quant fetch-yahoo --universe config/universe_nse_etf.toml --out ../data/nse --start 2002-01-01
python -m quant fetch-yahoo --universe config/universe_crypto_inr.toml --out ../data/crypto_inr --start 2014-01-01
python -m quant backtest --config config/trend_us_etf.toml        # or trend_nse_etf.toml / trend_crypto_inr.toml
python -m quant backtest --config config/trend_us_etf.toml --cost-multiplier 2    # 2x cost stress
python -m quant reproduce results/<run_id> --config config/trend_us_etf.toml      # re-run, compare hash
python -m quant calibrate --config config/trend_us_etf.toml --train-end 2012-12-31 --out config/calibration/trend_2012.json
python -m quant compare --config config/trend_crypto_btc.toml     # baseline vs v2_fast vs v3_breakout: latest signals
python -m quant compare --config config/trend_crypto_inr.toml     # same for the 8 coins (-> results/compare/)
python -m quant horizon --config config/horizon_crypto_btc.toml   # Strategy H: today's daily/weekly/monthly calls vs hurdle
                                                                 # also horizon_crypto_inr / horizon_nse_etf / horizon_us_etf
python -m quant fetch-coinmetrics                                 # free BTC price + on-chain history 2010-> (data/onchain/)
python -m quant riskband --config config/riskband_crypto_btc_v2.toml  # Strategy M v2 score (needs fetch-coinmetrics)
python -m quant riskband --config config/riskband_crypto_btc_v3.toml  # v3 (frozen 2026-12-14): today's call
python ../research/scripts/riskband_forward.py    # weekly v3 forward-test status + append-only decision log
python ../research/scripts/trendline_report.py config/trendline_crypto_btc.toml config/trend_crypto_btc.toml results/t_btc.json
                                                  # Strategy T: both exits, 1x/2x costs, trades, after tax, vs A and hold
python -m quant riskband --config config/riskband_crypto_btc.toml # Strategy M: today's risk score + band DCA vs plain DCA
                                                                 # vs lump sum (also riskband_crypto_eth; --base-fracs)
python -m quant backtest --config config/trendline_us_etf.toml   # Strategy T (also trendline_nse_etf, trendline_crypto_inr;
                                                                 # --trendline-exit-mode TRENDLINE_TRAIL is the 2nd trial)
python -m quant backtest --config config/trend_crypto_btc.toml --preset v3_breakout   # needs a matching calibration
python -m quant validate --config config/trend_us_etf.toml        # promotion report (about 12 backtests)
python -m quant paper conformance                                 # M3: the 20 OMS scenarios against the simulated venue
python -m quant paper init|gateway|decide|status|forecast|halt|resume|parity|verify-ledger --config C:/algo-paper/<paper>.toml
```

Database (optional): `docker compose -f infra/docker-compose.yml up -d`, `pip install -e .[db]`, then
`python -m quant db migrate`, `python -m quant db load --config ...`, `python -m quant backtest ... --persist pg`.
`backtest_runs` is append-only (trigger). Keep virtualenvs and the live system out of OneDrive (blueprint §5.6).

## Timing and data rules

* A bar is visible at its close timestamp (UTC, from the exchange calendar incl. DST and early closes).
* A decision on session t's close executes at t+1's open (`fill = "next_open"`) or close (`"next_close"`).
* Signals use a total-return index built forward from raw closes + dividends + splits (causal); fills, sizing and
  mark-to-market use raw prices. Dividends are credited (or charged to shorts) on the ex-date.
* Yahoo prices are split-adjusted already; the fetcher records splits for information only so they aren't applied twice.

## Results folder

`manifest.json` (code hash, config hash, data snapshot hash, seed, cost-model version → `run_id`), `config.resolved.json`,
`equity.csv`, `fills.csv`, `decisions.jsonl` (every forecast, feature, buffer and order), `metrics.json`, `report.md`,
`results_hash.txt`, `env.json` (not hashed). Every run is also appended to `results/_trial_log.jsonl` (trial count for the
deflated Sharpe in M2).

## M1 exit criteria

| Criterion | Status |
|---|---|
| Same manifest ⇒ byte-identical results, two runs and two machines | ✅ in-process ×2, fresh interpreter, and Linux/Python 3.12 (Docker) vs Windows/Python 3.13 match the golden fingerprint |
| Randomising bars after t changes no decision at or before t | ✅ two cutoffs × two seeds, plus a control that perturbs t itself |
| Hand-computed fixtures: EWMA vol, EWMAC, scaling, sizing, buffering | ✅ |
| Cost model unit tests | ✅ |
| Qualitative literature behaviour on a diversified universe | ✅ see below (17 ETFs, Yahoo daily, 2005-01-03 → 2026-12-11) |

### First real-data run (2026-12-12, run `aab671f2`, $100k, literature parameters, no fitting)

| | Strategy A | SPY (total return) |
|---|---|---|
| Sharpe (net) | 0.31 | 0.62 |
| CAGR / vol | 2.8 % / 10.9 % | — / 18.9 % |
| Max drawdown | −26.2 % (2022-10 → 2025-05) | −55.2 % |
| Monthly skew | **+0.16** | −0.53 |
| Correlation to SPY | −0.07 | |
| GFC 2007-10 → 2009-03 | **+23.9 %** | −54.8 % |
| COVID crash 2020 | +2.1 % | −33.4 % |
| 2022 | **+10.2 %** | −18.2 % |
| Euro debt 2011 / Q4 2018 | +0.1 % / −0.8 % | −17.8 % / −18.7 % |

Qualitatively as the literature describes: positive skew, gains in slow crises, ~0 correlation, a 20–30 % multi-year drawdown,
flat during V-shaped selloffs. **But costs decide whether it's worth running:**

| Diagnostic | Sharpe | Trading costs | Holding costs |
|---|---|---|---|
| Costs off (gross) | 0.59 | 0 | 0 |
| $1M capital | 0.41 | 57 bps/yr | 133 bps/yr |
| $100k (base) | 0.31 | 172 bps/yr | 133 bps/yr |
| $100k, 2× costs | **−0.11** | 488 bps/yr | — |

* At $100k each ETF position is a few dozen shares, so the 10 % buffer is ±2 shares: ~129 small trades per instrument per year
  (median fill $644), and the $1 minimum commission is most of the drag. **Fails the blueprint's 2×-cost viability gate.**
* Holding costs are overstated: the 5.5 % margin rate is a constant, but real broker rates were ~1–2 % in 2009–2021.
* Realised vol 10.9 % vs the 15 % target: the uncalibrated IDM (1.5) and the 2× gross cap (avg 1.56×) both hold it back.
* These are M2 items (time-varying financing rates, minimum trade size, calibrated IDM), to be validated out-of-sample, not tuned here.
  All runs above are in `results/_trial_log.jsonl`.

### NSE and crypto runs (2026-12-12, ₹10 lakh each, literature parameters, no fitting)

| | NSE ETFs | Nifty (NIFTYBEES) | Crypto INR | BTC |
|---|---|---|---|---|
| Period | 2010-01 → 2026-12 | | 2016-01 → 2026-12 | |
| Sharpe (net) | 1.08 | 0.74 | 1.33 | 1.03 |
| CAGR / vol | 9.3 % / 8.6 % | | 19.6 % / 14.3 % | |
| Max drawdown | −12.4 % | −36.3 % | −22.6 % | −81.4 % |
| Monthly skew | +0.33 | | +2.33 | |
| Correlation to benchmark | 0.58 | | 0.69 | |
| Average gross exposure | 0.78× | | 0.14× | |
| Sharpe at 2× costs | 0.95 | | 1.28 | |
| Trading-cost drag | 97 bps/yr | | 58 bps/yr | |

Stress windows (strategy vs benchmark): NSE COVID 2020 −5.0 % vs −36.0 %, 2015-16 −8.2 % vs −21.4 %, 2024-25 correction
+0.9 % vs −14.9 %. Crypto 2018 bear −21.7 % vs −81.4 %, 2022 bear −10.5 % vs −74.0 %, Luna −1.3 % vs −50.9 %.

**Read these with suspicion; the sub-periods matter more than the headline:**

| Sub-period | NSE Sharpe (Nifty) | | Crypto Sharpe (BTC) | Crypto CAGR |
|---|---|---|---|---|
| 2010–14 / 2016–18 | 1.21 (0.63) | | 1.87 (1.33) | 45 % |
| 2015–19 / 2019–21 | 0.54 (0.75) | | 1.73 (1.55) | 25 % |
| 2020–26 / 2022–26 | 1.36 (0.85) | | **0.45** (0.35) | **3.4 %** |

* **Crypto**'s headline comes from the 2016–21 bull markets; since 2022 it earns 3.4 %/yr. A 15 % vol target on 60–80 %-vol
  coins means it is ~86 % idle cash (earning nothing here). The coin list is today's survivors (survivorship bias), and
  Yahoo's series are cross-venue aggregates in INR, not one Indian exchange's book (Indian venues often trade at a premium).
  The TDS treatment barely matters at this turnover: 1.33 as a receivable vs 1.31 treated as lost.
* **NSE** is mostly Indian equity and gold exposure (0.58 correlation, 78 % invested) with trend-timed exits. It lagged
  Nifty in 2015–19. Long-only, so it cannot profit from falling markets the way the literature's long/short trend does.
* **NSE data quality is poor on Yahoo** and needed logged repairs at ingestion (`_fetch_log.json`): split-day bars divided
  twice (6 ETFs, 2019-12-19 and MON100 2021-06-17), zero opens in 2009–10 (4 ETFs), 5 one-day reversal spikes in illiquid
  ETFs, ~1 800 zero-volume sessions (no fills allowed there: 1 482 orders expired). History starts 2009 and has no
  dividends, so dividend-paying ETFs are slightly understated. A paid NSE feed is needed before trusting any of this.
* Costs hurt much less than in the US run because ₹10 lakh positions in ₹100–700 ETFs are not commission-bound and
  Indian delivery brokerage is zero; STT/stamp/GST are small for ETFs.

## Milestone 2 — risk engine (built 2026-12-12)

Every backtest now runs, at each decision: **circuit breakers → sleeve allocation (quarter-Kelly cap) → portfolio vol
control (Ledoit-Wolf correlation + stressed correlation) → buffer → concentration limits → order-size limits → independent
pre-trade gate**. Set `[risk] enabled = false` to get Milestone 1 back byte for byte (a test checks the old fingerprint).

Limits are the owner's paper-trading thresholds (`[risk]` in each config, shape in `contracts/schemas/risk_limits.json`).
Where a range was given, the value used is:

| Limit | Range given | Used |
|---|---|---|
| Daily loss: hard halt, flatten all | 2–3 % | 3 % (plus a 2 % soft "no new risk" breaker from the blueprint) |
| Drawdown from high-water mark | 8–10 % | 10 % → halt |
| Risk per position (at a 2σ daily stop) | 0.5–1 % NAV | 1 % |
| Per-symbol exposure | 10–15 % NAV | 15 % |
| Gross exposure | 100 % cash, 150–200 % margin | US 150 %, NSE and crypto 100 % |
| Fat-finger order size | 2× vol-targeted size | 2× the average position, and ≤ 30 % NAV notional |
| Order rate / duplicates | 5–10 per min, 5 s | 10 per min (the backtest paces orders like an OMS would), 5 s |
| Data staleness / spread | 5–10 s, 0.5 % | 10 s, 0.5 % (spread is checked against live quotes only) |

Not given by the owner, so blueprint defaults: net 100 %, sector 35 %, weekly loss 6 %, 1 % of ADV per order.
Risk-reducing orders (toward flat, no flip) pass every limit, so a flatten can never be blocked.

### Effect on the three markets (2026-12-12, same data and parameters as M1)

| Market | Sharpe M1 → M2 | Vol | Max DD | Breaker trips (hard / soft / DD) | Main binding limit |
|---|---|---|---|---|---|
| US ETFs (run `58241458`, trial 7 on this snapshot) | 0.31 → 0.31 | 10.9 → 8.8 % | −26.2 → −20.8 % | 3 / 21 / 6 | net 100 %, symbol 15 %, sector 35 % |
| US ETFs, 2× costs (`873fb0f2`) | −0.07 | 8.7 % | −37.7 % | 3 / 22 / 10 | same |
| NSE ETFs (`e982b009`, trial 3) | 1.08 → 1.05 | 8.6 → 7.0 % | −12.4 → −11.5 % | 1 / 8 / 2 | symbol 15 % |
| Crypto INR (`dd359d31`, trial 4) | 1.33 → 1.24 | 14.3 → 9.8 % | −22.6 → −18.7 % | 4 / 15 / 2 | vol control (stressed correlation), 740 sessions |

What this says:

* **The drawdown breaker does not cap total drawdown at 10 %.** In a backtest a latched halt is re-armed after 5 sessions
  (standing in for an operator) and the high-water mark restarts there, so losses can stack across re-arms. Live, the
  operator decides; if 10 % should be a hard floor, re-arm must not rebase.
* **The limits cost Sharpe little but cut risk a lot**, mostly by holding the book below the 15 % vol target: realised vol
  is 7–10 %. The 15 % per-symbol cap is the reason in the ETF universes (a low-vol bond ETF wants 30 %+ of NAV at full
  risk). Raising τ will not fix this; looser symbol caps or more instruments would.
* **The quarter-Kelly cap is not applied yet** because no strategy has a validated out-of-sample Sharpe. On the M1
  number for US (0.31) it would cap Strategy A at 0.25 × 0.5 × 0.31 ≈ 3.9 % vol, a quarter of today's target.
  Set `[portfolio.sleeves.A_trend] validated_sharpe` once the validation suite produces one.
* Five of the eight crypto pairs have assumed half-spreads of 25–30 bps, i.e. full spreads at or above the 0.5 % limit.
  The backtest has no quotes so it doesn't check them, but in paper trading those pairs will be rejected whenever live
  spreads are that wide.
* The gate rejected 0 of ~78 000 orders across these runs: the engine only emits orders the gate accepts, which is the
  point (the M2 property test checks this over 5 000 random books, signals and breaker states).

## Milestone 2 — regime, Strategy B, validation and promotion (2026-12-13)

**Regime module** (`[regime] enabled = true` in the market configs). Each session it labels the market calm / normal /
elevated / stress from the benchmark's 20-day realised-vol percentile, breadth (share above the 200-day average),
average pairwise correlation and a 2-state Gaussian HMM on (return, log realised vol). The HMM is fitted by Baum-Welch on
a trailing 4-year window, refitted every 63 sessions, and only ever **forward-filtered** (never smoothed), with a
3-session hysteresis at p > 0.7. The M2 exit test truncates the data after t and checks every state up to t is
unchanged. The labels throttle sleeve risk budgets: A is never throttled; B gets 50 % in elevated and 25 % in stress.
Label shares: US 41 % calm / 12 % normal / 31 % elevated / 15 % stress; NSE 54 / 15 / 26 / 5; crypto 36 / 6 / 51 / 7.
Thresholds were set from label frequencies and known crisis dates, never from strategy results.

**Strategy B** (`statarb_us_etf.toml`, US only: NSE cash and Indian crypto spot cannot be shorted overnight). Pairs
within six ETF groups of the wide universe `universe_us_wide.toml` (31 ETFs, fetched to `data/yahoo_us_wide`):
correlation ≥ 0.5, Engle-Granger p-values from a simulated null table (200 000 draws; its 1 / 5 / 10 % critical values
−3.94 / −3.36 / −3.06 match MacKinnon), Benjamini-Hochberg FDR 5 %, OU half-life 2–30 days, |z| > 2 entry, < 0.5 exit,
> 4 stop, 3× half-life time stop, p > 0.10 break with a 60-session blacklist, regime entry filter. The rules were written
in `research/hypotheses/B_statarb.md` before the first backtest. The engine now runs several sleeves on one book
(`portfolio_us_etf.toml`: A + B, budgets 40 / 25 normalised, a strategy diversification multiplier from sleeve returns,
pair-correlation guard, regime throttle).

**Validation suite** (`python -m quant validate --config ...`). The configuration as written plus a fixed ±20 %
one-at-a-time neighbourhood of 5 parameters (11 full backtests) and a 2× cost run, every one logged as a trial. On the
11-column return matrix: CPCV (10 groups, 2 test, 9 paths, 21-session purge, 1 % embargo), rolling 3y/6m walk-forward
re-selection, CSCV PBO (16 blocks, 12 870 splits), deflated Sharpe against every configuration logged on that data
snapshot; on the base run: plateau, 2× costs, thirds of the sample and crisis windows. Reports are in
`research/promotion/` (aggregate statistics only; runs stay in the ignored `engine/results/`).

### Promotion results: nothing is promoted

| Strategy, market | Sharpe | CPCV | Walk-fwd | DSR | PBO | Robustness | Decision |
|---|---|---|---|---|---|---|---|
| A trend, US ETFs (19 trials) | 0.31 | pass (median 0.30) | pass (0.23 vs IS 0.33) | **0.33** | **0.48** | **fail**: −0.07 at 2× costs | drop |
| B pairs, US ETFs (13 trials) | −0.12 | **fail** (−0.13) | **fail** (−0.03 vs 0.18) | **0.01** | **0.51** | **fail**: plateau, costs, sub-periods | drop |
| A trend, NSE ETFs (15 trials) | 1.05 | pass (1.08) | pass (1.04 vs 1.09) | 0.99 | **0.30** | pass | drop (PBO only) |
| A trend, crypto INR (16 trials) | 1.24 | pass (1.30) | pass (1.16 vs 1.31) | 0.99 | **0.21** | **fail**: −18 % in the 2018 winter vs a 10 % limit (BTC −79 %) | drop |

What this says:

* **Strategy B has no edge here, as pre-registered.** In 22 years only 40 of 263 formations found any pair that
  survives the FDR, and it traded 25 times (invested 2.6 % of sessions). Every gate fails. ETF pairs are a crowded,
  efficient corner; the blueprint's single-stock version needs a survivorship-free equity universe and borrow data
  that this repo doesn't have. Dropped, not tuned.
* **US trend fails on costs and deflation.** About 11× turnover a year costs about 2 % a year with $100k (the $1
  minimum commission dominates), so 2× costs turn it negative. A DSR of 0.33 after 19 trials says a 0.31 Sharpe is
  indistinguishable from the best of 19 unskilled tries.
* **NSE and crypto trend fail narrowly, and only on rules worth a second look.** Both pass CPCV, walk-forward (OOS
  keeps 88–96 % of IS), DSR > 0.98 and t > 4. NSE fails only PBO = 0.30. The neighbourhood's Sharpe ratios lie within
  0.97–1.08, so which one wins in-sample is close to a coin flip, and PBO measures that rather than decay.
  Crypto fails PBO by 0.009 and a crisis rule that compares window drawdown with the 10 % breaker. Both thresholds
  were fixed before the runs and are recorded as failures; changing them now would be tuning the test, so that is the
  owner's decision, not this report's.
* A + B together (`62c329d5`): Sharpe 0.28, vol 8.1 %, max drawdown −19.3 %. B is idle almost always, so this is A.

Cross-market allocation with FX waits for a strategy that passes.

## Crypto trend presets and BTC (2026-12-13)

The owner plans to hold BTC as the core crypto holding, so BTC's per-symbol cap is 40 % (`[risk.symbol_caps]` in both
crypto configs; the crypto_major sector cap is 55 % so BTC 40 % + ETH 15 % fit). In practice the cap rarely binds: the
1 % risk-per-position limit (at a 2σ stop) and the 15 % vol target keep BTC at 5–11 % of NAV on average. The 40 % cap
binds on 11 of 3,286 sessions, against 46 % of sessions for the 1 % limit.

After the strategy missed the April and August 2026 BTC rallies, four changes and a volume-confirmed reversal rule were
pre-registered and tested (`research/hypotheses/A_trend_crypto_variants.md`; 56 backtests on BTC and the 8 coins,
2016–2025, plus walk-forward, 2× costs and the 2026 year reported as "seen"):

| Sharpe, 2016–25 | BTC | BTC walk-fwd 2021–25 | 8 coins | Verdict |
|---|---|---|---|---|
| Baseline | 1.21 | 0.83 | 1.44 | — |
| V2 fast speeds (EWMAC 4/16 in, 64/256 out) | 1.38 | 1.08 | 1.59 | kept as preset `v2_fast` |
| V3 + 20/40-day breakouts | 1.38 | 1.06 | 1.61 | kept as preset `v3_breakout` |
| Per-rule long-only floor | 1.23 | 0.92 | 1.44 | dropped |
| Volume-thrust reversal rule | 1.22 | 0.76 | 1.46 | dropped (worse walk-forward, −23 % drawdown) |

V2 and V3 win consistently (both universes, all thirds, 2× costs, smaller drawdowns) but are not significant on their
own. Simulated BTC histories with the noise scaled 0.5×–2× show their edge is a high-volatility effect: they beat the
baseline on 7–10 of 20 paths at half BTC's volatility and on 18–19 of 20 at double. They are untested on US and NSE
ETFs. None of the variants caught the 2026 rallies: with the owner's limits, position size is the constraint, not
signal speed. Raising the vol target barely moves exposure while the 1 % limit binds. Loosening both roughly doubles
drawdowns and trips the 10 % drawdown halt repeatedly.

`python -m quant compare --config config/trend_crypto_btc.toml` calibrates each preset, backtests it to the latest bar
and prints, for each instrument, the view (forecast), the wanted position, what is held and the order that would fill
at the next open, plus the per-rule votes and a backtest table. A "signals" run also decides on the last bar (normal
backtests skip it, having nothing to fill it with) and gets its own run_id. These presets are research results, not
promoted strategies: crypto trend still fails its promotion report (2018 crisis drawdown).

## Strategy H: horizon forecasts with a cost and tax hurdle (2026-12-13)

The owner asked for a bot that makes daily, weekly and monthly forecasts and trades only when the expected move clears
a strict hurdle: brokerage, exchange fees, STT, slippage and tax drag. For example, a 0.15 % expected move against
0.20 % round-trip costs is skipped.

**How it works.** For each instrument and horizon:
* It averages a horizon's trend rules into a forecast:
  * daily: EWMAC 2/8 and 4/16;
  * weekly: EWMAC 8/32 and a 20-day breakout;
  * monthly: EWMAC 16/64 and 32/128, a 40-day breakout and 12-month TSMOM.
* It turns the forecast into an expected move with a slope β fitted on data up to 2018 only.
* It compares that move with the round-trip cost from the engine's own cost model, plus the expected income tax.

Crypto's 31.2 % with no loss set-off taxes the upside of every trade. It buys a full slot (up to 100 % of the account
for BTC alone) when some horizon clears the hurdle, and sells everything when one clears it on the downside. It does
nothing in between, so there is no rebalancing.

`backtest/tax.py` applies Indian tax to the fills and settles each financial year, and buy-and-hold gets the same
treatment. Pre-registration and full results: `research/hypotheses/H_horizon_hurdle.md`.

**Result: it failed its pre-registered test.** The test window is 2019 → 2026-12; the values below are after tax,
everything sold on the last day.

| Config | H (m = 1) | H, no hurdle | buy-and-hold |
|---|---|---|---|
| BTC, ₹10L | ₹81.8L | ₹61.2L | ₹114.4L |
| 8 coins, ₹10L | ₹249.4L | ₹196.3L | ₹176.3L |
| NSE ETFs, ₹10L | ₹21.3L | ₹22.0L | ₹27.5L |
| US ETFs, $100k | $144.9k | $144.9k | $178.1k |

* **The hurdle trades less, as intended.** Daily forecasts cleared it only 3 times on BTC, and never on ETFs, where
  daily trend had no predictive slope at all.
* **It didn't improve after-tax money.** A tiny-hurdle control moved results by −4 % to +3 %.
* **H trailed buy-and-hold after tax in 3 of 4 markets.** It beat buy-and-hold only on the 8 coins, which are
  hindsight survivors, and with a −74 % after-tax drawdown. Its drawdowns were smaller than buy-and-hold's in every
  market.
* **The 31.2 % no-set-off crypto tax hit hard.** H paid ₹57L on BTC from ₹211L pre-tax.

Not promoted; kept as research. `quant horizon` prints the daily calls so they can be watched.

## Strategy M: macro risk-band DCA for crypto (2026-12-13)

The owner asked for a risk-band dynamic DCA for crypto, following public descriptions of a popular "risk metric". That
metric's formula isn't public, so this is our own price-only version without on-chain data.

**The risk score** runs from 0 to 1 and uses expanding windows only. It weighs three components:
* 50 %: the residual of a log-log regression of price on days since genesis, refit weekly;
* 25 %: SMA50 / SMA350;
* 25 %: the Mayer multiple.

Each component is ranked against its own history.

**The trading rules:**
* Every Sunday it buys 5×, 4×, … 1× a base amount in the bands below 0.5.
* It sells 1/15, 2/15, … 5/15 of the stack the first time each band from 0.5 to 1.0 is reached, re-arming below 0.4.
* A FIFO guard never sells a lot below cost × 1.05.

Pre-registration and full results: `research/hypotheses/M_riskband_dca.md`.

**Result: BTC, 2017 → 2026-12, ₹10L**, after tax with everything sold at the end:

| | After tax | Max drawdown | Average in BTC |
|---|---|---|---|
| Risk-band DCA | ₹0.72 cr | −55 % | 42 % |
| Plain weekly DCA | ₹1.50 cr | −79 % | 93 % |
| Lump sum | ₹4.34 cr | −81 % | 100 % |

* **It failed its main test**, beating plain DCA after tax. ETH showed the same pattern.
* **What worked:** it bought heavily in the 2018, 2022 and 2026 bears and paid far less tax. Its drawdown was smaller,
  even compared with a static holding at the same average exposure.
* **What didn't:**
  * The score stayed high through all of 2017, so it never bought into the 2017 run.
  * It sold out during 2020 and was about 2 % in BTC in 2021.
  * The regression residual drifts down as returns diminish, so the score reads hot early and cold late.

**Owner's comparison, 2026-12-14 (post-hoc).** Each 1 January and each BTC cycle was started fresh. In the first
cycle, all cash is invested by the time the score reaches 0.5 (`deploy_by_half = "first"`). After tax:

| Cycle | Band | Plain DCA | Hold | Max DD, band / hold |
|---|---|---|---|---|
| 2016-10 → 2018-12 | −2 % | +51 % | +319 % | −29 % / −81 % |
| 2018-12 → 2022-11 | +348 % | +103 % | +304 % | −49 % / −74 % |
| 2022-11 → 2026-12 | +97 % | +29 % | +133 % | −47 % / −64 % |

* **From each 1 January to its cycle's end**, the band strategy beat plain DCA from 5 of 10 starts and holding from 7.
  Its drawdown was smaller every time. The cycle ends sit at bear-market lows, which favours holding less BTC.
* **2017 was its worst case.** The score sat in the sell bands for the whole run.
* **The start point dominates the result.** See `research/scripts/riskband_windows.py` and the hypothesis file.

**v2, 2026-12-14** (`riskband_crypto_btc_v2.toml`, `research/hypotheses/M_riskband_v2.md`).

**What changed: the score's inputs only.**
* It uses Coin Metrics' free BTC history from 2010 (USD price, MVRV Z-score, Puell multiple), with a one-day lag.
* The five components are equally weighted.
* It tracks the owner's on-chain risk chart better: correlation 0.95 against v1's 0.90. Jan 2017 reads 0.62 against v1's
  0.89 (chart ~0.35).

**Results:**
* **Each cycle started at its low:** it beat plain DCA in all three, roughly tied holding in 2015–18 (+1,103 % against
  +1,139 %) and beat it in 2018–22, with drawdowns 13–52 points smaller.
* **Run continuously from 2015:** it failed. +1,759 % against DCA's +12,776 %, because the weekly base is fixed at 1 % of
  the *starting* account and can't redeploy a much larger account after a scale-out.
* **Post-hoc fixes:** a base of 1 % of the current account, or all-in by 0.5 in every cycle, get close to DCA or beat it.
  They were designed after seeing all the data, so only forward (paper) testing can validate them.

**v3, frozen 2026-12-14** (`riskband_crypto_btc_v3.toml`, `research/hypotheses/M_riskband_v3.md`).
* **What it is:** v2's score with sizing that scales. The weekly base is 1 % of the current account, and everything is
  in by 0.5 in every cycle.
* **How it's tested:** forward only. The first decision is Sunday 2026-12-20, judged against plain DCA and holding
  started the same day. `tests/test_riskband.py::FrozenV3Test` fails if its config or strategy code changes.
* **In-sample, for reference only:** it beat DCA from 2017 and 2019 and in cycles 2 and 3, but lost to DCA in
  2015–18 and from 2015 (it bought into the 2018 crash quickly).

Not promoted; `quant riskband` prints the current score and band.

## Strategy T: trendline break-and-retest (built 2026-12-15; failed its pre-registered test, dropped)

Pre-registration: `research/hypotheses/T_trendline_break_retest.md` (written before any backtest; 6 trials = 3 markets x
SR_TARGET primary / TRENDLINE_TRAIL). Code: `engine/src/quant/strategies/trendline/` (pure, no I/O) plus
`risk/stop_sizing.py`; tests in `engine/tests/test_trendline.py`.

* **Lines.** Fractal pivots (k = 3) on each timeframe, scanned top-down (1M, 1W, then the 1D execution bars). A line
  joins two pivots and is valid only if no bar between its first anchor and now crosses it, wicks included, checked on
  the daily bars. Touches within 0.1 ATR rank lines; a steeper line anchored at the previous line's last pivot is kept
  as a continuation. Higher-timeframe bars are used only once their period has closed.
* **Entries.** On a daily close: IDLE -> BROKEN (close beyond the line) -> RETESTING (a wick back within 0.25 ATR of
  the line, within 15 bars) -> CONFIRMED (that bar closes on the break side), or back to IDLE on a close inside.
  Broken lines live 60 bars, at most 12 a timeframe. Entry at the next bar's open (NSE: next close, as Strategy A).
* **Stop and size.** Stop beyond the nearest unbroken opposing line, or the counter-line through the last swing and the
  retest extreme, ± 0.25 ATR. Quantity = floor(equity x 1.5 % / (|entry - stop| x multiplier)) in whole lots, capped at
  100 % of NAV notional; a single lot is taken only if it risks at most 2 %, otherwise the trade is skipped.
* **Exits.** `SR_TARGET`: the nearest horizontal pivot cluster giving reward/risk >= 1.5, front-run by 2 ticks.
  `TRENDLINE_TRAIL`: trail along the counter-line (redrawn through each higher low / lower high), exit at the next
  open after a close across it. The stop never loosens.
* **Engine deviations.** The engine has daily bars and market-on-open / market-on-close orders only, so a stop or target
  touched during a day exits at the next fill, not at the level (the strategy logs the level it would have used).
  It sizes from its own stop, so its configs run with `[risk] enabled = false`; the loader refuses otherwise.

**BTC alone (2026-12-15, addendum trials, 2016-12-12 → 2026-12-11, ₹10 lakh):**

| run | Sharpe | CAGR | max DD | trades | after tax (31.2 %) |
|---|---|---|---|---|---|
| T SR_TARGET (primary), 1× / 2× costs | 0.42 / 0.37 | 1.3 % | −9.9 % | 12 | ₹10.5 lakh |
| T TRENDLINE_TRAIL, 1× / 2× costs | 0.87 / 0.84 | 9.2 % | −26.2 % | 36 | ₹18.0 lakh |
| Strategy A on BTC | 1.02 | 7.4 % | −14.6 % | – | ₹14.3 lakh |
| Buy and hold BTC | 0.99 | 55.4 % | −81.4 % | 1 | ₹5.70 crore |

The primary rule is in the market 12 % of the time and barely earns anything. Almost all of the trail run's profit
comes from one trade (Jul 2020 – Jan 2021). A trailing-stop bug (the line stopped moving after one failed redraw) was
found from the trade list and fixed after the first run; details in the hypothesis file.

**Pre-registered 3-market test (2026-12-15): falsified, dropped.** Primary rule (SR_TARGET), Sharpe at 1× / 2× costs:

| market | T SR_TARGET | T TRENDLINE_TRAIL | Strategy A | buy and hold (equal-weight) |
|---|---|---|---|---|
| US ETFs 2005 → | −0.70 / −0.92, max DD −93 % | −0.11 / −0.31 | 0.31 | 0.61, max DD −34 % |
| NSE ETFs 2010 → | 0.11 / 0.00, max DD −40 % | 0.55 / 0.39 | 1.05 | 1.06, max DD −24 % |
| Crypto INR 2016 → | 0.46 / 0.30, max DD −35 % | 1.11 / 1.00, max DD −57 % | 1.29 | 0.93, max DD −88 % |

NSE is positive only at 1× costs and its drawdown is worse than buy-and-hold's, which fails rules 2 and 3. In the US,
913 short trades lost $84k, and tight stops filled at the next open lost more than 1.5 R on 22 % of trades. The
trailing variant's crypto result depends on a few coins (DOGE made most of it). Any redesign is T v2 with its own
pre-registration. Full table and reasons in `research/hypotheses/T_trendline_break_retest.md`.

## Milestone 3 — risk-guarded paper trading (built 2026-12-14)

Owner's choices: broker = **Interactive Brokers paper account**; the order state machine **in Python first** (the Node
gateway ports it later against the same contracts and scenario files); risk limits in each config's `[risk]` table;
hosting = the owner's own PC, run from a folder outside OneDrive.

```
  quant paper decide (after each close)                         quant paper gateway (always running)
  bars -> backtest engine replayed from the paper start   cmd.orders   schema check -> independent gate -> rate limiter -> broker
          (unchanged strategy, sizing, risk, breakers)   ---------->   OMS state machine, ledger, reconciler,      (sim | IB paper)
          ReplayBroker loads the real account each close <----------   watchdog, halts
                                                        evt.orders / evt.account / evt.risk     ctl.system <- paper halt/resume
  bus: a SQLite file in the state folder (Redis Streams optional: `redis_url`)
```

* **Same code as the backtest.** Each daily decision replays the backtest engine from the paper start with a
  `ReplayBroker` that loads the paper account's actual cash and positions at every paper session's close. Strategy,
  sizing, vol control, breakers, constraints and the engine's own gate are untouched; only the broker is swapped. Against
  the simulated venue (which charges the backtest's cost model) paper decisions are **byte-identical to a plain backtest**
  started the same day (`test_paper_matches_shadow_backtest`).
* **Nightly parity** (`quant paper parity`): every decision is replayed in a fresh engine on its own content-addressed
  data snapshot and account row and must reproduce the recorded decision byte for byte (whole record and order ids).
  `--revisions` also replays on today's data to list how vendor revisions would have changed past decisions.
* **OMS** (`contracts/oms_transitions.json`): PENDING_NEW -> ACKED -> PARTIALLY_FILLED -> FILLED, cancels, replaces,
  UNKNOWN on ack timeout, expiry. Additions to the blueprint diagram, all real broker behaviour: PARTIALLY_FILLED ->
  EXPIRED, PENDING_REPLACE -> FILLED, fills while a cancel is in flight, cancel rejects. Deterministic client_order_ids;
  fills deduplicated by exec_id; an illegal transition is a P1 anomaly that halts the symbol. Every transition is fsynced
  to a hash-chained ledger before the bus message is acked, and the OMS rebuilds itself from the ledger on restart.
* **Gateway** (the only process with a broker connection): validates every command against its schema, re-checks it
  with the independent gate (price, NAV and positions from the broker, not the engine), sends cancels > risk-reducing >
  replaces > new behind a token bucket that honours Retry-After, reconnects with jittered backoff, reconciles open
  orders, executions and positions every 30 s and after any doubt, and halts a mismatched symbol (everything if more
  than one). Halts: operator (`paper halt [--all]`), breaker (an engine hard breaker; manual re-arm), watchdog, broker,
  reconcile. `paper resume --reason ...` clears the first three; a broker halt clears on reconnect, a reconcile halt once
  the broker and the ledger agree again.
* **Watchdog.** While the engine has orders in flight it holds a lease and beats `hb:engine` from its wait loop. If the
  beat stops for 5 s the gateway halts new risk and cancels every working order (positions are kept). After
  `paper resume`, `paper decide --retry r1` resends the same decision under new order ids.
* **Freshness.** A daily order is accepted only while its decision's bar is still the newest data (before the next
  session's close), the backtest's own rule; quotes, when the broker has them, add the spread check.

### Exit criteria

| Criterion | Status |
|---|---|
| OMS conformance scenarios against the simulated venue (`quant paper conformance`) | 20/20 pass; the Node OMS runs the same files when it exists |
| Chaos: engine killed mid-order, gateway killed, broker connection dropped (fill events lost), every bus message duplicated, acks delayed past the timeout, 429s | all pass (`tests/test_chaos.py`): every run ends reconciled, with no duplicate orders, parity 100 % and **exactly the clean run's positions and cash** |
| Nightly parity 100 % identical to the shadow backtest | built; passes on synthetic paper runs; on a real paper account it is checked night by night |
| 2+ weeks of continuous paper trading with zero unreconciled mismatches | **not started**: needs the IB paper session (or the sim venue) running daily on your PC |

### Running it (Windows PowerShell)

1. Put a copy of the repo outside OneDrive, e.g. `C:\algo-trading`, with a venv there (`pip install -e engine[ib]` for
   the IB adapter). The paper commands refuse a state folder inside OneDrive.
2. Copy `engine/config/paper/paper_us_etf_ib.example.toml` to e.g. `C:\algo-paper\paper_us_etf.toml` (never into the
   repo) and set `[ib] account` to your **DU...** paper account id (the account's own cash is the capital). In TWS
   (paper login): Global Configuration -> API -> Settings: enable ActiveX and socket clients, port 7497, untick
   "Read-Only API", trusted IP 127.0.0.1.
3. `python -m quant fetch-yahoo --universe config/universe_us_etf.toml --out C:/algo-paper/data/yahoo`
4. `python -m quant paper init --config C:/algo-paper/paper_us_etf.toml`
5. Start the gateway and leave it running: `python -m quant paper gateway --config ...`. On its first connection it
   records what the account already holds as the baseline; keep the account flat or holding only universe symbols.
6. After each US close (08:00 IST works: the close is at 02:30 IST, the opening-auction cut-off at 19:58 IST): refresh the
   data, run `paper decide`, and `paper parity` afterwards. `infra/windows/register_paper_tasks.ps1` registers the gateway
   and both daily jobs as scheduled tasks (run it yourself; it changes your Task Scheduler).
7. Day to day: `paper status`, `paper forecast [--symbol X]`, `paper halt [--all] --reason ...`,
   `paper resume --reason ...`, `paper verify-ledger`.

Without an IB account, `broker = "sim"` (`paper_sim.example.toml`) runs the same pipeline against the simulated venue,
which settles at the next session's bar with the backtest's costs. That is also the way to paper-trade the INR crypto
configs, which IB can't trade.

### Mock runs on the simulated venue: crypto, NSE ETFs, your own NSE stocks

One state folder, config and gateway per run; each needs its own data folder. Examples in `engine/config/paper/`:

| Run | Copy to `C:\algo-paper\` | Data refresh (`fetch-yahoo --universe ... --out ...`) | Decide at |
|---|---|---|---|
| 8 INR crypto majors | `paper_crypto_sim.example.toml` | `config/universe_crypto_inr.toml` -> `data/crypto_inr` | daily, after 05:30 IST (00:00 UTC close) |
| NSE cash ETFs | `paper_nse_etf_sim.example.toml` | `config/universe_nse_etf.toml` -> `data/nse` | Mon-Fri evening, e.g. 18:00 IST |
| your NSE stocks | `paper_nse_stock_sim.example.toml` + `trend_nse_stock.example.toml` + `universe_nse_stock.example.toml` | your `universe_nse_stock.toml` -> `data/nse_stock` | Mon-Fri evening |

`paper decide` prints every symbol's trend forecast (-20 strong downtrend .. +20 strong uptrend; 10 is an
average-strength trend), its volatility, the position held and the target; `paper forecast --symbol BTC` shows one
symbol from the latest decision. The forecast is a trend-following signal, not a price prediction. The strategy is
long-only here, so a negative forecast means no position, and a symbol is capped at 15 % of the account (BTC 40 %).
Strategy A didn't pass promotion on NSE or crypto (M2), so treat a mock run as a test of the machinery and of
the signals' behaviour, not as evidence of an edge. For several runs on one PC, `register_paper_tasks.ps1` takes
`-Name` and `-Days` (examples in its header).

**Not yet tested against a real TWS session.** The IB adapter is tested against a fake IB object (paper guard, order and
event mapping, resends, rate errors, reconciliation queries). Its first real paper day is the real test: watch the first
`decide` and the next morning's fills, and compare `paper status` with TWS. The Redis bus has no test against a server
yet (the SQLite bus is the default). Which strategy to paper-trade is the owner's call: nothing passed promotion in M2.

### Known M3 simplifications

* Decisions are daily and orders are market-on-open (US) / market-on-close (NSE): the limit-chasing execution algorithm
  (blueprint §2.4) isn't built, so paper orders use the order types the backtest assumes.
* The gateway's fat-finger and ADV checks use the engine's reference values carried in the command (`risk_ref`); price,
  NAV and positions come from the broker. The Node gateway should compute its own references from market data.
* Weight-mode strategies (Strategy M riskband, H) carry no fat-finger reference, and their target sizes can exceed the
  gate's per-symbol caps: paper-trading v3 needs an explicit `[limits]` decision first. Strategy T is the same: a
  stop-sized entry can be up to 100 % of NAV in one name, which the default gate (15 % a symbol, 30 % an order) rejects.
* One strategy per paper account and state folder; the account may hold only that strategy's universe. A session with no
  recorded account snapshot (PC off) is derived from the previous snapshot plus booked fills, and flagged.
* The simulated venue ignores dividends, borrow and interest (the backtest charges them); IB books its own.
* Kill-switch layers L1–L4, the dashboard, alert routing and Postgres ledger tables are Milestone 4.

## Known simplifications

* Simulated breakers see close-to-close losses only: an intraday breach is acted on at the next fill, so the loss at a
  trip can exceed the threshold (gap risk).
* Correlation is a 252-session Ledoit-Wolf estimate on total-return returns, re-estimated every 21 sessions; vols are the
  strategy's own EWMA estimates. Stressed correlation pushes every pair halfway toward the sign that hurts the book.
* FDM/IDM are config values (1.15 / 1.5) unless calibrated; calibration is in-sample by construction, and the report splits IS/OOS.
* Constant margin rate (5.5 %) and borrow fee (0.30 %) — historical rates varied a lot.
* With $100k, the $1 minimum commission is the largest cost line; a min-trade-size rule is a candidate for M2 validation.
* Idle cash earns 0 in every market (pessimistic: an Indian liquid ETF earns ~6–7 %, US T-bills varied). NSE and crypto
  are long-only, unlevered.
* NSE holidays are not built in (they follow lunar calendars): weekdays are sessions, and gaps are judged against the other
  ETFs' trading days; add a `holidays_file` for strict checking. Weekend special sessions (Muhurat, Budget-day Saturdays)
  are dropped and reported.
* Fee rates are current defaults (exchange charges, STT, GST, TDS changed over time; TDS has its 2022-07-01 start date).
  Pre-tax throughout: Indian 30 % crypto tax, STCG/LTCG and US taxes are not modelled.
* Crypto settles on a 00:00 UTC close; Indian-venue minimum order sizes are not enforced.

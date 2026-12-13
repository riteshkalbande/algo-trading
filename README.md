# algo-trading — M1 deterministic backtester + Strategy A (trend); M2 risk engine, regime, Strategy B, validation; crypto trend presets

Blueprint: [ARCHITECTURE_AND_STRATEGIES.md](ARCHITECTURE_AND_STRATEGIES.md). M1 choices: **15 % vol target**, CSV loader +
optional free Yahoo fetch, Postgres/Timescale via docker-compose (file results by default), and three markets, each a
**separate backtest in its own currency** (combining them with FX is the M2 allocator's job):

| Market | Config | Instruments | Rules |
|---|---|---|---|
| US ETFs (USD) | `trend_us_etf.toml` | 17 ETFs | long/short, ≤ 2× gross, US commission + SEC fee, next-open fills |
| NSE cash ETFs (INR) | `trend_nse_etf.toml` | 11 ETFs | long-only (no overnight cash shorts), ≤ 1×, STT/stamp/exchange/SEBI/GST/DP, next-close fills |
| Crypto, Indian venue (INR) | `trend_crypto_inr.toml` | 8 coins vs INR | spot long-only, ≤ 1×, 0.2 % taker + GST, 1 % TDS on sells from 2022-07-01, 24×7 / 365-day year |

Backtest only. Nothing here connects to a broker or places orders.

## Layout

```
contracts/schemas/     Bar, OrderCommand, OrderEvent, Fill, Decision, BacktestRun, RiskLimits (JSON Schema, decimals as strings)
infra/                 docker-compose.yml (Timescale pg16, 127.0.0.1:55432) + migrations 0001-0003
engine/src/quant/
  core/                SimClock, event queue, PointInTimeView (raises on look-ahead), Decimal money, canonical hashing,
                       detmath.py (exp / log / normal CDF and quantile without libm, so results match across machines)
  data/                XNYS / XNSE / 24x7 calendars, CSV loader, causal total-return series, snapshot hash,
                       synthetic data, Yahoo fetch + logged vendor-artifact repairs (repair.py)
  features/            EWMA vol (+ long-run blend), EMA/EWMAC, TSMOM, continuous breakout, volume thrust (research only)
  strategies/trend/    Strategy A: 4 EWMAC speeds + 12m TSMOM, scaled to E|F|=10, capped ±20, FDM; presets.py:
                       baseline / v2_fast (EWMAC 4/16..32/128) / v3_breakout (+ 20- and 40-day breakouts)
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
                       compare.py (latest signals of the three presets side by side, with their backtests)
  persistence/pg.py    migrate / load snapshot / register run (optional psycopg)
engine/config/         universe + run configs (TOML)
engine/tests/          131 tests: golden, look-ahead, hand-computed fixtures, fee schedules, TDS, lots, repairs, accounting,
                       risk engine (Ledoit-Wolf vs the paper's formula, breakers, gate, 5 000-scenario property test),
                       regime (HMM look-ahead exit test), Strategy B, validation statistics, two-sleeve engine,
                       trend presets and compare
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
python -m quant backtest --config config/trend_crypto_btc.toml --preset v3_breakout   # needs a matching calibration
python -m quant validate --config config/trend_us_etf.toml        # promotion report (about 12 backtests)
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

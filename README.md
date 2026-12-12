# algo-trading — M1 deterministic backtester + Strategy A (trend), M2 risk engine (in progress)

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
  core/                SimClock, event queue, PointInTimeView (raises on look-ahead), Decimal money, canonical hashing
  data/                XNYS / XNSE / 24x7 calendars, CSV loader, causal total-return series, snapshot hash,
                       synthetic data, Yahoo fetch + logged vendor-artifact repairs (repair.py)
  features/            EWMA vol (+ long-run blend), EMA/EWMAC, TSMOM
  strategies/trend/    Strategy A: 4 EWMAC speeds + 12m TSMOM, scaled to E|F|=10, capped ±20, FDM
  portfolio/           sizing.py: vol-targeted N*, 10 % no-trade buffer, gross scaling
                       covariance.py: Ledoit-Wolf constant-correlation shrinkage, stressed correlation, σ_p, IDM
                       allocator.py: sleeve risk budgets, quarter-Kelly cap, pair-correlation cut, portfolio vol control
  risk/ (M2)           limits.py (owner's limits), breakers.py (simulated circuit breakers), constrain.py (target
                       shaping), gate.py (independent pre-trade gate the M3 OMS and Node gateway will call)
  execution/           cost model v1 with fee schedules us_equity / nse_equity_delivery / crypto_spot (spread, √-impact,
                       borrow, margin interest common), TDS receivable, SimBroker (no fills on zero-volume sessions)
  backtest/            event engine, metrics, manifest, report writer, calibration (training window only), runner
  persistence/pg.py    migrate / load snapshot / register run (optional psycopg)
engine/config/         universe + run configs (TOML)
engine/tests/          90 tests: golden, look-ahead, hand-computed fixtures, fee schedules, TDS, lots, repairs, accounting,
                       risk engine (Ledoit-Wolf vs the paper's formula, breakers, gate, 5 000-scenario property test)
data/                  CSV data (synthetic/ generated; yahoo/, nse/, crypto_inr/ when fetched)
```

The engine uses only the Python standard library (3.12+). That's on purpose: pure-Python `+ - * / sqrt` is bit-identical on
every IEEE-754 machine, which is what makes byte-identical results possible.

## Commands (from `engine/`)

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -t .                       # full suite, ~12 s
python -m quant synth --out ../data/synthetic                    # seeded synthetic data
python -m quant backtest --config config/trend_synthetic.toml    # -> results/<run_id>/
python -m quant fetch-yahoo --universe config/universe_us_etf.toml --out ../data/yahoo
python -m quant fetch-yahoo --universe config/universe_nse_etf.toml --out ../data/nse --start 2002-01-01
python -m quant fetch-yahoo --universe config/universe_crypto_inr.toml --out ../data/crypto_inr --start 2014-01-01
python -m quant backtest --config config/trend_us_etf.toml        # or trend_nse_etf.toml / trend_crypto_inr.toml
python -m quant backtest --config config/trend_us_etf.toml --cost-multiplier 2    # 2x cost stress
python -m quant reproduce results/<run_id> --config config/trend_us_etf.toml      # re-run, compare hash
python -m quant calibrate --config config/trend_us_etf.toml --train-end 2012-12-31 --out config/calibration/trend_2012.json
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

## Milestone 2 — risk engine (built 2026-12-12; rest of M2 still to do)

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

Still to do for M2 (blueprint §4): regime module (vol percentile, breadth, forward-filtered HMM), Strategy B (stat arb),
the validation suite (walk-forward, purged K-fold + embargo, CPCV, deflated Sharpe, PBO, plateau scans, crisis replays)
and promotion reports. Cross-market allocation with FX waits for those too.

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

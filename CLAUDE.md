# CLAUDE.md

Multi-strategy systematic trading platform. The plan is [ARCHITECTURE_AND_STRATEGIES.md](ARCHITECTURE_AND_STRATEGIES.md)
(strategies A–E, milestones M1–M5); how to run things and current results are in [README.md](README.md).

**Status:** Milestone 1 done (deterministic backtester + Strategy A trend, three markets as separate backtests: US ETFs
in USD, NSE cash ETFs in INR, crypto on an Indian venue in INR). Milestone 2 done: risk engine (limits, simulated
circuit breakers, Ledoit-Wolf vol control, allocator, pre-trade gate), regime module (vol percentile, breadth,
correlation, forward-filtered HMM), Strategy B (cointegrated ETF pairs, US only), multi-sleeve engine, validation suite
(CPCV, walk-forward, DSR, PBO, plateau, crisis replays) and a promotion report per strategy in `research/promotion/`.
Nothing is promoted. Crypto research (2026-12-13): Strategy A presets `baseline` / `v2_fast` / `v3_breakout`
(`strategies/trend/presets.py`, compared with `quant compare`); BTC per-symbol cap 40 % (owner's decision). Strategy H (daily/weekly/monthly expected moves traded only past
a cost + tax hurdle, `strategies/horizon/`, Indian after-tax ledger `backtest/tax.py`) failed its pre-registered test
(`research/hypotheses/H_horizon_hurdle.md`). Strategy M (BTC risk-band DCA, `strategies/riskband/`, `quant riskband`)
lost to plain DCA after tax (`research/hypotheses/M_riskband_dca.md`); v2 (Coin Metrics on-chain score, `riskband_crypto_btc_v2.toml`) beat DCA per cycle but failed over the whole period (`M_riskband_v2.md`). v3 is **frozen** (2026-12-14) for a forward test only (`M_riskband_v3.md`, weekly `research/scripts/riskband_forward.py`): never edit its config or `strategies/riskband/strategy.py` in a way that changes `FrozenV3Test`'s hashes; write v4 instead. M3 built (2026-12-14, branch `m3-paper-trading`): Python OMS + ledger, gateway (independent gate,
rate limiter, reconciler, watchdog, halts), SQLite/Redis bus, simulated venue, IB paper adapter, paper runner that
replays the unchanged backtest engine against the real account, nightly parity, 20 conformance scenarios, chaos tests.
Its exit criterion of 2+ weeks continuous paper trading is the owner's run (README "Milestone 3"); the IB adapter is
untested against a real TWS session. Which strategy to paper-trade is still the owner's call. M4–M5 not started.
Strategy T (trendline break-and-retest, `strategies/trendline/`, `risk/stop_sizing.py`, 2026-12-15) was pre-registered
(`research/hypotheses/T_trendline_break_retest.md`, 6 trials) and **failed** it on 2026-12-15 (NSE positive only at 1×
costs, drawdown worse than buy-and-hold; US loses): dropped, any redesign is T v2. Its parameters are
`TrendlineConfig`'s defaults, fixed before testing. It sizes from its stop, so it runs with `[risk] enabled = false`.

## Hard rules

- **Never place real trades or connect to a live broker account.** Going live is the owner's action, not Claude's.
- **M3 (paper trading) inputs already answered:** broker = Interactive Brokers (paper account), OMS state machine in
  Python first, the risk limits in each config's `[risk]` table, hosting = the owner's own PC (run from a folder outside
  OneDrive), and the paper capital (kept out of this public repo). Still to ask before going live: the canary size.
  Open point: how BTC would be traded for an Indian resident (the crypto configs model an INR venue, not IB).
- **Never commit market data or results.** `data/*` (except `data/README.md`) and `engine/results/` are git-ignored:
  vendor data isn't ours to redistribute, and the fetch commands rebuild it. The repo is public.
- No secrets or personal details in the repo. The compose file's DB password is a local-only dev default overridable via
  `ALGO_DB_PASSWORD`; real credentials go in an untracked `.env`.
- Don't run the live system from the OneDrive folder (blueprint §5.6). The paper runner refuses a state folder inside it.
- Paper configs with account ids or capital live outside the repo (or as git-ignored `engine/config/paper/*.local.toml`).
  `brokers/ib.py`'s paper guard (ports 7497/4002 only, `DU` accounts only) must never be loosened.
- Paper decisions must stay byte-identical to the backtest: the strategy code is shared, only the broker is swapped
  (`ReplayBroker`). `tests/test_paper.py` (shadow backtest, parity) and `tests/test_chaos.py` guard this; keep them passing.
- The order state machine is `contracts/oms_transitions.json` and `contracts/scenarios/`: change the contract and the
  scenarios together, never the OMS alone (the Node port runs the same files).

## Determinism (what keeps results byte-identical across machines)

- The engine uses **only the Python standard library** (3.12+). Don't add numpy/pandas to the results path; optional
  extras (`db`, `dev`, `ib`, `redis`) must stay optional (imported lazily, only when configured).
- Results-path float math is limited to `+ - * / sqrt`; `pow` appears only in CAGR, rounded to 8 dp. Money is `Decimal`,
  quantised to 6 dp with ROUND_HALF_EVEN. Hash with `quant.core.hashing` (canonical JSON).
- No wall-clock time, randomness without the manifest seed, or dict/set ordering in anything that's hashed.
- Line endings are LF (`.gitattributes`); `code_hash` normalises CRLF anyway.
- `[risk] enabled = false` must stay byte-identical to M1 (`tests/golden/synthetic_trend_m1.sha256`): add M2 output
  fields only on the risk-enabled path. The regime module is opt-in (`[regime] enabled = true`), so configs without
  it keep the M2 golden.
- `math.exp`/`log`/`erf`/`pow` are libm-dependent: in the results path use `quant.core.detmath` instead.
- Any change to engine behaviour changes the golden fingerprint. If the change is intended, regenerate it with
  `QUANT_UPDATE_GOLDEN=1` and say so in the commit; if not, the failing golden test is a bug.

## Timing and data rules

- A bar is visible only at its close. A decision on session t's close fills at t+1's open (`next_open`) or close
  (`next_close`, used for NSE). `PointInTimeView` raises `LookAheadError`; never work around it.
- Signals use the causal total-return index (`bar.tr`); fills, sizing and mark-to-market use raw prices.
- No fills on zero-volume sessions (orders expire).
- Calibration uses the training window only. Every backtest appends to `results/_trial_log.jsonl`: report results with
  their trial count, and treat sub-period and cost-stress numbers as more important than the headline Sharpe.
- New strategies: write `research/hypotheses/<id>.md` before the first backtest. A strategy that fails its promotion
  report is dropped, not tuned until it passes (blueprint M2 exit rule).
- The regime detector is forward-only (filtered, never smoothed; refits use trailing data). `tests/test_regime.py`
  checks that truncating data after t leaves every state up to t unchanged: keep it passing.
- Vendor-data fixes belong in `quant/data/repair.py` at ingestion, and every repair must be logged in `_fetch_log.json`.

## Commands (from `engine/`, PowerShell)

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -t .          # 225 tests, ~110 s; run before every commit
python -m quant backtest --config config/trend_us_etf.toml   # also trend_nse_etf.toml, trend_crypto_inr.toml
python -m quant backtest --config config/trend_us_etf.toml --cost-multiplier 2
python -m quant backtest --config config/statarb_us_etf.toml        # Strategy B; also portfolio_us_etf.toml (A+B)
python -m quant validate --config config/trend_us_etf.toml          # promotion report, ~12 backtests, minutes
python -m quant compare --config config/trend_crypto_btc.toml       # baseline vs v2_fast vs v3_breakout signals
python -m quant horizon --config config/horizon_crypto_btc.toml     # Strategy H calls vs hurdle (+ crypto_inr/nse_etf/us_etf)
python -m quant riskband --config config/riskband_crypto_btc.toml   # Strategy M score + band DCA vs plain DCA vs lump sum
python -m quant fetch-coinmetrics   # BTC on-chain history for Strategy M v2/v3 (CC BY-NC: research only, never commit)
python -m quant riskband --config config/riskband_crypto_btc_v3.toml   # frozen v3: today's call
python ../research/scripts/riskband_forward.py     # weekly after Sunday's close + data refresh: v3 forward-test log
python -m quant calibrate --config X --preset v2_fast --train-end D --out config/calibration/Y.json
python -m quant paper conformance                 # M3: 20 OMS scenarios against the simulated venue
python -m quant paper decide --config C:/algo-paper/<x>.toml   # also init, gateway, status, forecast, halt, resume, parity, verify-ledger
```

A preset changes the rule set, so it needs its own calibration: `load_config` refuses a calibration file without
scalars for every rule (`--preset` on `backtest` / `calibrate`; `compare` calibrates each preset itself).

Fetching data, the optional Postgres setup and `reproduce` are in the README. The cross-OS check runs the suite in a
`python:3.12-slim` container and must match the same golden.

## Code layout

`engine/src/quant/`: `core` (clock, events, point-in-time view, money, hashing), `data` (calendars XNYS/XNSE/24x7,
loader, Yahoo fetch, Coin Metrics fetch, repair), `features`, `strategies/trend` (+ `presets.py`), `strategies/horizon` (Strategy H, weight-mode `Forecast.target_weight`, risk
engine off), `strategies/riskband` (Strategy M, exact `Forecast.target_qty`), `strategies/trendline` (Strategy T, stop-sized `target_qty`), `strategies/statarb` (pairs, Engle-Granger null table
fixture), `regime` (detector, HMM), `portfolio` (sizing, covariance, allocator), `risk` (limits, breakers, constrain,
gate), `validation` (stats, cv, promote), `execution` (cost schedules
us_equity / nse_equity_delivery / crypto_spot, SimBroker with TDS receivable), `backtest` (+ `compare.py`, `tax.py`), `persistence/pg.py`, and M3's `oms` (states, ledger, order manager, rate limiter,
reconcile), `brokers` (adapter base, `sim.py` venue with fault injection, `ib.py`) and `runtime` (bus, gateway, paper
runner, parity, conformance scenarios, `quant paper` CLI). Research
scripts (event studies, variant and volatility experiments) are in `research/scripts/`; their outputs stay uncommitted.
Market and run settings live in `engine/config/*.toml`; contracts shared with the future Node gateway are in
`contracts/schemas/`, `contracts/oms_transitions.json` and `contracts/scenarios/`.

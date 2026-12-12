# CLAUDE.md

Multi-strategy systematic trading platform. The plan is [ARCHITECTURE_AND_STRATEGIES.md](ARCHITECTURE_AND_STRATEGIES.md)
(strategies A–E, milestones M1–M5); how to run things and current results are in [README.md](README.md).

**Status:** Milestone 1 done (deterministic backtester + Strategy A trend, three markets as separate backtests: US ETFs
in USD, NSE cash ETFs in INR, crypto on an Indian venue in INR). M2 in progress: the risk engine is built (limits,
simulated circuit breakers, Ledoit-Wolf vol control, allocator, pre-trade gate); regime module, Strategy B and the
validation suite are not. M3–M5 not started.

## Hard rules

- **Never place real trades or connect to a live broker account.** Going live is the owner's action, not Claude's.
- **Before starting M3** (paper trading), ask the owner for: capital / canary size and hosting. Don't guess these.
  Already answered: broker = Interactive Brokers (paper account), OMS state machine in Python first, and the risk limits
  now in each config's `[risk]` table.
- **Never commit market data or results.** `data/*` (except `data/README.md`) and `engine/results/` are git-ignored:
  vendor data isn't ours to redistribute, and the fetch commands rebuild it. The repo is public.
- No secrets or personal details in the repo. The compose file's DB password is a local-only dev default overridable via
  `ALGO_DB_PASSWORD`; real credentials go in an untracked `.env`.
- Don't run the live system from the OneDrive folder (blueprint §5.6).

## Determinism (what keeps results byte-identical across machines)

- The engine uses **only the Python standard library** (3.12+). Don't add numpy/pandas to the results path; optional
  extras (`db`, `dev`) must stay optional.
- Results-path float math is limited to `+ - * / sqrt`; `pow` appears only in CAGR, rounded to 8 dp. Money is `Decimal`,
  quantised to 6 dp with ROUND_HALF_EVEN. Hash with `quant.core.hashing` (canonical JSON).
- No wall-clock time, randomness without the manifest seed, or dict/set ordering in anything that's hashed.
- Line endings are LF (`.gitattributes`); `code_hash` normalises CRLF anyway.
- `[risk] enabled = false` must stay byte-identical to M1 (`tests/golden/synthetic_trend_m1.sha256`): add M2 output
  fields only on the risk-enabled path.
- Any change to engine behaviour changes the golden fingerprint. If the change is intended, regenerate it with
  `QUANT_UPDATE_GOLDEN=1` and say so in the commit; if not, the failing golden test is a bug.

## Timing and data rules

- A bar is visible only at its close. A decision on session t's close fills at t+1's open (`next_open`) or close
  (`next_close`, used for NSE). `PointInTimeView` raises `LookAheadError`; never work around it.
- Signals use the causal total-return index (`bar.tr`); fills, sizing and mark-to-market use raw prices.
- No fills on zero-volume sessions (orders expire).
- Calibration uses the training window only. Every backtest appends to `results/_trial_log.jsonl`: report results with
  their trial count, and treat sub-period and cost-stress numbers as more important than the headline Sharpe.
- Vendor-data fixes belong in `quant/data/repair.py` at ingestion, and every repair must be logged in `_fetch_log.json`.

## Commands (from `engine/`, PowerShell)

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -t .          # 90 tests, ~12 s; run before every commit
python -m quant backtest --config config/trend_us_etf.toml   # also trend_nse_etf.toml, trend_crypto_inr.toml
python -m quant backtest --config config/trend_us_etf.toml --cost-multiplier 2
```

Fetching data, the optional Postgres setup and `reproduce` are in the README. The cross-OS check runs the suite in a
`python:3.12-slim` container and must match the same golden.

## Code layout

`engine/src/quant/`: `core` (clock, events, point-in-time view, money, hashing), `data` (calendars XNYS/XNSE/24x7,
loader, Yahoo fetch, repair), `features`, `strategies/trend`, `portfolio` (sizing, covariance, allocator), `risk`
(limits, breakers, constrain, gate), `execution` (cost schedules
us_equity / nse_equity_delivery / crypto_spot, SimBroker with TDS receivable), `backtest`, `persistence/pg.py`.
Market and run settings live in `engine/config/*.toml`; contracts shared with the future Node gateway are in
`contracts/schemas/`.

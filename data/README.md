# data/

Not committed. Rebuild from `engine/` with `$env:PYTHONPATH = "src"`:

```powershell
python -m quant synth --out ../data/synthetic
python -m quant fetch-yahoo --universe config/universe_us_etf.toml --out ../data/yahoo
python -m quant fetch-yahoo --universe config/universe_nse_etf.toml --out ../data/nse --start 2002-01-01
python -m quant fetch-yahoo --universe config/universe_crypto_inr.toml --out ../data/crypto_inr --start 2014-01-01
python -m quant fetch-yahoo --universe config/universe_us_wide.toml --out ../data/yahoo_us_wide   # Strategy B / A+B
```

`crypto_btc_10y/` is a trimmed copy of `crypto_inr/BTC.csv` from 2015-12-12 to 2026-12-11 (plus an empty
`BTC.actions.csv`), used only by `trend_crypto_btc_1y.toml` so that its calibration window is exactly ten years. Rebuild
it by copying those rows; `trend_crypto_btc.toml` reads `crypto_inr/` directly, so a normal fetch keeps it current.

Each fetch writes `_fetch_log.json` with row counts, splits and every vendor-artifact repair applied. A re-fetch on a
later day produces a different data snapshot hash, so backtest run ids change with it.

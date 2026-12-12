# data/

Not committed. Rebuild from `engine/` with `$env:PYTHONPATH = "src"`:

```powershell
python -m quant synth --out ../data/synthetic
python -m quant fetch-yahoo --universe config/universe_us_etf.toml --out ../data/yahoo
python -m quant fetch-yahoo --universe config/universe_nse_etf.toml --out ../data/nse --start 2002-01-01
python -m quant fetch-yahoo --universe config/universe_crypto_inr.toml --out ../data/crypto_inr --start 2014-01-01
```

Each fetch writes `_fetch_log.json` with row counts, splits and every vendor-artifact repair applied. A re-fetch on a
later day produces a different data snapshot hash, so backtest run ids change with it.

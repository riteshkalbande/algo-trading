"""Strategy A presets allowed to use up to 100 % of the account in BTC, against holding 100 % BTC.

Owner's question (2026-12-13): how do the strategies compare with 100 % BTC over the last 10 years? To let them hold
that much, the risk engine is switched off (no 10 % drawdown halt, no 3 % daily halt, no 1 % position-risk limit,
no per-symbol cap); spot, long-only, gross <= 100 %. Two sizings per preset:
  scaled    vol target 67 % (BTC's own average vol): a forecast of +10 holds ~100 % at average vol, less when
            BTC is more volatile than usual, capped at 100 %
  all-in    vol target 500 %: any forecast above ~+1.5 saturates at 100 %, flat at 0 or below (in or out). The
            no-trade band is 10 % of the *uncapped* average position, which at this target is ~7.5x NAV, so
            buffer_frac is scaled by 0.67/5 to keep the band at ~10 % of a 100 % position (without this the
            strategy never sells)
Costs as configured (0.2 % fee + GST, spread, impact; 1 % TDS on sells as a receivable).
Usage (from engine/, PYTHONPATH=src): python ../research/scripts/btc_full_size.py <out.json>
"""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

from quant.backtest.calibrate import calibrate
from quant.backtest.compare import with_calibration
from quant.backtest.config import load_config
from quant.backtest.runner import run_backtest

ENGINE = Path(__file__).resolve().parents[2] / "engine"
CONFIG = ENGINE / "config/trend_crypto_btc.toml"
SIZINGS = {"scaled": (0.67, 0.10), "all-in": (5.0, 0.10 * 0.67 / 5.0)}


def main(out_path: str) -> None:
    out = {}
    for preset in ("baseline", "v2_fast", "v3_breakout"):
        cfg = load_config(CONFIG, {"preset": preset, "no_calibration": True, "risk_enabled": False})
        cal = None
        for name, (vt, buf) in SIZINGS.items():
            if cal is None:
                data_end = None  # calibrate on all data to the latest bar, as `quant compare` does
                from quant.data.loader import load_market_data
                data = load_market_data(cfg.data_dir, cfg.universe)
                data_end = max(b.session for b in data.bars["BTC"])
                cal = calibrate(cfg, data_end)
            c = with_calibration(cfg, cal)
            c = replace(c, sizing=replace(c.sizing, vol_target=vt, buffer_frac=buf, max_gross_leverage=1.0),
                        run=replace(c.run, name=f"A_btc_fullsize_{name}"))
            ro = run_backtest(c, ENGINE / "results")
            out[f"{preset}|{name}"] = {"run_id": ro.manifest["run_id"], "fills": len(ro.result.fills),
                                       "metrics": ro.metrics["full"]}
            m = ro.metrics["full"]
            print(f"{preset:12s} {name:7s} total {m['total_return']*100:+9.0f}%  CAGR {m['cagr']*100:5.1f}%  "
                  f"Sharpe {m['sharpe']:.2f}  maxDD {m['max_drawdown']*100:6.1f}%  fills {len(ro.result.fills)}", flush=True)
    Path(out_path).write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1])

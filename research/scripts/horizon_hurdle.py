"""Pre-registered comparison for Strategy H (research/hypotheses/H_horizon_hurdle.md).

For one config: hurdle multiple m = 1.0 (primary), 0 (no hurdle, no tax term), 1.5 and 2.0; plus buy-and-hold.
Usage (from engine/, PYTHONPATH=src): python ../research/scripts/horizon_hurdle.py <config.toml> <out.json>
"""

from __future__ import annotations

import collections
import json
import sys
from pathlib import Path

from quant.backtest.config import load_config
from quant.backtest.runner import run_backtest

ENGINE = Path(__file__).resolve().parents[2] / "engine"
MULTS = (1.0, 0.0, 1.5, 2.0)


def main(config: str, out_path: str) -> None:
    out = {}
    for m in MULTS:
        ro = run_backtest(load_config(Path(config), {"horizon_hurdle_mult": m}), ENGINE / "results")
        acts, trig = collections.Counter(), collections.Counter()
        for d in ro.result.decisions:
            for ins in d["instruments"].values():
                f = ins["features"]
                a = f.get("hz.action", 0.0)
                if a:
                    acts["entries" if a > 0 else "exits"] += 1
                    for h in ("daily", "weekly", "monthly"):
                        if f[f"hz.fire_{h}"] == a:
                            trig[h] += 1
        full = ro.metrics["full"]
        out[str(m)] = {"run_id": ro.manifest["run_id"], "fills": len(ro.result.fills), "actions": dict(acts),
                       "triggers": dict(trig), "pre_tax": {k: full.get(k) for k in ("total_return", "cagr", "sharpe",
                       "max_drawdown", "turnover_ann", "cost_drag_bps_ann")}, "after_tax": ro.metrics.get("after_tax")}
        out["buy_and_hold"] = ro.metrics.get("buy_and_hold")
        a = ro.metrics.get("after_tax", {})
        print(f"{Path(config).stem} m={m}: fills {len(ro.result.fills)} pre-tax {full['total_return']*100:+.0f}% "
              f"after-tax liquidated {a.get('final_after_tax_liquidated')} tax paid {a.get('tax_paid')}", flush=True)
    Path(out_path).write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])

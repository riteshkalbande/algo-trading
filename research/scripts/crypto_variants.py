"""Run the pre-registered Strategy A crypto variants (research/hypotheses/A_trend_crypto_variants.md).

For each universe (BTC alone; the 8-coin crypto set) and each variant V0-V6:
  full   calibrate on data to 2025-12-11, trade 2016-12-12 .. 2025-12-11, at 1x and 2x costs
  wf     calibrate on data to 2020-12-11 only, trade 2020-12-12 .. 2025-12-11 (scalars out of sample)
  seen   calibrate to 2025-12-11, trade 2025-12-12 .. 2026-12-11 (the year that motivated the variants)
Every backtest is a logged trial. Writes a JSON summary to the given path.
Usage (from engine/, PYTHONPATH=src):  python ../research/scripts/crypto_variants.py <universe: btc|all> <out.json>
"""

from __future__ import annotations

import datetime as dt
import json
import math
import sys
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from quant.backtest.calibrate import calibrate
from quant.backtest.config import load_config
from quant.backtest.runner import run_backtest

ENGINE = Path(__file__).resolve().parents[2] / "engine"
CONFIGS = {"btc": ENGINE / "config/trend_crypto_btc_1y.toml", "all": ENGINE / "config/trend_crypto_inr.toml"}
D = dt.date.fromisoformat

FAST = ((4, 16), (8, 32), (16, 64), (32, 128))
VARIANTS = {
    "V0 baseline": {},
    "V1 rule floor": {"rule_floor": True},
    "V2 fast speeds": {"speeds": FAST},
    "V3 + breakout": {"breakouts": (20, 40)},
    "V4 = V1+V2+V3": {"rule_floor": True, "speeds": FAST, "breakouts": (20, 40)},
    "V5 = V0 + thrust R": {"thrust": True},
    "V6 = V4 + thrust R": {"rule_floor": True, "speeds": FAST, "breakouts": (20, 40), "thrust": True},
}
WINDOWS = {
    "full": (D("2025-12-11"), D("2016-12-12"), D("2025-12-11"), 1),
    "full_2x": (D("2025-12-11"), D("2016-12-12"), D("2025-12-11"), 2),
    "wf": (D("2020-12-11"), D("2020-12-12"), D("2025-12-11"), 1),
    "seen": (D("2025-12-11"), D("2025-12-12"), D("2026-12-11"), 1),
}


def stats(equity: list[dict], ppy: int = 365) -> dict:
    nav = [float(e["nav"]) for e in equity]
    rets = [nav[i] / nav[i - 1] - 1.0 for i in range(1, len(nav))]
    n = len(rets)
    mu = sum(rets) / n
    sd = math.sqrt(sum((r - mu) ** 2 for r in rets) / (n - 1))
    peak, mdd = nav[0], 0.0
    for x in nav:
        peak = max(peak, x)
        mdd = min(mdd, x / peak - 1.0)
    thirds = []
    for k in range(3):
        part = rets[k * n // 3:(k + 1) * n // 3]
        m = sum(part) / len(part)
        s = math.sqrt(sum((r - m) ** 2 for r in part) / (len(part) - 1))
        thirds.append(round(m / s * math.sqrt(ppy), 2) if s > 0 else 0.0)
    gross = [float(e["gross"]) / float(e["nav"]) for e in equity]
    bench = [e["bench_tr"] for e in equity if e["bench_tr"] is not None]
    return {
        "total_return": round(nav[-1] / nav[0] - 1.0, 4),
        "ann_return": round((nav[-1] / nav[0]) ** (ppy / n) - 1.0, 4),
        "sharpe": round(mu / sd * math.sqrt(ppy), 3) if sd > 0 else 0.0,
        "ann_vol": round(sd * math.sqrt(ppy), 4),
        "max_dd": round(mdd, 4),
        "thirds_sharpe": thirds,
        "avg_exposure": round(sum(gross) / len(gross), 4),
        "max_exposure": round(max(gross), 4),
        "time_in_market": round(sum(1 for g in gross if g > 0.005) / len(gross), 4),
        "bench_return": round(bench[-1] / bench[0] - 1.0, 4) if bench else None,
        "sessions": n,
    }


def main(which: str, out_path: str) -> None:
    base = load_config(CONFIGS[which])
    cal_cache: dict = {}
    out: dict = {}
    for vname, ov in VARIANTS.items():
        trend = replace(base.trend, **ov)
        if "speeds" in ov:  # placeholder scalars for new speeds; calibration replaces them
            trend = replace(trend, ewmac_scalars={**trend.ewmac_scalars, "4_16": 7.5})
        for wname, (train_end, start, end, mult) in WINDOWS.items():
            key = (vname, train_end)
            if key not in cal_cache:
                cal_cache[key] = calibrate(replace(base, trend=trend), train_end)
            cal = cal_cache[key]
            t = replace(trend, ewmac_scalars=cal["ewmac_scalars"], tsmom_scalar=cal["tsmom_scalar"], fdm=cal["fdm"],
                        breakout_scalars=cal.get("breakout_scalars", {}))
            cfg = replace(base, trend=t, sizing=replace(base.sizing, idm=cal["idm"]), calibration=cal,
                          run=replace(base.run, name=f"A_crypto_variant_{which}", start=start, end=end, train_end=train_end),
                          costs=replace(base.costs, multiplier=Decimal(mult)))
            ro = run_backtest(cfg, out_root=ENGINE / "results")
            s = stats(ro.result.equity)
            s["fills"] = len(ro.result.fills)
            s["costs"] = round(float(sum(ro.result.cost_totals.values())), 2) if ro.result.cost_totals else None
            s["run_id"] = ro.manifest.get("run_id")
            s["fdm"], s["idm"] = cal["fdm"], cal["idm"]
            out.setdefault(vname, {})[wname] = s
            print(f"{which} {vname:22s} {wname:8s} SR {s['sharpe']:+.2f} ret {s['total_return']*100:+7.1f}% "
                  f"DD {s['max_dd']*100:6.1f}% expo {s['avg_exposure']*100:5.1f}% thirds {s['thirds_sharpe']} "
                  f"bench {s['bench_return']*100 if s['bench_return'] is not None else float('nan'):+.0f}%", flush=True)
    Path(out_path).write_text(json.dumps(out, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])

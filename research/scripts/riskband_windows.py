"""Fresh-start windows for Strategy M: each BTC cycle (low to low), every 1 January, and the whole period.

v1 (price-only score from the venue's INR bars, data from 2014-09) and v2 (Coin Metrics USD price from 2010 + MVRV-Z
and Puell, one-day lag) are run with the pre-registered trading rules ("band") and with the owner's assumption that all
cash is in by the time the score reaches 0.5 in the first cycle ("band_first"), against buy-and-hold and plain weekly
DCA through the same engine, costs and Indian tax ledger. Specs: research/hypotheses/M_riskband_dca.md (owner's
comparison) and M_riskband_v2.md.

Cycle ends are the bear-market lows in the data (an all-time high followed by a >= 60 % fall; lowest close before the
next all-time high). The last one, 2026-12-05, is only the low so far. v1's score exists only from 2016-09, so its
cycle 1 starts on 2016-10-01.

Usage (from engine/, PYTHONPATH=src): python ../research/scripts/riskband_windows.py <out.json>
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from dataclasses import replace
from multiprocessing import Pool
from pathlib import Path

from quant.backtest.config import load_config
from quant.backtest.runner import run_backtest

CONFIGS = {
    "v1": Path(__file__).resolve().parents[2] / "engine" / "config" / "riskband_crypto_btc.toml",
    "v2": Path(__file__).resolve().parents[2] / "engine" / "config" / "riskband_crypto_btc_v2.toml",
}
D = dt.date
LOWS = [D(2015, 1, 14), D(2018, 12, 15), D(2022, 11, 21), D(2026, 12, 5)]
LAST = D(2026, 12, 11)
MODES = {
    "band": {"riskband_mode": "riskband"},
    "band_first": {"riskband_mode": "riskband", "riskband_deploy_by_half": "first"},
    "hold": {"riskband_mode": "lump_sum"},
    "dca": {"riskband_mode": "plain_dca"},
}
# The owner's chart (2026-12-13 screenshot), read by eye: approximate, +-0.05
CHART = {"2017-01-01": 0.35, "2017-06-15": 0.60, "2017-09-01": 0.68, "2017-12-16": 0.98, "2018-06-01": 0.25,
         "2018-12-15": 0.00, "2019-06-26": 0.52, "2020-03-13": 0.20, "2020-12-31": 0.65, "2021-04-14": 0.90,
         "2021-11-08": 0.60, "2022-11-21": 0.06, "2023-06-01": 0.30, "2024-03-13": 0.60, "2024-12-17": 0.55,
         "2025-10-06": 0.48, "2026-12-11": 0.081}


def cycle_end(start: dt.date) -> dt.date:
    return next((t for t in LOWS if t > start), LAST)


def run(job):
    key, version, mode, start, end = job
    cfg = load_config(CONFIGS[version], MODES[mode])
    cfg = replace(cfg, run=replace(cfg.run, start=start, end=end))
    ro = run_backtest(cfg, None)
    at = ro.metrics["after_tax"]
    eq = ro.result.equity
    return key, f"{version}_{mode}" if mode.startswith("band") else mode, {
        "start": str(start), "end": str(eq[-1]["session"]),
        "pre_tax": at["final_pre_tax"] / at["start_value"] - 1.0,
        "after_tax": at["final_after_tax_liquidated"] / at["start_value"] - 1.0,
        "max_dd": ro.metrics["full"]["max_drawdown"],
        "avg_in_btc": sum(float(e["gross"]) / float(e["nav"]) for e in eq) / len(eq),
        "sells": sum(f.side == "SELL" for f in ro.result.fills),
        "score_at_start": next((d["instruments"]["BTC"]["features"]["rm.score"] for d in ro.result.decisions
                                if "rm.score" in d["instruments"]["BTC"]["features"]), None),
    }


def scores(version: str) -> dict:
    cfg = load_config(CONFIGS[version])
    ro = run_backtest(replace(cfg, run=replace(cfg.run, start=D(2016, 10, 1))), None)
    by_day = {d["session"]: d["instruments"]["BTC"]["features"] for d in ro.result.decisions}
    out = {}
    for day in CHART:
        k = max(s for s in by_day if s <= D.fromisoformat(day) and "rm.score" in by_day[s])
        out[day] = {"score": by_day[k]["rm.score"],
                    "components": {c[5:]: v for c, v in by_day[k].items() if c.startswith("rm.c_")}}
    return out


def corr(xs: list[float], ys: list[float]) -> float:
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    return sxy / (sxx * syy) ** 0.5


def main(out_path: str) -> None:
    jobs = []
    for y in range(2015, 2027):
        s = LOWS[0] if y == 2015 else D(y, 1, 1)
        for end_key, end in (("that year", min(D(y, 12, 31), LAST)), ("to cycle end", cycle_end(s)), ("to today", LAST)):
            for mode in MODES:
                jobs.append((f"{y} {end_key}", "v2", mode, s, end))
            if y >= 2017:
                for mode in ("band", "band_first"):
                    jobs.append((f"{y} {end_key}", "v1", mode, s, end))
    for i, (s, e) in enumerate(zip(LOWS, LOWS[1:]), 1):
        for mode in MODES:
            jobs.append((f"cycle {i}", "v2", mode, s, e))
        for mode in ("band", "band_first"):
            jobs.append((f"cycle {i}", "v1", mode, D(2016, 10, 1) if i == 1 else s, e))
    for mode in MODES:
        jobs.append(("all from 2015-01-14", "v2", mode, LOWS[0], LAST))
    with Pool(16) as pool:
        res = pool.map(run, jobs)
    out: dict = {"windows": {}}
    for key, label, r in res:
        out["windows"].setdefault(key, {})[label] = r
    out["scores"] = {v: scores(v) for v in CONFIGS}
    out["chart"] = CHART
    days = list(CHART)
    out["corr_with_chart"] = {v: corr([out["scores"][v][d]["score"] for d in days], [CHART[d] for d in days])
                              for v in CONFIGS}
    Path(out_path).write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(f"{len(jobs)} runs -> {out_path}")


if __name__ == "__main__":
    main(sys.argv[1])

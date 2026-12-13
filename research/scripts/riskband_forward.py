"""Forward test of the frozen Strategy M v3 (research/hypotheses/M_riskband_v3.md).

Weekly, after Sunday's close and a data refresh (fetch-yahoo for the crypto universe, fetch-coinmetrics):
    python ../research/scripts/riskband_forward.py              (from engine/, PYTHONPATH=src)
It runs v3, plain weekly DCA and buy-and-hold from the forward start through the same engine, appends each new
Sunday decision as first computed to results/forward/riskband_v3.jsonl (the record: Coin Metrics may revise
history), flags logged decisions a recomputation would now change, and says whether the decisive evaluation is due.

    python ../research/scripts/riskband_forward.py --reference
prints v3's in-sample behaviour on the history it was designed from (not evidence).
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
from quant.data.loader import load_market_data

ENGINE = Path(__file__).resolve().parents[2] / "engine"
CONFIG = ENGINE / "config" / "riskband_crypto_btc_v3.toml"
LOG = ENGINE / "results" / "forward" / "riskband_v3.jsonl"
FORWARD_START = dt.date(2026, 12, 14)  # freeze date; the first decision is Sunday 2026-12-20
FIRST_DECISION = dt.date(2026, 12, 20)
DEADLINE = dt.date(2030, 12, 31)
# plain DCA buys 1 % of the *starting* account every week (as in v1/v2), not v3's account-scaled base
MODES = {"v3": {}, "plain DCA": {"riskband_mode": "plain_dca", "riskband_base_ref": "start"},
         "hold": {"riskband_mode": "lump_sum"}}
D = dt.date


def run(job):
    label, ov, start, end, decide_on_last = job
    cfg = load_config(CONFIG, ov)
    cfg = replace(cfg, run=replace(cfg.run, start=start, end=end))
    ro = run_backtest(cfg, None, decide_on_last=decide_on_last)
    at = ro.metrics.get("after_tax", {})
    eq = ro.result.equity
    return label, {
        "after_tax": at.get("final_after_tax_liquidated", 0.0) / at.get("start_value", 1.0) - 1.0,
        "pre_tax": at.get("final_pre_tax", 0.0) / at.get("start_value", 1.0) - 1.0,
        "max_dd": ro.metrics["full"]["max_drawdown"],
        "in_btc": sum(float(e["gross"]) / float(e["nav"]) for e in eq) / len(eq),
        "decisions": [{"session": str(d["session"]), **{k: v for k, v in d["instruments"]["BTC"]["features"].items()},
                       "target": str(d["instruments"]["BTC"]["target"]), "held": str(d["instruments"]["BTC"]["held"])}
                      for d in ro.result.decisions] if label == "v3" else [],
    }


def status() -> int:
    cfg = load_config(CONFIG)
    last = load_market_data(cfg.data_dir, cfg.universe).bars["BTC"][-1].session
    if last < FIRST_DECISION:
        print(f"forward test not started: latest BTC bar {last}, first decision on {FIRST_DECISION}.")
        print("Today's v3 call for a fresh account: python -m quant riskband --config config/riskband_crypto_btc_v3.toml")
        return 0
    with Pool(3) as pool:
        res = dict(pool.map(run, [(k, ov, FORWARD_START, None, k == "v3") for k, ov in MODES.items()]))
    sundays = [d for d in res["v3"]["decisions"] if D.fromisoformat(d["session"]) >= FIRST_DECISION
               and D.fromisoformat(d["session"]).weekday() == cfg.riskband.decide_weekday]
    LOG.parent.mkdir(parents=True, exist_ok=True)
    logged = {}
    if LOG.exists():
        for line in LOG.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            logged[r["session"]] = r
    revised = []
    with LOG.open("a", encoding="utf-8") as f:
        for d in sundays:
            old = logged.get(d["session"])
            if old is None:
                f.write(json.dumps({**d, "logged_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")})
                        + "\n")
            elif abs(old.get("rm.score", 0.0) - d.get("rm.score", 0.0)) > 1e-9 or old["rm.action"] != d["rm.action"]:
                revised.append((d["session"], old.get("rm.score"), d.get("rm.score")))
    print(f"Strategy M v3 forward test, {FIRST_DECISION} -> {last} ({len(sundays)} Sunday decisions)")
    for k, v in res.items():
        print(f"  {k:10s} after tax {v['after_tax'] * 100:+7.1f}%  pre-tax {v['pre_tax'] * 100:+7.1f}%  "
              f"max DD {v['max_dd'] * 100:6.1f}%  in BTC {v['in_btc'] * 100:5.1f}%")
    if sundays:
        d = sundays[-1]
        act = {1.0: "BUY", -1.0: "SELL", 0.0: "no trade"}[d["rm.action"]]
        print(f"  latest decision {d['session']}: score {d.get('rm.score', float('nan')):.3f}, {act}, target {d['target']} BTC")
    for s, old, new in revised:
        print(f"  NOTE: the decision logged for {s} had score {old}; recomputed now it is {new} (data revised)")
    sold = False
    due = None
    for d in sundays:
        sold = sold or d["rm.action"] < 0
        if sold and d.get("rm.score", 1.0) < 0.4:
            due = d["session"]
            break
    if due or last >= DEADLINE:
        print(f"  DECISIVE EVALUATION DUE ({'re-arm after a sale on ' + due if due else 'deadline reached'}): "
              "compare with the success criteria in M_riskband_v3.md.")
    else:
        print("  decisive evaluation not yet due (needs a sale, then the score below 0.4; or 2030-12-31)")
    return 0


def reference() -> int:
    lows = [D(2015, 1, 14), D(2018, 12, 15), D(2022, 11, 21), D(2026, 12, 5)]
    windows = [(f"cycle {i}: {s} -> {e}", s, e) for i, (s, e) in enumerate(zip(lows, lows[1:]), 1)]
    windows += [(f"from {s} to latest", s, None) for s in (D(2015, 1, 14), D(2017, 1, 1), D(2019, 1, 1))]
    jobs = [(f"{w}|{k}", ov, s, e, False) for w, s, e in windows for k, ov in MODES.items()]
    with Pool(12) as pool:
        res = dict(pool.map(run, jobs))
    print("Strategy M v3, IN-SAMPLE reference (designed after seeing this history; not evidence)")
    for w, _, _ in windows:
        print(f"  {w}")
        for k in MODES:
            v = res[f"{w}|{k}"]
            print(f"    {k:10s} after tax {v['after_tax'] * 100:+9.0f}%  max DD {v['max_dd'] * 100:5.0f}%  "
                  f"in BTC {v['in_btc'] * 100:4.0f}%")
    return 0


if __name__ == "__main__":
    sys.exit(reference() if "--reference" in sys.argv else status())

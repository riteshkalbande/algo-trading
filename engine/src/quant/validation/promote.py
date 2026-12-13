"""Promotion report: every §2.5 gate evaluated on a strategy, pass or fail, with nothing tuned to pass.

A validation run backtests the configuration as written plus a fixed one-at-a-time ±20 % neighbourhood of its
main parameters (each a full event-driven backtest, each logged as a trial), and a 2× cost run. The return matrix
of those trials feeds CPCV, walk-forward, CSCV-PBO and the plateau check; the base run feeds DSR, sub-periods and
crisis windows. Gate thresholds are the blueprint's; where it leaves one open ("acceptable dispersion", "viable",
crisis "pass"), the operational rule is stated in GATE_RULES and was fixed before any report was generated.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import math
from pathlib import Path

from ..backtest.config import BacktestConfig, load_config
from ..backtest.runner import count_trials, run_backtest
from ..data.calendars import get_calendar
from ..data.loader import load_market_data
from ..data.snapshot import snapshot_hash
from . import cv
from .stats import compound, deflated_sharpe, max_drawdown, sharpe, t_stat

HYPOTHESES = Path(__file__).resolve().parents[4] / "research" / "hypotheses"

CRISES = {
    "XNYS": [("2008 GFC", "2008-09-01", "2009-03-31"), ("2018 Q4", "2018-10-01", "2018-12-31"),
             ("2020 COVID", "2020-02-19", "2020-04-30"), ("2022 rates", "2022-01-03", "2022-10-14")],
    "XNSE": [("2008 GFC", "2008-09-01", "2009-03-31"), ("2018 Q4", "2018-09-01", "2018-12-31"),
             ("2020 COVID", "2020-01-17", "2020-04-30"), ("2022 rates", "2022-01-03", "2022-06-30")],
    "24x7": [("2018 crypto winter", "2018-01-07", "2018-12-15"), ("2020 COVID", "2020-02-13", "2020-03-31"),
             ("2022 LUNA/FTX", "2022-04-01", "2022-11-30")],
}

GATE_RULES = {
    "1_hypothesis": "research/hypotheses/<strategy>.md exists with thesis, expected sign and falsification criteria",
    "2_in_sample": "trial count logged for the data snapshot; any calibration uses the training window only",
    "3_cpcv": "CPCV (10 groups, 2 test groups, 9 paths, purge 21 sessions, embargo 1% of sessions): median path "
              "Sharpe > 0 and lower-quartile path Sharpe > 0 (our reading of 'acceptable dispersion')",
    "4_walk_forward": "rolling 3y train / 6m test re-selection: aggregate OOS Sharpe >= 50% of mean IS Sharpe, IS > 0",
    "5_overfitting": "DSR > 0.95 and PBO (CSCV, 16 blocks) < 0.2; t-stat reported (>= 3 needed only for new signals)",
    "6_robustness": "every ±20% neighbour keeps >= 70% of base Sharpe; Sharpe > 0 at 2x costs; Sharpe > 0 in each "
                    "third of the sample; drawdown inside each crisis window no worse than the max_drawdown limit",
}


@dataclasses.dataclass(frozen=True)
class Variant:
    name: str
    cfg: BacktestConfig


def _scale_speeds(cfg: BacktestConfig, f: float) -> BacktestConfig:
    t = cfg.trend
    speeds = tuple((max(2, round(a * f)), max(4, round(b * f))) for a, b in t.speeds)
    old = [t.ewmac_scalars[f"{a}_{b}"] for a, b in t.speeds]
    scalars = {f"{a}_{b}": s for (a, b), s in zip(speeds, old)}
    trend = dataclasses.replace(t, speeds=speeds, ewmac_scalars=scalars,
                                min_history=max(t.min_history, max(b for _, b in speeds)))
    return dataclasses.replace(cfg, trend=trend)


def variants(cfg: BacktestConfig, sleeve: str) -> list[Variant]:
    """Base configuration and its one-at-a-time ±20% neighbourhood (fixed list, not searched)."""
    out = [Variant("base", cfg)]

    def add(name: str, c: BacktestConfig) -> None:
        out.append(Variant(name, c))

    for lab, f in (("-20%", 0.8), ("+20%", 1.2)):
        if sleeve == "A_trend":
            t = cfg.trend
            add(f"speeds {lab}", _scale_speeds(cfg, f))
            if t.use_tsmom:
                add(f"tsmom_lookback {lab}", dataclasses.replace(cfg, trend=dataclasses.replace(t, tsmom_lookback=round(t.tsmom_lookback * f))))
            add(f"vol_span {lab}", dataclasses.replace(cfg, trend=dataclasses.replace(t, vol_span=round(t.vol_span * f))))
            add(f"forecast_cap {lab}", dataclasses.replace(cfg, trend=dataclasses.replace(t, forecast_cap=t.forecast_cap * f)))
            add(f"buffer_frac {lab}", dataclasses.replace(cfg, sizing=dataclasses.replace(cfg.sizing, buffer_frac=cfg.sizing.buffer_frac * f)))
        else:
            s = cfg.statarb
            for k in ("entry_z", "exit_z", "fdr_q", "max_half_life"):
                add(f"{k} {lab}", dataclasses.replace(cfg, statarb=dataclasses.replace(s, **{k: getattr(s, k) * f})))
            add(f"formation {lab}", dataclasses.replace(cfg, statarb=dataclasses.replace(s, formation=round(s.formation * f))))
    return out


def _returns(equity: list[dict]) -> tuple[list[str], list[float], list[float | None]]:
    sessions, rets, bench = [], [], []
    prev = prev_b = None
    for row in equity:
        nav = float(row["nav"])
        b = row.get("bench_tr")
        b = float(b) if b is not None else None
        if prev is not None:
            sessions.append(row["session"])
            rets.append(nav / prev - 1.0)
            bench.append(b / prev_b - 1.0 if (b is not None and prev_b) else None)
        prev, prev_b = nav, b
    return sessions, rets, bench


def _ann(sr: float | None, ppy: int) -> float | None:
    return None if sr is None else sr * math.sqrt(ppy)


def _status(ok: bool) -> str:
    return "PASS" if ok else "FAIL"


def validate(config_path: Path, out_root: Path, sleeve: str | None = None, log=print, overrides: dict | None = None) -> dict:
    overrides = dict(overrides or {})
    cfg = load_config(config_path, overrides)
    if sleeve is None:
        if len(cfg.run.sleeves) != 1:
            raise ValueError("validate runs on a single-sleeve config (pass --sleeve to pick one)")
        sleeve = cfg.run.sleeves[0]
    data = load_market_data(cfg.data_dir, cfg.universe, end=cfg.run.end)
    cal = get_calendar(data.calendar_name)
    ppy = cal.periods_per_year
    snap = snapshot_hash(data)

    runs = {}
    for v in variants(cfg, sleeve):
        log(f"  backtest {v.name} ...")
        out = run_backtest(v.cfg, out_root, data=data)
        runs[v.name] = out
    log("  backtest 2x costs ...")
    cost2 = run_backtest(load_config(config_path, {**overrides, "cost_multiplier": 2.0}), out_root, data=data)

    sessions, base, bench = _returns(runs["base"].result.equity)
    names = list(runs)
    matrix = []
    for nm in names:
        s, r, _ = _returns(runs[nm].result.equity)
        if s != sessions:
            raise RuntimeError(f"variant {nm} has different sessions from the base run")
        matrix.append(r)
    n = len(base)
    trial_srs = [sharpe(col) or 0.0 for col in matrix]
    n_trials = count_trials(out_root, snap)

    gates: dict[str, dict] = {}
    # 1 hypothesis
    hyp = HYPOTHESES / f"{sleeve}.md"
    text = hyp.read_text(encoding="utf-8") if hyp.exists() else ""
    retro = "retroactive" in text[:600].lower()
    gates["1_hypothesis"] = {"status": _status(bool(text)), "file": f"research/hypotheses/{sleeve}.md",
                             "note": "written after M1 had tested it; thesis and sign are the blueprint's, set before M1"
                             if retro else "written before any backtest of this strategy"}
    # 2 in-sample / trial count
    gates["2_in_sample"] = {"status": _status(n_trials >= 1), "trials_on_snapshot": n_trials,
                            "calibration_train_end": cfg.run.train_end.isoformat() if cfg.run.train_end else None,
                            "note": "no in-sample fitting: parameters are the blueprint defaults" if cfg.run.train_end is None
                            else "forecast scalars calibrated on the training window only"}
    # 3 CPCV
    embargo = max(1, math.ceil(0.01 * n))
    cp = cv.cpcv(matrix, n_groups=10, k_test=2, purge=21, embargo=embargo)
    path_srs = sorted(_ann(p["sharpe"], ppy) or 0.0 for p in cp["paths"])
    med = path_srs[len(path_srs) // 2] if len(path_srs) % 2 else 0.5 * (path_srs[len(path_srs) // 2 - 1] + path_srs[len(path_srs) // 2])
    q1 = path_srs[(len(path_srs) - 1) // 4]
    gates["3_cpcv"] = {"status": _status(med > 0 and q1 > 0), "path_sharpe_ann": path_srs, "median": med,
                       "lower_quartile": q1, "embargo_sessions": embargo, "selected_counts": dict(zip(names, cp["selected_counts"]))}
    # 4 walk-forward
    train, test = 3 * ppy, ppy // 2
    wf = cv.walk_forward(matrix, train, test)
    oos, ism = _ann(wf["oos_sharpe"], ppy), _ann(wf["is_sharpe_mean"], ppy)
    gates["4_walk_forward"] = {"status": _status(ism is not None and ism > 0 and oos is not None and oos >= 0.5 * ism),
                               "oos_sharpe_ann": oos, "is_sharpe_ann_mean": ism, "steps": wf["steps"],
                               "ratio": (oos / ism) if (oos is not None and ism) else None,
                               "picks": dict(zip(names, wf["picks"]))}
    # 5 overfitting statistics
    dsr = deflated_sharpe(base, max(n_trials, len(names)), trial_srs)
    pbo = cv.pbo_cscv(matrix, 16)
    ts = t_stat(base)
    gates["5_overfitting"] = {"status": _status(dsr["dsr"] > 0.95 and pbo["pbo"] < 0.2), "dsr": dsr["dsr"],
                              "psr_vs_zero": dsr["psr_zero"], "sr_benchmark_ann": _ann(dsr["sr_benchmark"], ppy),
                              "n_trials": dsr["n_trials"], "skew_daily": dsr["skew"], "kurtosis_daily": dsr["kurtosis"],
                              "pbo": pbo["pbo"], "pbo_combinations": pbo["n_combinations"], "t_stat": ts,
                              "t_stat_note": "published anomaly: t >= 3 not required"}
    # 6 robustness
    base_sr = _ann(sharpe(base), ppy) or 0.0
    plateau = {nm: _ann(trial_srs[i], ppy) for i, nm in enumerate(names) if nm != "base"}
    plateau_ok = base_sr > 0 and all(v is not None and v >= 0.7 * base_sr for v in plateau.values())
    _, r2, _ = _returns(cost2.result.equity)
    sr2 = _ann(sharpe(r2), ppy)
    thirds = []
    for k in range(3):
        a, b = n * k // 3, n * (k + 1) // 3
        thirds.append({"from": sessions[a], "to": sessions[b - 1], "sharpe_ann": _ann(sharpe(base[a:b]), ppy)})
    crises = []
    lim = cfg.risk.max_drawdown
    for label, a, b in CRISES.get(cal.name, []):
        idx = [i for i, s in enumerate(sessions) if a <= s <= b]
        if not idx or sessions[0] > a:
            crises.append({"window": label, "from": a, "to": b, "status": "N/A (before data)"})
            continue
        rs = [base[i] for i in idx]
        bs = [bench[i] for i in idx if bench[i] is not None]
        dd = max_drawdown(rs)
        crises.append({"window": label, "from": a, "to": b, "return": compound(rs), "max_drawdown": dd,
                       "benchmark_return": compound(bs) if bs else None, "status": _status(dd >= -lim)})
    sub_ok = all(t["sharpe_ann"] is not None and t["sharpe_ann"] > 0 for t in thirds)
    crisis_ok = all(c["status"] != "FAIL" for c in crises)
    gates["6_robustness"] = {"status": _status(plateau_ok and (sr2 or 0) > 0 and sub_ok and crisis_ok),
                             "base_sharpe_ann": base_sr, "neighbours_sharpe_ann": plateau, "plateau_pass": plateau_ok,
                             "sharpe_2x_costs": sr2, "cost_pass": (sr2 or 0) > 0, "sub_periods": thirds,
                             "sub_period_pass": sub_ok, "crises": crises, "crisis_pass": crisis_ok}
    gates["7_paper"] = {"status": "PENDING", "note": "Milestone 3 (paper trading on IB)"}
    gates["8_canary"] = {"status": "PENDING", "note": "Milestone 5"}
    passed = all(gates[g]["status"] == "PASS" for g in GATE_RULES)

    base_out = runs["base"]
    report = {
        "strategy": sleeve, "config": str(config_path.name), "run_id": base_out.manifest["run_id"],
        "data_snapshot_hash": snap, "calendar": cal.name, "period": [sessions[0], sessions[-1]], "n_sessions": n,
        "headline": base_out.metrics["full"], "risk": base_out.metrics.get("risk"),
        "variants": {nm: {"run_id": runs[nm].manifest["run_id"], "sharpe_ann": _ann(trial_srs[i], ppy)} for i, nm in enumerate(names)},
        "cost_2x_run_id": cost2.manifest["run_id"], "gate_rules": GATE_RULES, "gates": gates,
        "decision": "PROMOTE to paper trading (M3)" if passed else "DROP: fails promotion; not tuned to pass",
    }
    return report


def _f(x, nd=2, pct=False) -> str:
    if x is None:
        return "n/a"
    return f"{100 * x:.1f}%" if pct else f"{x:.{nd}f}"


def to_markdown(rep: dict) -> str:
    g = rep["gates"]
    h = rep["headline"]
    L = [f"# Promotion report: {rep['strategy']} ({rep['config']})", "",
         f"**Decision: {rep['decision']}**", "",
         f"Base run `{rep['run_id']}`, {rep['period'][0]} to {rep['period'][1]} ({rep['n_sessions']} sessions, "
         f"calendar {rep['calendar']}). Sharpe {_f(h.get('sharpe'))}, CAGR {_f(h.get('cagr'), pct=True)}, vol "
         f"{_f(h.get('ann_vol'), pct=True)}, max drawdown {_f(h.get('max_drawdown'), pct=True)}. "
         f"{g['5_overfitting']['n_trials']} trials logged on this data snapshot.", "",
         "| # | Gate | Result | Evidence |", "|---|---|---|---|"]
    g3, g4, g5, g6 = g["3_cpcv"], g["4_walk_forward"], g["5_overfitting"], g["6_robustness"]
    L.append(f"| 1 | Hypothesis | {g['1_hypothesis']['status']} | {g['1_hypothesis']['file']}: {g['1_hypothesis']['note']} |")
    L.append(f"| 2 | In-sample, trial count | {g['2_in_sample']['status']} | {g['2_in_sample']['trials_on_snapshot']} trials; "
             f"{g['2_in_sample']['note']} |")
    L.append(f"| 3 | Purged CV / CPCV | {g3['status']} | path Sharpe median {_f(g3['median'])}, lower quartile "
             f"{_f(g3['lower_quartile'])}, range {_f(min(g3['path_sharpe_ann']))} to {_f(max(g3['path_sharpe_ann']))} |")
    L.append(f"| 4 | Walk-forward | {g4['status']} | OOS Sharpe {_f(g4['oos_sharpe_ann'])} vs mean IS {_f(g4['is_sharpe_ann_mean'])}"
             f" ({g4['steps']} steps) |")
    L.append(f"| 5 | DSR / PBO | {g5['status']} | DSR {_f(g5['dsr'], 3)} (benchmark Sharpe {_f(g5['sr_benchmark_ann'])} for "
             f"{g5['n_trials']} trials), PBO {_f(g5['pbo'], 3)}, t-stat {_f(g5['t_stat'])} |")
    nb = g6["neighbours_sharpe_ann"]
    worst = min(nb.items(), key=lambda kv: kv[1] if kv[1] is not None else -9)
    L.append(f"| 6 | Robustness | {g6['status']} | plateau {_status(g6['plateau_pass'])} (worst {worst[0]}: {_f(worst[1])} vs "
             f"{_f(g6['base_sharpe_ann'])}), 2x costs {_f(g6['sharpe_2x_costs'])}, sub-periods "
             f"{', '.join(_f(t['sharpe_ann']) for t in g6['sub_periods'])}, crises {_status(g6['crisis_pass'])} |")
    L.append("| 7 | Paper trading | PENDING | Milestone 3 |")
    L.append("| 8 | Live canary | PENDING | Milestone 5 |")
    L += ["", "## Parameter neighbourhood (annualised Sharpe)", "", "| Variant | Sharpe |", "|---|---|"]
    for nm, v in rep["variants"].items():
        L.append(f"| {nm} | {_f(v['sharpe_ann'])} |")
    L += ["", "## Crisis windows", "", "| Window | Return | Max DD | Benchmark | Result |", "|---|---|---|---|---|"]
    for c in g6["crises"]:
        L.append(f"| {c['window']} ({c['from']} to {c['to']}) | {_f(c.get('return'), pct=True)} | "
                 f"{_f(c.get('max_drawdown'), pct=True)} | {_f(c.get('benchmark_return'), pct=True)} | {c['status']} |")
    L += ["", "## Gate rules", ""]
    for k, v in rep["gate_rules"].items():
        L.append(f"- **{k}**: {v}")
    L += ["", "Notes: the neighbourhood is 2 values per parameter, so CPCV, walk-forward and PBO measure the risk of "
          "picking among close neighbours, not a broad search; the DSR uses every configuration logged on this data "
          "snapshot and floors the cross-trial Sharpe variance at the null sampling variance 1/(T-1). When the neighbours' "
          "Sharpe ratios are nearly equal, which configuration wins in-sample is close to a coin flip, so PBO sits near "
          "0.5 even with little in-sample to out-of-sample decay; read it together with the walk-forward ratio.", ""]
    return "\n".join(L)


def write_report(rep: dict, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "promotion.json").write_text(json.dumps(rep, indent=1, default=str) + "\n", encoding="utf-8", newline="\n")
    md = out_dir / "promotion.md"
    md.write_text(to_markdown(rep), encoding="utf-8", newline="\n")
    return md

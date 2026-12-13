"""Write a run to disk. Everything except env.json is deterministic and covered by results_hash.

results/<run_id>/
  manifest.json        identity of the run
  config.resolved.json the hashed config
  equity.csv           one row per session
  fills.csv            one row per execution, costs split out
  decisions.jsonl      one line per decision (replayable explanation of every order)
  metrics.json         full period, plus in-sample / out-of-sample when calibrated
  report.md            human summary
  results_hash.txt     sha256 over the deterministic files above
  env.json             interpreter, platform, wall-clock time (not hashed)
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import platform
import sys
from pathlib import Path

from ..core.hashing import canonical_json
from ..core.money import dec_str

HASHED_FILES = ("manifest.json", "config.resolved.json", "equity.csv", "fills.csv", "decisions.jsonl", "metrics.json")


def _fmt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        return repr(v)
    if hasattr(v, "is_finite"):
        return dec_str(v)
    return str(v)


def render_equity(equity: list[dict]) -> str:
    cols = ["session", "nav", "cash", "gross", "net", "traded", "trade_costs", "holding_costs", "dividends", "positions", "bench_tr"]
    if equity and "breaker" in equity[0]:
        cols.append("breaker")  # M2 risk engine on
    if equity and "regime" in equity[0]:
        cols.append("regime")
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(cols)
    for e in equity:
        w.writerow([_fmt(e[c]) for c in cols])
    return buf.getvalue()


def render_fills(fills) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["session", "ts", "exec_id", "client_order_id", "symbol", "side", "qty", "px", "commission", "spread", "impact", "reg_fee"])
    for f in fills:
        w.writerow([f.session.isoformat(), f.ts.strftime("%Y-%m-%dT%H:%M:%SZ"), f.exec_id, f.client_order_id, f.symbol, f.side,
                    dec_str(f.qty), dec_str(f.px), dec_str(f.cost.commission), dec_str(f.cost.spread), dec_str(f.cost.impact),
                    dec_str(f.cost.reg_fee)])
    return buf.getvalue()


def render_decisions(decisions: list[dict]) -> str:
    return "".join(canonical_json(d) + "\n" for d in decisions)


def pretty_json(obj) -> str:
    return json.dumps(json.loads(canonical_json(obj)), indent=2, sort_keys=True) + "\n"


def render_report(manifest: dict, metrics: dict, issues: list[str]) -> str:
    def pct(x):
        return "n/a" if x is None else f"{x * 100:.2f}%"

    def num(x, nd=2):
        return "n/a" if x is None else f"{x:.{nd}f}"

    lines = [f"# Backtest {manifest['run_id']}", "",
             f"code `{manifest['code_hash'][:12]}` · config `{manifest['config_hash'][:12]}` · data `{manifest['data_snapshot_hash'][:12]}` · "
             f"costs `{manifest['cost_model_version']}` · seed {manifest['seed']}", ""]
    sections = [("Full period", metrics.get("full"))]
    if metrics.get("out_of_sample"):
        sections += [("In-sample (calibration window)", metrics.get("in_sample")), ("Out-of-sample", metrics.get("out_of_sample"))]
    for title, m in sections:
        if not m or "sharpe" not in m:
            continue
        lines += [f"## {title}: {m['start']} → {m['end']} ({m['years']} y)", "",
                  "| Metric | Strategy | Benchmark |", "|---|---|---|"]
        b = m.get("benchmark", {})
        lines += [
            f"| Total return | {pct(m['total_return'])} | {pct(b.get('total_return'))} |",
            f"| CAGR | {pct(m['cagr'])} | |",
            f"| Ann. vol | {pct(m['ann_vol'])} | {pct(b.get('ann_vol'))} |",
            f"| Sharpe | {num(m['sharpe'])} | {num(b.get('sharpe'))} |",
            f"| Sortino | {num(m['sortino'])} | |",
            f"| Max drawdown | {pct(m['max_drawdown'])} ({m['max_dd_peak']} → {m['max_dd_trough']}) | {pct(b.get('max_drawdown'))} |",
            f"| Skew (monthly) | {num(m['skew_monthly'])} | {num(b.get('skew_monthly'))} |",
            f"| Hit rate (monthly) | {pct(m['hit_rate_monthly'])} | |",
            f"| Turnover (× NAV / yr) | {num(m['turnover_ann'])} | |",
            f"| Trading-cost drag | {num(m['cost_drag_bps_ann'], 1)} bps/yr | |",
            f"| Holding costs (borrow + interest) | {num(m['holding_cost_bps_ann'], 1)} bps/yr | |",
            f"| Avg / max gross leverage | {num(m['avg_gross_leverage'])} / {num(m['max_gross_leverage'])} | |",
            f"| Correlation to benchmark | {num(b.get('correlation'))} | |", "",
        ]
        if m.get("crisis_windows"):
            lines += ["| Stress window | Strategy | Benchmark |", "|---|---|---|"]
            for k, v in m["crisis_windows"].items():
                lines.append(f"| {k} | {pct(v['strategy'])} | {pct(v.get('benchmark'))} |")
            lines.append("")
    risk = metrics.get("risk")
    if risk:
        br = risk["breakers"]
        trips = ", ".join(f"{k} {v}" for k, v in br["trips"].items())
        binds = ", ".join(f"{k} {v}" for k, v in risk["constraint_binds"].items()) or "none"
        lines += ["## Risk engine", "",
                  f"- Circuit-breaker trips: {trips}; sessions halted {br['sessions_halted']}, "
                  f"no-new-risk sessions {br['sessions_no_new_risk']} (simulated re-arm after a latched halt)",
                  f"- Portfolio vol control scaled the book on {risk['vol_scaled_sessions']} sessions (min scale {num(risk['min_vol_scale'], 3)})",
                  f"- Constraint binds (symbol-decisions): {binds}",
                  f"- Pre-trade gate rejections: {risk['gate_rejections']}", ""]
    if issues:
        lines += ["## Data issues", ""] + [f"- {i}" for i in issues[:50]]
        if len(issues) > 50:
            lines.append(f"- … {len(issues) - 50} more")
        lines.append("")
    lines += ["Historical simulation only. Not a forecast, not investment advice.", ""]
    return "\n".join(lines)


def write_run(out_root: Path, manifest: dict, resolved_config: dict, result, metrics: dict) -> Path:
    run_dir = out_root / manifest["run_id"]
    run_dir.mkdir(parents=True, exist_ok=True)
    files = {
        "manifest.json": pretty_json(manifest),
        "config.resolved.json": pretty_json(resolved_config),
        "equity.csv": render_equity(result.equity),
        "fills.csv": render_fills(result.fills),
        "decisions.jsonl": render_decisions(result.decisions),
        "metrics.json": pretty_json(metrics),
    }
    h = hashlib.sha256()
    for name in HASHED_FILES:
        data = files[name].encode("utf-8")
        h.update(name.encode() + b"\0" + data + b"\0")
        (run_dir / name).write_bytes(data)
    results_hash = h.hexdigest()
    (run_dir / "results_hash.txt").write_text(results_hash + "\n", encoding="utf-8", newline="\n")
    (run_dir / "report.md").write_text(render_report(manifest, metrics, result.data_issues), encoding="utf-8", newline="\n")
    (run_dir / "env.json").write_text(json.dumps({
        "python": sys.version, "platform": platform.platform(), "machine": platform.machine(),
        "written_at": dt.datetime.now(dt.timezone.utc).isoformat(), "results_hash": results_hash,
    }, indent=2) + "\n", encoding="utf-8", newline="\n")
    return run_dir


def results_hash_of(run_dir: Path) -> str:
    h = hashlib.sha256()
    for name in HASHED_FILES:
        data = (run_dir / name).read_bytes()
        h.update(name.encode() + b"\0" + data + b"\0")
    return h.hexdigest()

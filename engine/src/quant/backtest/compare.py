"""Side-by-side signals from Strategy A presets (baseline, v2_fast, v3_breakout) on the same config and data.

For each preset: calibrate forecast scalars / FDM / IDM on data up to `train_end`, backtest the config's window to the
latest bar, and read the decision taken at the last session's close (the order that would fill at the next open).

These are position signals from a trend-following backtest, not price forecasts, and not investment advice.
"""

from __future__ import annotations

import datetime as dt
import json
import tomllib
from dataclasses import replace
from pathlib import Path

from ..data.loader import load_market_data
from ..strategies.trend import LABELS, PRESETS
from .calibrate import calibrate
from .config import BacktestConfig, load_config
from .runner import run_backtest

DEFAULT_PRESETS = ("baseline", "v2_fast", "v3_breakout")
LOOKBACKS = (7, 30)  # sessions back for the forecast-trend columns


def with_calibration(cfg: BacktestConfig, cal: dict) -> BacktestConfig:
    trend = replace(cfg.trend, ewmac_scalars=cal["ewmac_scalars"], tsmom_scalar=cal["tsmom_scalar"], fdm=cal["fdm"],
                    breakout_scalars=cal.get("breakout_scalars", {}))
    return replace(cfg, trend=trend, sizing=replace(cfg.sizing, idm=cal["idm"]), calibration=cal,
                   run=replace(cfg.run, train_end=dt.date.fromisoformat(cal["train_end"])))


def _config_train_end(path: Path) -> dt.date | None:
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    cal = raw["run"].get("calibration")
    if not cal:
        return None
    return dt.date.fromisoformat(json.loads((path.parent / cal).read_text(encoding="utf-8"))["train_end"])


def _stance(pct: float) -> str:
    if abs(pct) < 0.005:
        return "flat"
    return f"{'long' if pct > 0 else 'short'} {abs(pct) * 100:.1f}% of NAV"


def _view(forecast: float | None) -> str:
    if forecast is None:
        return "no signal"
    strength = "strongly " if abs(forecast) >= 10 else "mildly " if abs(forecast) >= 2 else ""
    return "neutral" if abs(forecast) < 2 else f"{strength}{'bullish' if forecast > 0 else 'bearish'}"


def compare(config_path: Path, presets: tuple[str, ...] = DEFAULT_PRESETS, train_end: dt.date | None = None,
            out_root: Path | None = None, log=print) -> dict:
    config_path = Path(config_path).resolve()
    for p in presets:
        if p not in PRESETS:
            raise ValueError(f"unknown preset {p!r}; choose from {sorted(PRESETS)}")
    base = load_config(config_path, {"no_calibration": True})
    data = load_market_data(base.data_dir, base.universe, end=base.run.end)
    last = max(b.session for bs in data.bars.values() for b in bs)
    scalars_note = "fitted on the training window"
    if train_end is None:
        train_end = _config_train_end(config_path)
    if train_end is None:
        train_end = last
        scalars_note = "fitted on all data to the last bar (normalisation only; backtest metrics are in-sample for them)"

    report: dict = {"config": config_path.name, "last_session": last.isoformat(), "train_end": train_end.isoformat(),
                    "scalars": scalars_note, "start": base.run.start.isoformat(), "presets": {}}
    for p in presets:
        log(f"  {p}: calibrating to {train_end} and backtesting {base.run.start} -> {last}")
        cfg = load_config(config_path, {"preset": p, "no_calibration": True})
        cfg = with_calibration(cfg, calibrate(cfg, train_end))
        ro = run_backtest(cfg, out_root, data=data, decide_on_last=True)
        decisions = ro.result.decisions
        d = decisions[-1]
        nav = float(d["nav"])
        session = d["session"] if isinstance(d["session"], dt.date) else dt.date.fromisoformat(d["session"])
        signals = {}
        for sym, ins in sorted(d["instruments"].items()):
            bar = data.by_session[sym].get(session)
            if bar is None:
                continue
            px = float(bar.close)
            hist = {}
            for k in LOOKBACKS:
                past = decisions[-1 - k]["instruments"].get(sym) if len(decisions) > k else None
                hist[f"forecast_{k}s_ago"] = round(past["forecast"], 2) if past and past.get("forecast") is not None else None
            target_pct = float(ins["target"]) * px / nav
            ideal_pct = float(ins.get("ideal") or 0.0) * px / nav
            held_pct = float(ins["held"]) * px / nav
            qty = float(ins["order_qty"])
            votes = {k[len("scaled."):]: round(v, 2) for k, v in sorted(ins.get("features", {}).items())
                     if k.startswith("scaled.")}
            signals[sym] = {
                "forecast": round(ins["forecast"], 2) if ins.get("forecast") is not None else None,
                **hist,
                "rules": votes,
                "held_pct_nav": round(held_pct, 4),
                "target_pct_nav": round(target_pct, 4),
                "view": _view(ins.get("forecast")),
                "wants": _stance(ideal_pct),
                "wants_pct_nav": round(ideal_pct, 4),
                "stance": _stance(target_pct),
                "action": "buy" if qty > 0 else "sell" if qty < 0 else "hold",
                "order_qty": str(ins["order_qty"]),
                "order_pct_nav": round(qty * px / nav, 4),
                "limits_hit": list(ins.get("constraints", [])),
                "close": px,
            }
        m = ro.metrics["full"]
        eq = ro.result.equity
        report["presets"][p] = {
            "label": LABELS[p],
            "run_id": ro.manifest["run_id"],
            "decision_session": session.isoformat(),
            "regime": (d.get("regime") or {}).get("label"),
            "nav": round(nav, 2),
            "signals": signals,
            "backtest": {
                "start": m.get("start"), "end": m.get("end"), "total_return": m.get("total_return"),
                "cagr": m.get("cagr"), "sharpe": m.get("sharpe"), "ann_vol": m.get("ann_vol"),
                "max_drawdown": m.get("max_drawdown"), "turnover_ann": m.get("turnover_ann"),
                "avg_exposure": round(sum(float(e["gross"]) / float(e["nav"]) for e in eq) / len(eq), 4) if eq else None,
                "benchmark_return": (m.get("benchmark") or {}).get("total_return"),
            },
        }
    return report


def _pct(x, signed: bool = False) -> str:
    if x is None:
        return "n/a"
    return f"{x * 100:+.1f}%" if signed else f"{x * 100:.1f}%"


def to_markdown(rep: dict) -> str:
    ps = list(rep["presets"])
    lab = [rep["presets"][p]["label"] for p in ps]
    nxt = (dt.date.fromisoformat(rep["last_session"]) + dt.timedelta(days=1)).isoformat()
    lines = [
        f"# Strategy A presets compared: {rep['config']}",
        "",
        f"Latest bar **{rep['last_session']}**. Decisions are taken at that close and would fill at the next open "
        f"(about {nxt} for 24x7 crypto; the next trading session elsewhere). Forecast scalars: {rep['scalars']} "
        f"(train end {rep['train_end']}). Backtest from {rep['start']}.",
        "",
        "These are position signals from a trend-following backtest, not price forecasts or investment advice. A forecast "
        "runs from −20 to +20: +10 is an average-sized long and 0 or below is flat (long-only markets). \"Wants\" is the "
        "ideal position; the account only trades when the gap is outside the no-trade band (10 % of the average "
        "position), so a small leftover can stay held to save costs.",
        "",
    ]
    syms = sorted({s for p in ps for s in rep["presets"][p]["signals"]})
    lines += ["## Signals", "", "| Instrument | " + " | ".join(lab) + " |", "|---|" + "---|" * len(ps)]
    for s in syms:
        cells = []
        for p in ps:
            g = rep["presets"][p]["signals"].get(s)
            if g is None:
                cells.append("n/a")
                continue
            act = g["action"] if g["action"] == "hold" else f"{g['action']} {_pct(abs(g['order_pct_nav']))}"
            held = "" if g["stance"] == g["wants"] else f" · holds {g['stance']}"
            cells.append(f"{g['view']} ({g['forecast']:+.1f}) · wants {g['wants']}{held} · {act}")
        lines.append(f"| {s} | " + " | ".join(cells) + " |")
    lines += ["", "## Forecast trend (now / 7 sessions ago / 30 sessions ago)", "",
              "| Instrument | " + " | ".join(lab) + " |", "|---|" + "---|" * len(ps)]
    f = lambda x: "n/a" if x is None else f"{x:+.1f}"  # noqa: E731
    for s in syms:
        cells = []
        for p in ps:
            g = rep["presets"][p]["signals"].get(s)
            cells.append("n/a" if g is None else f"{f(g['forecast'])} / {f(g['forecast_7s_ago'])} / {f(g['forecast_30s_ago'])}")
        lines.append(f"| {s} | " + " | ".join(cells) + " |")
    lines += ["", "## Rule votes (scaled, before blending)", ""]
    for s in syms:
        rules = sorted({r for p in ps for r in rep["presets"][p]["signals"].get(s, {}).get("rules", {})})
        lines += [f"**{s}**", "", "| Rule | " + " | ".join(lab) + " |", "|---|" + "---|" * len(ps)]
        for r in rules:
            vals = [rep["presets"][p]["signals"].get(s, {}).get("rules", {}).get(r) for p in ps]
            lines.append(f"| {r} | " + " | ".join("—" if v is None else f"{v:+.1f}" for v in vals) + " |")
        lines.append("")
    lines += ["## Backtest of each preset over the same window", "",
              "| | " + " | ".join(lab) + " |", "|---|" + "---|" * len(ps)]
    bt = [rep["presets"][p]["backtest"] for p in ps]
    rows = [("Total return", lambda b: _pct(b["total_return"], True)), ("CAGR", lambda b: _pct(b["cagr"], True)),
            ("Sharpe", lambda b: "n/a" if b["sharpe"] is None else f"{b['sharpe']:.2f}"),
            ("Volatility", lambda b: _pct(b["ann_vol"])), ("Max drawdown", lambda b: _pct(b["max_drawdown"], True)),
            ("Average exposure", lambda b: _pct(b["avg_exposure"])),
            ("Turnover / year", lambda b: "n/a" if b["turnover_ann"] is None else f"{b['turnover_ann']:.1f}x"),
            ("Benchmark buy & hold", lambda b: _pct(b["benchmark_return"], True))]
    for name, fn in rows:
        lines.append(f"| {name} | " + " | ".join(fn(b) for b in bt) + " |")
    regimes = {rep["presets"][p]["regime"] for p in ps}
    lines += ["", f"Regime label at the last close: {', '.join(sorted(r or 'n/a' for r in regimes))}.",
              "", "Run ids: " + ", ".join(f"{rep['presets'][p]['label']} `{rep['presets'][p]['run_id']}`" for p in ps), ""]
    return "\n".join(lines)


def write_compare(rep: dict, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{Path(rep['config']).stem}_{rep['last_session']}"
    (out_dir / f"{stem}.json").write_text(json.dumps(rep, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    md = out_dir / f"{stem}.md"
    md.write_text(to_markdown(rep), encoding="utf-8", newline="\n")
    return md

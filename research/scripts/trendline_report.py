"""Strategy T report for one market: both exit modes at 1x and 2x costs, trade statistics, after-tax view, and
buy-and-hold plus Strategy A over the same window (research/hypotheses/T_trendline_break_retest.md).

Every run is a logged backtest (results/_trial_log.jsonl). Output: a markdown summary on stdout and JSON to <out>.
Usage (from engine/, PYTHONPATH=src):
    python ../research/scripts/trendline_report.py config/trendline_crypto_btc.toml config/trend_crypto_btc.toml <out.json> [tax]
tax: the after-tax view's regime (crypto_in, equity_in, foreign_in); default: the config's [tax], else crypto_in.
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
import sys
from pathlib import Path

from quant.backtest.config import load_config
from quant.backtest.runner import count_trials, run_backtest
from quant.backtest.tax import TaxConfig, after_tax, buy_and_hold
from quant.data.calendars import get_calendar
from quant.data.loader import load_market_data

ENGINE = Path(__file__).resolve().parents[2] / "engine"
RESULTS = ENGINE / "results"
EXIT_NAMES = {1.0: "stop", 2.0: "target", 3.0: "trail close", 4.0: "forced"}


def trades(decisions: list[dict], fills, last: dict[str, tuple[dt.date, float]]) -> list[dict]:
    """Round trips per symbol (flat -> position -> flat), with the signal's stop for the R multiple."""
    signals: dict[tuple, dict] = {}
    exits: dict[tuple, float] = {}
    for d in decisions:
        for sym, inst in d["instruments"].items():
            f = inst["features"]
            if "tl.risk_pct" in f:
                signals[(sym, d["session"])] = f
            if "tl.exit" in f:
                exits[(sym, d["session"])] = f["tl.exit"]
    out: list[dict] = []
    open_: dict[str, dict] = {}
    pos: dict[str, Decimal] = {}  # exact: float sums of crypto lot sizes leave dust that looks like a position
    sig_sessions = sorted(signals)

    def close(t: dict, session, px: float, reason: str) -> None:
        risk = abs(t["entry_px"] - t["stop"]) * t["qty"] if t["stop"] else None
        t.update(exit=session, exit_px=px, reason=reason, pnl=t.pop("cash"), days=(session - t["entry"]).days)
        t["r"] = t["pnl"] / risk if risk else None
        out.append(t)

    def exit_reason(sym, session) -> str:
        prior = [k for k in exits if k[0] == sym and k[1] < session]
        return EXIT_NAMES.get(exits[prior[-1]], "?") if prior else "?"

    for fl in fills:  # P&L by cash flow, so partial resizes (gross scaling) count at their own prices
        qd = fl.qty if fl.side == "BUY" else -fl.qty
        q = float(qd)
        px, cost, sym = float(fl.px), float(fl.cost.total), fl.symbol
        before_d = pos.get(sym, Decimal(0))
        after_d = before_d + qd
        pos[sym] = after_d
        before = float(before_d)
        part = q
        if before_d != 0 and (after_d == 0 or (after_d > 0) != (before_d > 0)):  # closes (and maybe flips)
            closing = -before
            t = open_.pop(sym)
            t["cash"] += -closing * px - cost * abs(closing / q)
            close(t, fl.session, px, exit_reason(sym, fl.session))
            part, cost = q - closing, cost * abs((q - closing) / q)
            if after_d == 0:
                continue
            before_d = Decimal(0)
        if before_d == 0:
            prior = [k for k in sig_sessions if k[0] == sym and k[1] < fl.session]
            sig = signals[prior[-1]] if prior else {}
            open_[sym] = {"symbol": sym, "entry": fl.session, "entry_px": px, "qty": abs(part),
                          "side": 1 if part > 0 else -1, "stop": sig.get("tl.stop"),
                          "rr_planned": sig.get("tl.reward_risk"), "cash": -part * px - cost}
        else:
            open_[sym]["cash"] += -part * px - cost
    for sym, t in sorted(open_.items()):  # still open at the end: marked at the last close
        d, px = last[sym]
        t["cash"] += float(pos[sym]) * px
        close(t, d, px, "open at end")
    return out


def summary(out, cfg, data, label: str, tax: TaxConfig, round_trips: bool = True) -> dict:
    m = out.metrics["full"]
    ppy = get_calendar(data.calendar_name).periods_per_year
    final = {s: float(data.bars[s][-1].close) for s in data.symbols}
    tx = after_tax(out.result.equity, out.result.fills, final, tax, ppy)
    tr = trades(out.result.decisions, out.result.fills, {s: (data.bars[s][-1].session, final[s]) for s in data.symbols}) \
        if round_trips else []
    sessions = [d for d in out.result.decisions]
    in_mkt = sum(1 for d in sessions if any(float(i["held"]) != 0 for i in d["instruments"].values()))
    wins = [t for t in tr if t["pnl"] > 0]
    rs = [t["r"] for t in tr if t["r"] is not None]
    reasons: dict[str, int] = {}
    for t in tr:
        reasons[t["reason"]] = reasons.get(t["reason"], 0) + 1
    return {
        "label": label, "run_id": out.manifest["run_id"], "period": f"{m['start']} -> {m['end']}", "years": m["years"],
        "sharpe": m["sharpe"], "cagr": m["cagr"], "vol": m["ann_vol"], "max_dd": m["max_drawdown"],
        "trades": len(tr), "hit_rate": len(wins) / len(tr) if tr else None,
        "avg_r": sum(rs) / len(rs) if rs else None, "avg_days": sum(t["days"] for t in tr) / len(tr) if tr else None,
        "exit_reasons": dict(sorted(reasons.items())), "time_in_market": in_mkt / len(sessions) if sessions else None,
        "final_pre_tax": tx["final_pre_tax"], "final_after_tax": tx["final_after_tax_liquidated"],
        "cagr_after_tax": tx["cagr_after_tax_liquidated"], "tax_paid": tx["tax_paid"] + tx["tax_on_liquidation"],
        "cost_drag_bps": m.get("cost_drag_bps_ann"),
        "trade_list": [{k: (v.isoformat() if isinstance(v, dt.date) else v) for k, v in t.items()} for t in tr],
    }


def fmt(x, pct=False, nd=2):
    if x is None:
        return "-"
    return f"{x * 100:.1f} %" if pct else f"{x:,.{nd}f}"


def main(t_cfg: str, a_cfg: str, out_path: str, regime: str | None = None) -> None:
    rows = []
    base = load_config(Path(t_cfg))
    tax = TaxConfig(regime) if regime else (base.tax if base.tax.regime != "none" else TaxConfig("crypto_in"))
    data = load_market_data(base.data_dir, base.universe, end=base.run.end)
    for mode in ("SR_TARGET", "TRENDLINE_TRAIL"):
        for mult in (1.0, 2.0):
            cfg = load_config(Path(t_cfg), {"trendline_exit_mode": mode, "cost_multiplier": mult})
            out = run_backtest(cfg, RESULTS, data=data)
            rows.append(summary(out, cfg, data, f"T {mode} {mult:g}x costs", tax))
    a = load_config(Path(a_cfg))
    a_out = run_backtest(a, RESULTS, data=load_market_data(a.data_dir, a.universe, end=a.run.end))
    a_row = summary(a_out, base, data, "Strategy A (risk engine on)", tax, round_trips=False)
    a_row.update(trades=None, hit_rate=None, avg_r=None, avg_days=None, exit_reasons={}, trade_list=[])  # rebalances, no round trips
    rows.append(a_row)
    ppy = get_calendar(data.calendar_name).periods_per_year
    cap = float(base.run.initial_capital)
    bh = buy_and_hold(data, {s: 1.0 for s in data.symbols}, base.run.start, base.run.end, cap, tax, ppy)
    bench = base.run.benchmark
    bm = buy_and_hold(data, {bench: 1.0}, base.run.start, base.run.end, cap, tax, ppy) if bench in data.symbols else {}
    trials = count_trials(RESULTS, out.manifest["data_snapshot_hash"])
    print(f"Strategy T report: {Path(t_cfg).name}, {rows[0]['period']} ({rows[0]['years']} y); "
          f"{trials} distinct configs logged on this data snapshot\n")
    print("| run | Sharpe | CAGR | max DD | trades | hit | avg R | days | in mkt | final pre-tax | after tax | exits |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        print(f"| {r['label']} | {fmt(r['sharpe'])} | {fmt(r['cagr'], True)} | {fmt(r['max_dd'], True)} | {r['trades'] if r['trades'] is not None else '-'} | "
              f"{fmt(r['hit_rate'], True)} | {fmt(r['avg_r'])} | {fmt(r['avg_days'], nd=0)} | "
              f"{fmt(r['time_in_market'], True)} | {fmt(r['final_pre_tax'], nd=0)} | {fmt(r['final_after_tax'], nd=0)} | "
              f"{r['exit_reasons']} |")
    for name, b in ((f"buy and hold, equal-weight {len(data.symbols)}", bh), (f"buy and hold {bench}", bm)):
        if b and (name.startswith("buy and hold, equal") or len(data.symbols) > 1):
            print(f"| {name} | {fmt(b.get('sharpe'))} | {fmt(b.get('cagr_pre_tax'), True)} | {fmt(b.get('max_drawdown'), True)} "
                  f"| | | | | 100 % | {fmt(b.get('final_pre_tax'), nd=0)} | {fmt(b.get('final_after_tax_liquidated'), nd=0)} | |")
    print(f"(after tax: {tax.regime})")
    Path(out_path).write_text(json.dumps({"rows": rows, "buy_and_hold": bh, "benchmark": bm, "tax": tax.regime, "trials": trials}, indent=2, default=str),
                              encoding="utf-8")


if __name__ == "__main__":
    main(*sys.argv[1:5])

"""Command line: python -m quant <command> ...

  backtest      run a config, write results/<run_id>/
  reproduce     re-run a stored run's config and check the results hash matches
  calibrate     fit forecast scalars / FDM / IDM on data up to --train-end
  compare       latest signals and backtests of the Strategy A presets (baseline, v2_fast, v3_breakout) side by side
  validate      promotion report (every blueprint section 2.5 gate) for one strategy
  synth         write a seeded synthetic dataset (tests, smoke runs)
  fetch-yahoo   download free daily history for a universe (research-grade)
  db migrate | db load | db save-run
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

ENGINE_ROOT = Path(__file__).resolve().parents[2]


def _print_summary(out) -> None:
    m = out.metrics["full"]
    print(f"run_id        {out.manifest['run_id']}")
    print(f"results_hash  {out.results_hash}")
    if "sharpe" in m:
        print(f"period        {m['start']} -> {m['end']} ({m['years']} y)")
        print(f"sharpe        {m['sharpe']}   cagr {m['cagr']}   vol {m['ann_vol']}   maxDD {m['max_drawdown']}")
        print(f"skew (month)  {m['skew_monthly']}   turnover {m['turnover_ann']}x/yr   cost drag {m['cost_drag_bps_ann']} bps/yr")
    if out.run_dir:
        print(f"written to    {out.run_dir}")


def cmd_backtest(a) -> int:
    from .backtest.config import load_config
    from .backtest.runner import run_backtest

    overrides = {}
    if a.cost_multiplier is not None:
        overrides["cost_multiplier"] = a.cost_multiplier
    if a.data_dir:
        overrides["data_dir"] = a.data_dir
    if a.preset:
        overrides["preset"] = a.preset
    cfg = load_config(Path(a.config), overrides)
    out = run_backtest(cfg, Path(a.out))
    _print_summary(out)
    if a.persist == "pg":
        from .persistence.pg import save_run
        print("saved to db" if save_run(out.manifest, cfg.resolved(), out.metrics, out.results_hash) else "run already in db")
    return 0


def cmd_reproduce(a) -> int:
    from .backtest.config import load_config
    from .backtest.runner import run_backtest

    run_dir = Path(a.run_dir)
    expected = (run_dir / "results_hash.txt").read_text(encoding="utf-8").strip()
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    overrides = {"cost_multiplier": a.cost_multiplier} if a.cost_multiplier is not None else {}
    if a.data_dir:
        overrides["data_dir"] = a.data_dir
    cfg = load_config(Path(a.config), overrides)
    tmp = Path(a.out)
    out = run_backtest(cfg, tmp)
    checks = {k: (manifest[k], out.manifest[k]) for k in ("code_hash", "config_hash", "data_snapshot_hash", "seed")}
    for k, (want, got) in checks.items():
        print(f"{k:20s} {'ok ' if want == got else 'DIFF'} {got[:16] if isinstance(got, str) else got}")
    same = out.results_hash == expected
    print(f"results_hash         {'IDENTICAL' if same else 'DIFFERENT'} {out.results_hash}")
    return 0 if same else 1


def cmd_calibrate(a) -> int:
    from .backtest.calibrate import calibrate
    from .backtest.config import load_config

    overrides = {"no_calibration": True, **({"preset": a.preset} if a.preset else {})}
    cfg = load_config(Path(a.config), overrides)
    result = calibrate(cfg, dt.date.fromisoformat(a.train_end))
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({k: result[k] for k in ("train_end", "ewmac_scalars", "tsmom_scalar", "fdm", "idm")}, indent=2))
    print(f"written to {out}  (reference it from [run] calibration = \"...\")")
    return 0


def cmd_synth(a) -> int:
    from .data.synthetic import generate

    syms = a.symbols.split(",")
    generate(Path(a.out), syms, n_sessions=a.sessions, seed=a.seed, trend_strength=a.trend_strength)
    print(f"wrote {len(syms)} synthetic instruments x {a.sessions} sessions to {a.out}")
    return 0


def cmd_fetch(a) -> int:
    from .data.universe import load_universe
    from .data.yahoo import fetch_universe

    uni = load_universe(Path(a.universe))
    end = dt.date.fromisoformat(a.end) if a.end else dt.date.today()
    pairs = [(i.symbol, i.data_symbol or i.symbol) for i in sorted(uni.instruments, key=lambda x: x.symbol)]
    log = fetch_universe(pairs, Path(a.out), dt.date.fromisoformat(a.start), end)
    for e in log:
        print(e["symbol"], e.get("error") or f"{e['rows']} rows {e['first']}..{e['last']}, {e['dividends']} dividends")
    return 1 if any("error" in e for e in log) else 0


def cmd_db(a) -> int:
    from .persistence import pg

    if a.db_cmd == "migrate":
        applied = pg.migrate()
        print("applied: " + (", ".join(applied) if applied else "nothing (up to date)"))
    elif a.db_cmd == "load":
        from .backtest.config import load_config
        from .data.loader import load_market_data

        cfg = load_config(Path(a.config))
        data = load_market_data(cfg.data_dir, cfg.universe, end=cfg.run.end)
        print(f"snapshot_id {pg.load_snapshot(data, cfg.universe, a.source, a.description or cfg.run.name)}")
    elif a.db_cmd == "save-run":
        run_dir = Path(a.run_dir)
        rd = lambda n: json.loads((run_dir / n).read_text(encoding="utf-8"))  # noqa: E731
        ok = pg.save_run(rd("manifest.json"), rd("config.resolved.json"), rd("metrics.json"),
                         (run_dir / "results_hash.txt").read_text(encoding="utf-8").strip())
        print("saved" if ok else "already registered")
    return 0


def cmd_validate(a) -> int:
    from .validation.promote import validate, write_report

    cfg_path = Path(a.config).resolve()
    out_root = Path(a.out)
    out_root.mkdir(parents=True, exist_ok=True)
    print(f"validating {cfg_path.name} (each variant is a full backtest and a logged trial)")
    rep = validate(cfg_path, out_root, a.sleeve)
    report_dir = Path(a.report_dir) if a.report_dir else out_root / "promotion" / cfg_path.stem
    md = write_report(rep, report_dir)
    for k, g in rep["gates"].items():
        print(f"  {k:<16} {g['status']}")
    print(f"decision      {rep['decision']}")
    print(f"report        {md}")
    return 0


def cmd_compare(a) -> int:
    from .backtest.compare import compare, to_markdown, write_compare

    cfg_path = Path(a.config).resolve()
    presets = tuple(p.strip() for p in a.presets.split(",") if p.strip())
    train_end = dt.date.fromisoformat(a.train_end) if a.train_end else None
    print(f"comparing presets {', '.join(presets)} on {cfg_path.name} (each is a calibration plus a logged backtest)")
    rep = compare(cfg_path, presets, train_end, Path(a.out))
    md = write_compare(rep, Path(a.report_dir) if a.report_dir else Path(a.out) / "compare")
    print()
    print(to_markdown(rep))
    print(f"report        {md}")
    return 0


def cmd_gen_eg_table(a) -> int:
    from .strategies.statarb.egtable import TABLE_PATH, write_table

    t = write_table()
    q = dict(zip(t["probs"], t["quantiles"]))
    print(f"wrote {TABLE_PATH} ({t['n_sims']} simulations, T={t['t_obs']}): 1% {q[0.01]}, 5% {q[0.05]}, 10% {q[0.1]}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="quant", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("backtest")
    b.add_argument("--config", required=True)
    b.add_argument("--out", default=str(ENGINE_ROOT / "results"))
    b.add_argument("--data-dir")
    b.add_argument("--cost-multiplier", type=float)
    b.add_argument("--persist", choices=["files", "pg"], default="files")
    b.add_argument("--preset", help="Strategy A preset: baseline, v2_fast or v3_breakout (needs a matching calibration)")
    b.set_defaults(fn=cmd_backtest)

    r = sub.add_parser("reproduce")
    r.add_argument("run_dir")
    r.add_argument("--config", required=True)
    r.add_argument("--data-dir")
    r.add_argument("--cost-multiplier", type=float)
    r.add_argument("--out", default=str(ENGINE_ROOT / "results" / "_reproduce"))
    r.set_defaults(fn=cmd_reproduce)

    c = sub.add_parser("calibrate")
    c.add_argument("--config", required=True)
    c.add_argument("--train-end", required=True)
    c.add_argument("--out", required=True)
    c.add_argument("--preset", help="Strategy A preset to calibrate (default: the config's own rules)")
    c.set_defaults(fn=cmd_calibrate)

    k = sub.add_parser("compare", help="latest signals of the Strategy A presets side by side, with their backtests")
    k.add_argument("--config", required=True)
    k.add_argument("--presets", default="baseline,v2_fast,v3_breakout")
    k.add_argument("--train-end", help="calibration window end (default: the config's calibration, else the last bar)")
    k.add_argument("--out", default=str(ENGINE_ROOT / "results"))
    k.add_argument("--report-dir", help="default: <out>/compare")
    k.set_defaults(fn=cmd_compare)

    s = sub.add_parser("synth")
    s.add_argument("--out", required=True)
    s.add_argument("--symbols", default="AAA,BBB,CCC,DDD,EEE,FFF")
    s.add_argument("--sessions", type=int, default=2000)
    s.add_argument("--seed", type=int, default=7)
    s.add_argument("--trend-strength", type=float, default=1.0)
    s.set_defaults(fn=cmd_synth)

    f = sub.add_parser("fetch-yahoo")
    f.add_argument("--universe", required=True)
    f.add_argument("--out", required=True)
    f.add_argument("--start", default="1993-01-01")
    f.add_argument("--end")
    f.set_defaults(fn=cmd_fetch)

    v = sub.add_parser("validate", help="promotion report: every blueprint section 2.5 gate for one strategy")
    v.add_argument("--config", required=True)
    v.add_argument("--sleeve", help="A_trend or B_statarb (default: the config's only sleeve)")
    v.add_argument("--out", default=str(ENGINE_ROOT / "results"))
    v.add_argument("--report-dir")
    v.set_defaults(fn=cmd_validate)

    g = sub.add_parser("gen-eg-table", help="regenerate the Engle-Granger null table fixture (seeded)")
    g.set_defaults(fn=cmd_gen_eg_table)

    d = sub.add_parser("db")
    dsub = d.add_subparsers(dest="db_cmd", required=True)
    dsub.add_parser("migrate")
    dl = dsub.add_parser("load")
    dl.add_argument("--config", required=True)
    dl.add_argument("--source", default="csv")
    dl.add_argument("--description")
    ds = dsub.add_parser("save-run")
    ds.add_argument("run_dir")
    d.set_defaults(fn=cmd_db)

    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())

"""One call from config to written results."""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from pathlib import Path

from ..data.bars import MarketData
from ..data.calendars import get_calendar
from ..data.loader import load_market_data
from ..data.snapshot import snapshot_hash
from ..execution.simbroker import SimBroker
from ..core.hashing import hash_obj
from ..strategies.statarb import StatArbStrategy
from ..strategies.trend import TrendStrategy
from .config import BacktestConfig
from .engine import BacktestEngine, BacktestResult
from .manifest import build_manifest
from .metrics import summarize
from .report import write_run


@dataclass
class RunOutput:
    manifest: dict
    metrics: dict
    result: BacktestResult
    run_dir: Path | None
    results_hash: str | None


def run_backtest(cfg: BacktestConfig, out_root: Path | None = None, data: MarketData | None = None,
                 decide_on_last: bool = False) -> RunOutput:
    """decide_on_last: also take a decision at the final bar's close (its orders stay unfilled). For live-style
    signals (quant compare); a plain backtest skips it because there is no next bar to fill at."""
    if data is None:
        data = load_market_data(cfg.data_dir, cfg.universe, end=cfg.run.end)
    cal = get_calendar(data.calendar_name)
    ppy = cal.periods_per_year
    strategy = TrendStrategy(cfg.trend, periods_per_year=ppy) if "A_trend" in cfg.run.sleeves else None
    statarb = StatArbStrategy(cfg.statarb, periods_per_year=ppy) if cfg.statarb is not None else None
    broker = SimBroker(cfg.run.initial_capital, cfg.costs)
    snap = snapshot_hash(data)
    regime_key = hash_obj({"data": snap, "regime": cfg.regime.to_dict(), "benchmark": cfg.run.benchmark, "ppy": ppy,
                           "end": cfg.run.end})
    result = BacktestEngine(data, cfg.universe, strategy, cfg.sizing, broker, cfg.run, cfg.risk, cfg.portfolio,
                            statarb=statarb, regime=cfg.regime, regime_key=regime_key,
                            trend_symbols=list(cfg.trend.symbols) or None, decide_on_last=decide_on_last).run()

    kw = {"periods_per_year": ppy, "calendar": cal.name}
    metrics = {"full": summarize(result.equity, result.cost_totals, **kw), "expired_orders": result.expired_orders}
    if result.risk is not None:
        metrics["risk"] = result.risk
    if broker.tds_receivable:
        metrics["tds_receivable_at_end"] = str(broker.receivable)
    if cfg.run.train_end is not None:
        te = cfg.run.train_end.isoformat()
        metrics["in_sample"] = summarize(result.equity, until=te, **kw)
        metrics["out_of_sample"] = summarize(result.equity, after=te, **kw)

    manifest = build_manifest(cfg.config_hash(), snap, cfg.run.seed, mode="signals" if decide_on_last else "backtest")
    run_dir = results_hash = None
    if out_root is not None:
        run_dir = write_run(out_root, manifest, cfg.resolved(), result, metrics)
        results_hash = (run_dir / "results_hash.txt").read_text(encoding="utf-8").strip()
        _log_trial(out_root, manifest, results_hash)
    return RunOutput(manifest, metrics, result, run_dir, results_hash)


def _log_trial(out_root: Path, manifest: dict, results_hash: str) -> None:
    """Every distinct configuration tried on a data snapshot is a trial (input to the deflated Sharpe in M2)."""
    entry = {"run_id": manifest["run_id"], "config_hash": manifest["config_hash"], "data_snapshot_hash": manifest["data_snapshot_hash"],
             "code_hash": manifest["code_hash"], "results_hash": results_hash, "at": dt.datetime.now(dt.timezone.utc).isoformat()}
    with open(out_root / "_trial_log.jsonl", "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(entry, sort_keys=True) + "\n")


def count_trials(out_root: Path, data_snapshot_hash: str) -> int:
    path = out_root / "_trial_log.jsonl"
    if not path.exists():
        return 0
    configs = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        e = json.loads(line)
        if e["data_snapshot_hash"] == data_snapshot_hash:
            configs.add(e["config_hash"])
    return len(configs)

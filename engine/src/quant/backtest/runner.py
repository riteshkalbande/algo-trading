"""One call from config to written results."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path

from ..data.bars import MarketData
from ..data.calendars import get_calendar
from ..data.loader import load_market_data
from ..data.snapshot import snapshot_hash
from ..execution.costs import trade_cost
from ..execution.simbroker import SimBroker
from ..core.hashing import hash_obj
from ..strategies.horizon import HorizonStrategy, calibrate_horizon
from ..strategies.riskband import RiskBandStrategy
from ..strategies.trendline.adapter import TrendlineEngineStrategy
from ..strategies.statarb import StatArbStrategy
from ..strategies.trend import TrendStrategy
from .config import BacktestConfig
from .engine import BacktestEngine, BacktestResult
from .manifest import build_manifest
from .metrics import summarize
from .report import write_run
from .tax import after_tax, buy_and_hold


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
    if cfg.horizon is not None:
        cfg, strategy = _horizon_strategy(cfg, data, ppy)
    if cfg.riskband is not None:
        onchain = None
        if cfg.riskband.source == "coinmetrics":
            from ..data.coinmetrics import load as load_onchain

            path = cfg.data_dir.parent / cfg.riskband.onchain_file
            onchain = load_onchain(path)
            if cfg.run.end is not None:
                onchain = {d: r for d, r in onchain.items() if d <= cfg.run.end}
            # the on-chain file is part of the run's identity, like the bars' snapshot hash
            cfg = replace(cfg, calibration={"onchain_file": cfg.riskband.onchain_file,
                                            "onchain_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
        strategy = RiskBandStrategy(cfg.riskband, onchain)
    if cfg.trendline is not None:
        strategy = TrendlineEngineStrategy(cfg.trendline, cfg.universe, cfg.sizing.allow_short, cfg.run.fill)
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
    if cfg.tax.regime != "none":
        finals = {s: float(bs[-1].close) for s, bs in data.bars.items() if bs}
        metrics["after_tax"] = after_tax(result.equity, result.fills, finals, cfg.tax, ppy)
        weights = ({s: strategy.slot(s) for s in data.symbols} if cfg.horizon is not None
                   else {s: 1.0 for s in data.symbols})
        bh = buy_and_hold(data, weights, cfg.run.start, cfg.run.end, float(cfg.run.initial_capital), cfg.tax, ppy)
        if bh:
            metrics["buy_and_hold"] = bh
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


def _horizon_strategy(cfg: BacktestConfig, data: MarketData, ppy: int):
    """Fit Strategy H on the training window (data up to horizon.train_end only) and build it with a cost estimator
    from the engine's own cost model, so the hurdle uses the costs the backtest will charge."""
    h = cfg.horizon
    if not h.train_end:
        raise ValueError("strategy.horizon.train_end is required: scalars and betas are fitted on data up to it")
    te = dt.date.fromisoformat(h.train_end)
    if te >= cfg.run.start:
        raise ValueError("strategy.horizon.train_end must be before run.start (the test window)")
    cal = calibrate_horizon(h, data, te, ppy)
    h = replace(h, scalars=cal["scalars"], betas=cal["betas"])
    cfg = replace(cfg, horizon=h, calibration=cal, run=replace(cfg.run, train_end=te))
    costs, uni = cfg.costs, cfg.universe

    def cost_fn(sym: str, notional: float, px: float, sigma_daily: float, adv: float) -> float:
        inst = uni.get(sym)
        q = Decimal(repr(notional / px))
        p = Decimal(repr(px))
        ov = inst.fee_overrides or None
        buy = trade_cost(costs, q, p, False, inst.half_spread_bps, sigma_daily, adv, ov)
        sell = trade_cost(costs, q, p, True, inst.half_spread_bps, sigma_daily, adv, ov)
        return float(buy.total + sell.total) / notional

    strat = HorizonStrategy(h, ppy, symbols=list(data.symbols), cost_fn=cost_fn,
                            quote_volume=uni.volume_unit == "quote")
    return cfg, strat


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

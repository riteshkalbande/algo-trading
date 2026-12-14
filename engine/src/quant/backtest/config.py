"""Backtest configuration: TOML in, a fully resolved dict out.

The resolved dict (not the file) is what gets hashed, so formatting changes don't change the
config hash, and machine-specific paths are deliberately left out of it: data identity is carried
by the data snapshot hash instead.
"""

from __future__ import annotations

import datetime as dt
import json
import tomllib
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from ..core.hashing import hash_obj
from .tax import TaxConfig
from ..data.universe import Universe, load_universe
from ..execution.costs import CostConfig
from ..portfolio.allocator import PortfolioConfig
from ..portfolio.sizing import SizingConfig
from ..regime.detector import RegimeConfig
from ..risk.limits import RiskLimits
from ..strategies.horizon import HorizonConfig
from ..strategies.riskband import RiskBandConfig
from ..strategies.statarb import StatArbConfig
from ..strategies.trend import TrendConfig, apply_preset
from ..strategies.trendline import TrendlineConfig

FILL_MODES = ("next_open", "next_close")


@dataclass(frozen=True)
class RunConfig:
    name: str
    start: dt.date
    end: dt.date | None
    initial_capital: Decimal
    fill: str
    seed: int
    benchmark: str | None
    train_end: dt.date | None  # end of the calibration window, if calibrated
    sleeves: tuple[str, ...] = ("A_trend",)

    def to_dict(self) -> dict:
        d = {
            "name": self.name, "start": self.start, "end": self.end, "initial_capital": self.initial_capital,
            "fill": self.fill, "seed": self.seed, "benchmark": self.benchmark, "train_end": self.train_end,
        }
        if self.sleeves != ("A_trend",):
            d["sleeves"] = list(self.sleeves)
        return d


@dataclass(frozen=True)
class BacktestConfig:
    run: RunConfig
    universe: Universe
    trend: TrendConfig
    sizing: SizingConfig
    costs: CostConfig
    data_dir: Path
    calibration: dict | None
    source_path: Path | None = None
    risk: RiskLimits = RiskLimits()
    portfolio: PortfolioConfig = PortfolioConfig()
    statarb: StatArbConfig | None = None
    regime: RegimeConfig = RegimeConfig()
    horizon: HorizonConfig | None = None
    tax: TaxConfig = TaxConfig()
    riskband: RiskBandConfig | None = None
    trendline: TrendlineConfig | None = None

    def resolved(self) -> dict:
        extra = {}
        if self.tax.regime != "none":  # only when set, so existing configs keep their hashes
            extra["tax"] = self.tax.to_dict()
        return {**extra,
            "run": self.run.to_dict(),
            "universe": self.universe.to_dict(),
            "strategy": {**({"A_trend": self.trend.to_dict()} if "A_trend" in self.run.sleeves else {}),
                         **({"B_statarb": self.statarb.to_dict()} if self.statarb is not None else {}),
                         **({"H_horizon": self.horizon.to_dict()} if self.horizon is not None else {}),
                         **({"M_riskband": self.riskband.to_dict()} if self.riskband is not None else {}),
                         **({"T_trendline": self.trendline.to_dict()} if self.trendline is not None else {})},
            "sizing": self.sizing.to_dict(),
            "costs": self.costs.to_dict(),
            "calibration": self.calibration,
            "risk": self.risk.to_dict(),
            "portfolio": self.portfolio.to_dict(),
            "regime": self.regime.to_dict(),
        }

    def config_hash(self) -> str:
        return hash_obj(self.resolved())


def _date(v) -> dt.date | None:
    if v is None or v == "":
        return None
    if isinstance(v, dt.date):
        return v
    return dt.date.fromisoformat(str(v))


def _check_calibration_rules(calibration: dict, trend_d: dict, cal_path: Path) -> None:
    """A calibration file fitted for one rule set must not be used with another (e.g. a baseline file with v2_fast)."""
    speeds = {f"{int(f)}_{int(s)}" for f, s in trend_d.get("speeds", [(8, 32), (16, 64), (32, 128), (64, 256)])}
    missing = sorted(speeds - set(calibration["ewmac_scalars"]))
    missing += sorted(f"breakout_{n}" for n in trend_d.get("breakouts", [])
                      if str(int(n)) not in calibration.get("breakout_scalars", {}))
    if missing:
        raise ValueError(f"calibration {cal_path.name} has no scalars for {missing}: it was fitted for a different rule "
                         "set. Re-run `quant calibrate` with the same preset, or use `quant compare`.")


def load_config(path: Path, overrides: dict | None = None) -> BacktestConfig:
    path = Path(path).resolve()
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    overrides = overrides or {}
    base = path.parent
    r = raw["run"]

    trend_d = dict(raw.get("strategy", {}).get("trend", {}))
    preset = overrides.get("preset") or trend_d.pop("preset", None)
    trend_d.pop("preset", None)
    if preset:
        trend_d = apply_preset(trend_d, preset)
    sizing_d = dict(raw.get("sizing", {}))
    calibration = None
    train_end = None
    cal_file = None if overrides.get("no_calibration") else r.get("calibration")
    if cal_file:
        with open(base / cal_file, encoding="utf-8") as f:
            calibration = json.load(f)
        train_end = _date(calibration["train_end"])
        # Calibrated values override config values; explicit run-time overrides still win.
        trend_d["ewmac_scalars"] = calibration["ewmac_scalars"]
        trend_d["tsmom_scalar"] = calibration["tsmom_scalar"]
        trend_d["fdm"] = calibration["fdm"]
        if "breakout_scalars" in calibration:
            trend_d["breakout_scalars"] = calibration["breakout_scalars"]
        _check_calibration_rules(calibration, trend_d, base / cal_file)
        sizing_d["idm"] = calibration["idm"]

    costs_d = dict(raw.get("costs", {}))
    if "cost_multiplier" in overrides:
        costs_d["multiplier"] = overrides["cost_multiplier"]

    risk_d = dict(raw.get("risk", {}))
    if "risk_enabled" in overrides:
        risk_d["enabled"] = bool(overrides["risk_enabled"])

    fill = r.get("fill", "next_open")
    if fill not in FILL_MODES:
        raise ValueError(f"run.fill must be one of {FILL_MODES}")

    data_dir = Path(overrides.get("data_dir") or (base / r["data_dir"])).resolve()
    run = RunConfig(
        name=r.get("name", path.stem),
        start=_date(overrides.get("start") or r["start"]),
        end=_date(overrides.get("end") or r.get("end")),
        initial_capital=Decimal(str(r.get("initial_capital", "100000"))),
        fill=fill,
        seed=int(r.get("seed", 0)),
        benchmark=r.get("benchmark"),
        train_end=train_end,
        sleeves=tuple(r.get("sleeves", ["A_trend"])),
    )
    solo = {"H_horizon", "M_riskband", "T_trendline"}
    unknown_sleeves = set(run.sleeves) - {"A_trend", "B_statarb"} - solo
    if unknown_sleeves or not run.sleeves:
        raise ValueError(f"run.sleeves must be a non-empty subset of A_trend, B_statarb, H_horizon, M_riskband, "
                         f"T_trendline (got {list(run.sleeves)})")
    if solo & set(run.sleeves) and len(run.sleeves) > 1:
        raise ValueError("H_horizon, M_riskband and T_trendline run on their own (e.g. run.sleeves = [\"M_riskband\"])")
    trendline_cfg = None
    if "T_trendline" in run.sleeves:
        trendline_cfg = TrendlineConfig.from_dict(dict(raw.get("strategy", {}).get("trendline", {})))
        if "trendline_exit_mode" in overrides:
            trendline_cfg = TrendlineConfig.from_dict({**trendline_cfg.to_dict(),
                                                       "exit_mode": overrides["trendline_exit_mode"]})
        if RiskLimits.from_dict(risk_d).enabled:
            raise ValueError("T_trendline sizes from its stop (exact quantities): run it with [risk] enabled = false")
    riskband_cfg = None
    if "M_riskband" in run.sleeves:
        rd = dict(raw.get("strategy", {}).get("riskband", {}))
        for k in ("mode", "base_frac", "deploy_by_half", "base_ref"):
            if f"riskband_{k}" in overrides:
                rd[k] = overrides[f"riskband_{k}"]
        riskband_cfg = RiskBandConfig.from_dict(rd)
    tax_cfg = TaxConfig.from_dict(dict(raw.get("tax", {})))
    horizon_cfg = None
    if "H_horizon" in run.sleeves:
        hd = dict(raw.get("strategy", {}).get("horizon", {}))
        hd.setdefault("tax_regime", tax_cfg.regime)
        if "horizon_hurdle_mult" in overrides:
            hd["hurdle_mult"] = overrides["horizon_hurdle_mult"]
        if "horizon_tax_regime" in overrides:  # the hurdle's tax term only; the after-tax ledger still uses [tax]
            hd["tax_regime"] = overrides["horizon_tax_regime"]
        horizon_cfg = HorizonConfig.from_dict(hd)
    statarb_d = raw.get("strategy", {}).get("statarb")
    if "B_statarb" in run.sleeves and statarb_d is None:
        raise ValueError("run.sleeves includes B_statarb but there is no [strategy.statarb] table")
    for k in ("entry_z", "exit_z", "formation", "fdr_q"):
        if f"statarb_{k}" in overrides and statarb_d is not None:
            statarb_d = {**statarb_d, k: overrides[f"statarb_{k}"]}
    return BacktestConfig(
        run=run,
        universe=load_universe(base / r["universe"]),
        trend=TrendConfig.from_dict(trend_d),
        sizing=SizingConfig.from_dict(sizing_d),
        costs=CostConfig.from_dict(costs_d),
        data_dir=data_dir,
        calibration=calibration,
        source_path=path,
        risk=RiskLimits.from_dict(risk_d),
        portfolio=PortfolioConfig.from_dict(dict(raw.get("portfolio", {}))),
        statarb=StatArbConfig.from_dict(statarb_d) if "B_statarb" in run.sleeves else None,
        regime=RegimeConfig.from_dict(dict(raw.get("regime", {}))),
        horizon=horizon_cfg,
        tax=tax_cfg,
        riskband=riskband_cfg,
        trendline=trendline_cfg,
    )

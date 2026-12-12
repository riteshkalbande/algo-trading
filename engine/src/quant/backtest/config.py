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
from ..data.universe import Universe, load_universe
from ..execution.costs import CostConfig
from ..portfolio.allocator import PortfolioConfig
from ..portfolio.sizing import SizingConfig
from ..risk.limits import RiskLimits
from ..strategies.trend import TrendConfig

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

    def to_dict(self) -> dict:
        return {
            "name": self.name, "start": self.start, "end": self.end, "initial_capital": self.initial_capital,
            "fill": self.fill, "seed": self.seed, "benchmark": self.benchmark, "train_end": self.train_end,
        }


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

    def resolved(self) -> dict:
        return {
            "run": self.run.to_dict(),
            "universe": self.universe.to_dict(),
            "strategy": {"A_trend": self.trend.to_dict()},
            "sizing": self.sizing.to_dict(),
            "costs": self.costs.to_dict(),
            "calibration": self.calibration,
            "risk": self.risk.to_dict(),
            "portfolio": self.portfolio.to_dict(),
        }

    def config_hash(self) -> str:
        return hash_obj(self.resolved())


def _date(v) -> dt.date | None:
    if v is None or v == "":
        return None
    if isinstance(v, dt.date):
        return v
    return dt.date.fromisoformat(str(v))


def load_config(path: Path, overrides: dict | None = None) -> BacktestConfig:
    path = Path(path).resolve()
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    overrides = overrides or {}
    base = path.parent
    r = raw["run"]

    trend_d = dict(raw.get("strategy", {}).get("trend", {}))
    sizing_d = dict(raw.get("sizing", {}))
    calibration = None
    train_end = None
    cal_file = r.get("calibration")
    if cal_file:
        with open(base / cal_file, encoding="utf-8") as f:
            calibration = json.load(f)
        train_end = _date(calibration["train_end"])
        # Calibrated values override config values; explicit run-time overrides still win.
        trend_d["ewmac_scalars"] = calibration["ewmac_scalars"]
        trend_d["tsmom_scalar"] = calibration["tsmom_scalar"]
        trend_d["fdm"] = calibration["fdm"]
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
    )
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
    )

"""Portfolio allocator (blueprint §1.0 and §2.1 layers 2-3), read from a config's `[portfolio]` table.

Per strategy sleeve:
  τ_sleeve = min( budget_share · τ_portfolio · SDM,  quarter-Kelly cap )
  budget_share  = the sleeve's risk budget normalised over active sleeves, cut by `pair_cut` while
                  the sleeve is in a pair whose rolling correlation went above `pair_corr_on`
                  (re-armed below `pair_corr_off`)
  Kelly cap     = kelly_fraction · sharpe_haircut · validated_sharpe   (none when no validated SR)

Portfolio vol control (applied to instrument targets each decision):
  if σ_p > vol_trigger·τ  or  σ_p_stress > stress_trigger·τ:
      scale = τ / max(σ_p, σ_p_stress / stress_divisor)

The validated Sharpe must come from an earlier out-of-sample validation run, never from the
backtest being sized (that would be look-ahead).
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class SleeveConfig:
    risk_budget: float = 1.0
    validated_sharpe: float | None = None


DEFAULT_SLEEVES = {"A_trend": SleeveConfig(0.40), "B_statarb": SleeveConfig(0.25), "C_vrp": SleeveConfig(0.15),
                   "E_carry": SleeveConfig(0.20)}


@dataclass(frozen=True)
class PortfolioConfig:
    sleeves: dict[str, SleeveConfig] = field(default_factory=lambda: dict(DEFAULT_SLEEVES))
    kelly_fraction: float = 0.25
    sharpe_haircut: float = 0.5
    sdm_cap: float = 2.0
    pair_corr_on: float = 0.6
    pair_corr_off: float = 0.5
    pair_cut: float = 0.30
    vol_control: bool = True
    vol_trigger: float = 1.2
    stress_trigger: float = 1.5
    stress_divisor: float = 1.25
    stress_blend: float = 0.5
    corr_window: int = 252
    corr_min_obs: int = 126
    corr_refresh: int = 21

    @classmethod
    def from_dict(cls, d: dict) -> "PortfolioConfig":
        d = dict(d)
        sleeves = dict(DEFAULT_SLEEVES)
        for sid, sd in d.pop("sleeves", {}).items():
            unknown = set(sd) - {"risk_budget", "validated_sharpe"}
            if unknown:
                raise ValueError(f"unknown portfolio.sleeves.{sid} keys: {sorted(unknown)}")
            base = sleeves.get(sid, SleeveConfig())
            vs = sd.get("validated_sharpe", base.validated_sharpe)
            sleeves[sid] = SleeveConfig(float(sd.get("risk_budget", base.risk_budget)), None if vs is None else float(vs))
        unknown = set(d) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"unknown portfolio config keys: {sorted(unknown)}")
        kw = {}
        for k, v in d.items():
            ftype = cls.__dataclass_fields__[k].type
            kw[k] = bool(v) if ftype == "bool" else int(v) if ftype == "int" else float(v)
        cfg = cls(sleeves=sleeves, **kw)
        if not 0.0 <= cfg.stress_blend <= 1.0 or not 0.0 <= cfg.pair_cut < 1.0:
            raise ValueError("portfolio.stress_blend must be in [0, 1] and pair_cut in [0, 1)")
        if cfg.pair_corr_off > cfg.pair_corr_on:
            raise ValueError("portfolio.pair_corr_off must not exceed pair_corr_on")
        return cfg

    def to_dict(self) -> dict:
        out = {k: getattr(self, k) for k in self.__dataclass_fields__ if k != "sleeves"}
        out["sleeves"] = {sid: {"risk_budget": s.risk_budget, "validated_sharpe": s.validated_sharpe}
                          for sid, s in sorted(self.sleeves.items())}
        return out


def kelly_vol_cap(validated_sharpe: float | None, kelly_fraction: float, haircut: float) -> float | None:
    """Kelly-optimal vol equals the Sharpe ratio; cap at a fraction of the haircut SR. A non-positive SR gets 0."""
    if validated_sharpe is None:
        return None
    return max(0.0, kelly_fraction * haircut * validated_sharpe)


class PairCorrelationGuard:
    """Hysteresis on sleeve-pair correlation: cut on above `on`, restore only below `off`."""

    def __init__(self, on: float, off: float) -> None:
        self.on = on
        self.off = off
        self.cut: set[tuple[str, str]] = set()

    def update(self, pair_corr: dict[tuple[str, str], float]) -> set[tuple[str, str]]:
        for pair in sorted(pair_corr):
            c = pair_corr[pair]
            key = tuple(sorted(pair))
            if key in self.cut:
                if c < self.off:
                    self.cut.discard(key)
            elif c > self.on:
                self.cut.add(key)
        return set(self.cut)


@dataclass(frozen=True)
class SleeveAllocation:
    strategy_id: str
    budget_share: float
    vol_target: float
    kelly_cap: float | None
    binding: str  # "budget" | "kelly"


def allocate(cfg: PortfolioConfig, portfolio_tau: float, active: list[str], sdm: float = 1.0,
             cut_pairs: set[tuple[str, str]] | None = None) -> dict[str, SleeveAllocation]:
    if not active:
        return {}
    cut_pairs = cut_pairs or set()
    raw = {}
    for sid in sorted(active):
        b = cfg.sleeves.get(sid, SleeveConfig()).risk_budget
        for a, c in cut_pairs:
            if sid in (a, c):
                b *= 1.0 - cfg.pair_cut
                break
        raw[sid] = b
    total = sum(cfg.sleeves.get(sid, SleeveConfig()).risk_budget for sid in sorted(active))
    sdm = min(sdm, cfg.sdm_cap)
    out = {}
    for sid in sorted(active):
        share = raw[sid] / total if total > 0 else 0.0
        tau = share * portfolio_tau * sdm
        cap = kelly_vol_cap(cfg.sleeves.get(sid, SleeveConfig()).validated_sharpe, cfg.kelly_fraction, cfg.sharpe_haircut)
        binding = "budget"
        if cap is not None and cap < tau:
            tau, binding = cap, "kelly"
        out[sid] = SleeveAllocation(sid, share, tau, cap, binding)
    return out


def vol_control_scale(sigma_p: float, sigma_stress: float, tau: float, cfg: PortfolioConfig) -> float:
    if tau <= 0.0:
        return 1.0
    if sigma_p > cfg.vol_trigger * tau or sigma_stress > cfg.stress_trigger * tau:
        denom = max(sigma_p, sigma_stress / cfg.stress_divisor)
        if denom > 0.0:
            return min(1.0, tau / denom)
    return 1.0

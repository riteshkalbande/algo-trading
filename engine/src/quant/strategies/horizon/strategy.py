"""Strategy H: daily / weekly / monthly expected-move forecasts, traded only past a cost-and-tax hurdle.

Spec and test protocol: research/hypotheses/H_horizon_hurdle.md (written before any backtest).

For each instrument and horizon h:
    x_h      mean of the horizon's scaled trend rules (EWMAC / breakout / TSMOM), capped at ±20
    E[R_h]   = β_h · (x_h / 10) · σ_d · √h          (β_h fitted on the training window; no intercept)
    cost     round-trip cost of a full slot, from the engine's cost model (fees, taxes on turnover, spread, impact)
    drag     expected income tax on the gain: τ·E[max(R,0)] with no loss set-off (Indian crypto),
             τ·max(E[R],0) where losses can be set off (equities)
    fires    long  if E[R_h] − drag ≥ m·cost;   exit if E[R_h] ≤ −m·cost
Positions: flat → full slot when some horizon fires long and none fires exit; long → flat on the reverse;
otherwise nothing trades (no rebalancing for drift). Long-only.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable

from ...core import detmath
from ...core.context import Context
from ...data.bars import Bar
from ...features.trend import EMA, Breakout, Lagged, ewmac_raw, tsmom_raw
from ...features.vol import EWMAVol
from ..base import Forecast, Strategy

HORIZONS = ("daily", "weekly", "monthly")
# Pre-registered rule sets per horizon (H_horizon_hurdle.md). TSMOM's lookback is the config's tsmom_lookback.
HORIZON_RULES = {
    "daily": ("ewmac_2_8", "ewmac_4_16"),
    "weekly": ("ewmac_8_32", "breakout_20"),
    "monthly": ("ewmac_16_64", "ewmac_32_128", "breakout_40", "tsmom"),
}
SPEEDS = ((2, 8), (4, 16), (8, 32), (16, 64), (32, 128))
BREAKOUTS = (20, 40)
# Tax regimes for the hurdle: short-term rate incl. 4 % cess, and whether losses can be set off against gains.
TAX_REGIMES = {
    "crypto_in": {"st_rate": 0.312, "set_off": False},
    "equity_in": {"st_rate": 0.208, "set_off": True},
    "foreign_in": {"st_rate": 0.312, "set_off": True},
    "none": {"st_rate": 0.0, "set_off": True},
}

# (symbol, notional, price, sigma_daily, adv_units) -> round-trip cost as a fraction of notional
CostFn = Callable[[str, float, float, float, float], float]


@dataclass(frozen=True)
class HorizonConfig:
    horizons: dict[str, int] = field(default_factory=lambda: {"daily": 1, "weekly": 5, "monthly": 21})
    tsmom_lookback: int = 252
    vol_span: int = 32
    forecast_cap: float = 20.0
    hurdle_mult: float = 1.0  # m; 0 = trade on any sign change (and the tax term is dropped too)
    tax_regime: str = "none"
    weights: dict[str, float] = field(default_factory=dict)  # slot shares; empty = equal over the universe
    max_invested: float = 0.98  # slots scale to this share of NAV (the rest covers fees)
    train_end: str = ""  # calibration window end (ISO date); the runner fits scalars and betas on data up to it
    min_history: int = 256
    # filled by calibration, never by hand
    scalars: dict[str, float] = field(default_factory=dict)
    betas: dict[str, float] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict) -> "HorizonConfig":
        kw = dict(d)
        unknown = set(kw) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"unknown horizon config keys: {sorted(unknown)}")
        for k in ("horizons", "weights", "scalars", "betas"):
            if k in kw:
                kw[k] = {str(a): (int(b) if k == "horizons" else float(b)) for a, b in kw[k].items()}
        if "train_end" in kw:
            kw["train_end"] = str(kw["train_end"])
        cfg = cls(**kw)
        if set(cfg.horizons) != set(HORIZONS) or any(v < 1 for v in cfg.horizons.values()):
            raise ValueError(f"horizon.horizons must give daily, weekly and monthly lengths >= 1 (got {cfg.horizons})")
        if cfg.tax_regime not in TAX_REGIMES:
            raise ValueError(f"horizon.tax_regime must be one of {sorted(TAX_REGIMES)}")
        if cfg.hurdle_mult < 0 or not 0 < cfg.max_invested <= 1:
            raise ValueError("horizon.hurdle_mult must be >= 0 and horizon.max_invested in (0, 1]")
        return cfg

    def to_dict(self) -> dict:
        return {
            "horizons": dict(sorted(self.horizons.items())), "tsmom_lookback": self.tsmom_lookback,
            "vol_span": self.vol_span, "forecast_cap": self.forecast_cap, "hurdle_mult": self.hurdle_mult,
            "tax_regime": self.tax_regime, "weights": dict(sorted(self.weights.items())),
            "max_invested": self.max_invested, "train_end": self.train_end, "min_history": self.min_history,
            "scalars": dict(sorted(self.scalars.items())), "betas": dict(sorted(self.betas.items())),
        }

    @property
    def rule_names(self) -> list[str]:
        return [f"ewmac_{f}_{s}" for f, s in SPEEDS] + [f"breakout_{n}" for n in BREAKOUTS] + ["tsmom"]


def expected_positive_part(mu: float, s: float) -> float:
    """E[max(R, 0)] for R ~ N(mu, s²)."""
    if s <= 0.0:
        return mu if mu > 0.0 else 0.0
    z = mu / s
    phi = detmath.exp(-0.5 * z * z) / math.sqrt(2.0 * math.pi)
    return s * phi + mu * detmath.norm_cdf(z)


def tax_drag(mu: float, s: float, regime: str) -> float:
    r = TAX_REGIMES[regime]
    if r["st_rate"] == 0.0:
        return 0.0
    if r["set_off"]:
        return r["st_rate"] * (mu if mu > 0.0 else 0.0)
    return r["st_rate"] * expected_positive_part(mu, s)


def fire(mu: float, s: float, cost: float, m: float, regime: str) -> int:
    """+1 if the expected gain clears costs and tax, -1 if the expected loss exceeds costs, else 0. With m = 0 the
    hurdle is off entirely (no tax term): any positive or negative expected move fires."""
    if m == 0.0:
        return 1 if mu > 0.0 else -1 if mu < 0.0 else 0
    if mu - tax_drag(mu, s, regime) >= m * cost and mu > 0.0:
        return 1
    if mu <= -m * cost and mu < 0.0:
        return -1
    return 0


class _State:
    def __init__(self, cfg: HorizonConfig, ppy: int) -> None:
        self.vol = EWMAVol(cfg.vol_span, blend_long_run=True, periods_per_year=ppy)
        self.emas = [(EMA(f), EMA(s)) for f, s in SPEEDS]
        self.breakouts = [Breakout(n) for n in BREAKOUTS]
        self.lagged = Lagged(cfg.tsmom_lookback)
        self.n = 0
        self.tr = 1.0
        self.close = 0.0
        self.adv: list[float] = []  # last 20 sessions of volume in units


class HorizonStrategy(Strategy):
    strategy_id = "H_horizon"

    def __init__(self, cfg: HorizonConfig, periods_per_year: int = 252, symbols: list[str] | None = None,
                 cost_fn: CostFn | None = None, quote_volume: bool = False) -> None:
        self.cfg = cfg
        self.ppy = periods_per_year
        self.symbols = sorted(symbols or [])
        self.cost_fn = cost_fn
        self.quote_volume = quote_volume
        self._st: dict[str, _State] = {}

    # -- bars -----------------------------------------------------------------------------------
    def on_bar(self, bar: Bar) -> None:
        st = self._st.get(bar.symbol)
        if st is None:
            st = self._st[bar.symbol] = _State(self.cfg, self.ppy)
        if bar.ret is not None:
            st.vol.update(bar.ret)
        for fast, slow in st.emas:
            fast.update(bar.tr)
            slow.update(bar.tr)
        for b in st.breakouts:
            b.update(bar.tr)
        st.lagged.update(bar.tr)
        st.n += 1
        st.tr = bar.tr
        st.close = float(bar.close)
        units = float(bar.volume) / st.close if self.quote_volume and st.close > 0 else float(bar.volume)
        st.adv.append(units)
        if len(st.adv) > 20:
            st.adv.pop(0)

    def ready(self, symbol: str) -> bool:
        st = self._st.get(symbol)
        return (st is not None and st.n >= self.cfg.min_history and st.vol.ready and st.lagged.ready
                and all(b.ready for b in st.breakouts))

    def raw_rules(self, symbol: str) -> dict[str, float] | None:
        if not self.ready(symbol):
            return None
        st = self._st[symbol]
        sd = st.vol.sigma_daily
        out = {f"ewmac_{f}_{s}": ewmac_raw(ef.value, es.value, st.tr, sd) for (f, s), (ef, es) in zip(SPEEDS, st.emas)}
        for n, b in zip(BREAKOUTS, st.breakouts):
            out[f"breakout_{n}"] = b.value
        out["tsmom"] = tsmom_raw(st.tr, st.lagged.value_lagged(), st.vol.sigma_ann)
        return out

    def horizon_signals(self, raw: dict[str, float]) -> dict[str, float]:
        cap = self.cfg.forecast_cap
        scaled = {k: max(-cap, min(cap, v * self.cfg.scalars.get(k, 1.0))) for k, v in raw.items()}
        out = {}
        for h in HORIZONS:
            rules = HORIZON_RULES[h]
            tot = 0.0
            for r in rules:
                tot += scaled[r]
            out[h] = max(-cap, min(cap, tot / len(rules)))
        return out

    def slot(self, symbol: str) -> float:
        w = self.cfg.weights
        if w:
            total = sum(w.values())
            share = w.get(symbol, 0.0) / total if total > 0 else 0.0
        else:
            share = 1.0 / len(self.symbols) if self.symbols else 1.0
        return share * self.cfg.max_invested

    # -- decisions ------------------------------------------------------------------------------
    def forecasts(self, ctx: Context) -> dict[str, Forecast]:
        cfg = self.cfg
        out: dict[str, Forecast] = {}
        nav = float(ctx.nav)
        for sym in sorted(self._st):
            if ctx.view.latest(sym) is None:
                continue
            raw = self.raw_rules(sym)
            if raw is None:
                continue
            st = self._st[sym]
            sd = st.vol.sigma_daily
            xs = self.horizon_signals(raw)
            slot = self.slot(sym)
            notional = slot * nav
            adv = sum(st.adv) / len(st.adv) if st.adv else 0.0
            cost = self.cost_fn(sym, notional, st.close, sd, adv) if (self.cost_fn and notional > 0) else 0.0
            feats: dict[str, float] = {"hz.cost_rt": cost, "hz.slot": slot}
            longs = exits = 0
            for h in HORIZONS:
                n = cfg.horizons[h]
                beta = cfg.betas.get(h, 0.0)
                s = sd * math.sqrt(n)
                mu = beta * (xs[h] / 10.0) * s if beta > 0 else 0.0
                f = fire(mu, s, cost, cfg.hurdle_mult, cfg.tax_regime) if beta > 0 else 0
                longs += f > 0
                exits += f < 0
                feats[f"hz.x_{h}"] = xs[h]
                feats[f"hz.mu_{h}"] = mu
                feats[f"hz.drag_{h}"] = tax_drag(mu, s, cfg.tax_regime) if cfg.hurdle_mult > 0 else 0.0
                feats[f"hz.fire_{h}"] = float(f)
            held = ctx.positions.get(sym)
            is_long = held is not None and held > 0
            if not is_long and longs and not exits:
                weight, hold, action = slot, False, 1.0  # enter
            elif is_long and exits and not longs:
                weight, hold, action = 0.0, False, -1.0  # exit
            else:
                weight, hold, action = (slot if is_long else 0.0), True, 0.0
            feats["hz.action"] = action
            out[sym] = Forecast(sym, xs["monthly"], st.vol.sigma_ann, sd, feats, target_weight=weight, hold=hold)
        return out

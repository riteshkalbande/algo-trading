"""Strategy A: diversified time-series momentum (Carver-style EWMAC blend + 12-month TSMOM).

Signals use the causal total-return index (`bar.tr`), never raw prices, so dividends and splits
do not create fake trends. Parameters are fixed literature values; only the forecast scalars and
FDM may be calibrated, and only on a training window (see quant.backtest.calibrate).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ...core.context import Context
from ...data.bars import Bar
from ...features.trend import EMA, Breakout, Lagged, VolumeThrust, combine, ewmac_raw, scale_and_cap, tsmom_raw
from ...features.vol import EWMAVol
from ..base import Forecast, Strategy

# Carver (2015) forecast scalars for EWMAC with σ in daily price units.
DEFAULT_EWMAC_SCALARS = {"8_32": 5.3, "16_64": 3.75, "32_128": 2.65, "64_256": 1.87}
# E|r_252/σ_ann| ≈ 0.8 under a near-driftless normal, so 10/0.8. Calibrate on a training window.
DEFAULT_TSMOM_SCALAR = 12.5
# Breakout raw output lies in [−0.5, 0.5]; Carver's scalars for 40·raw are ~0.7–1.0, i.e. ~30 on raw. Calibrate.
DEFAULT_BREAKOUT_SCALAR = 30.0


@dataclass(frozen=True)
class TrendConfig:
    speeds: tuple[tuple[int, int], ...] = ((8, 32), (16, 64), (32, 128), (64, 256))
    tsmom_lookback: int = 252
    use_tsmom: bool = True
    vol_span: int = 32
    vol_blend_long_run: bool = True
    forecast_cap: float = 20.0
    ewmac_scalars: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_EWMAC_SCALARS))
    tsmom_scalar: float = DEFAULT_TSMOM_SCALAR
    fdm: float = 1.15
    min_history: int = 256  # bars before an instrument may trade (slowest EMA span)
    symbols: tuple[str, ...] = ()  # instruments this sleeve trades; empty = the whole universe
    # Breakout rules over these lookbacks (empty = none) and their forecast scalars, keyed by lookback.
    breakouts: tuple[int, ...] = ()
    breakout_scalars: dict[str, float] = field(default_factory=dict)
    # Long-only spot: floor every rule's scaled forecast at 0 before blending, so a bearish rule cannot cancel a
    # bullish one (it only fails to add). Off by default.
    rule_floor: bool = False
    # Rule R: after a volume-confirmed thrust out of a >= 20 % drawdown, hold the forecast at >= thrust_floor for
    # thrust_hold sessions. thrust_k/m: return in sigmas and volume as a multiple of its 30-session median. Off by default.
    thrust: bool = False
    thrust_k: float = 2.0
    thrust_m: float = 1.2
    thrust_hold: int = 20
    thrust_floor: float = 10.0

    @property
    def rule_names(self) -> list[str]:
        names = [f"ewmac_{f}_{s}" for f, s in self.speeds]
        names += [f"breakout_{n}" for n in self.breakouts]
        if self.use_tsmom:
            names.append(f"tsmom_{self.tsmom_lookback}")
        return names

    @classmethod
    def from_dict(cls, d: dict) -> "TrendConfig":
        kw = dict(d)
        if "speeds" in kw:
            kw["speeds"] = tuple(tuple(int(x) for x in p) for p in kw["speeds"])
        if "symbols" in kw:
            kw["symbols"] = tuple(sorted(str(x) for x in kw["symbols"]))
        if "ewmac_scalars" in kw:
            kw["ewmac_scalars"] = {str(k): float(v) for k, v in kw["ewmac_scalars"].items()}
        if "breakouts" in kw:
            kw["breakouts"] = tuple(int(x) for x in kw["breakouts"])
        if "breakout_scalars" in kw:
            kw["breakout_scalars"] = {str(k): float(v) for k, v in kw["breakout_scalars"].items()}
        allowed = set(cls.__dataclass_fields__)
        unknown = set(kw) - allowed
        if unknown:
            raise ValueError(f"unknown trend config keys: {sorted(unknown)}")
        return cls(**kw)

    def to_dict(self) -> dict:
        return {
            "speeds": [list(p) for p in self.speeds], "tsmom_lookback": self.tsmom_lookback, "use_tsmom": self.use_tsmom,
            "vol_span": self.vol_span, "vol_blend_long_run": self.vol_blend_long_run, "forecast_cap": self.forecast_cap,
            "ewmac_scalars": dict(sorted(self.ewmac_scalars.items())), "tsmom_scalar": self.tsmom_scalar, "fdm": self.fdm,
            "min_history": self.min_history,
            **({"symbols": list(self.symbols)} if self.symbols else {}),
            # new fields appear only when used, so existing configs keep their hashes
            **({"breakouts": list(self.breakouts), "breakout_scalars": dict(sorted(self.breakout_scalars.items()))}
               if self.breakouts else {}),
            **({"rule_floor": True} if self.rule_floor else {}),
            **({"thrust": True, "thrust_k": self.thrust_k, "thrust_m": self.thrust_m, "thrust_hold": self.thrust_hold,
                "thrust_floor": self.thrust_floor} if self.thrust else {}),
        }

    def breakout_scalar(self, n: int) -> float:
        return self.breakout_scalars.get(str(n), DEFAULT_BREAKOUT_SCALAR)


class _InstrumentState:
    def __init__(self, cfg: TrendConfig, periods_per_year: int) -> None:
        self.vol = EWMAVol(cfg.vol_span, blend_long_run=cfg.vol_blend_long_run, periods_per_year=periods_per_year)
        self.emas = [(EMA(f), EMA(s)) for f, s in cfg.speeds]
        self.lagged = Lagged(cfg.tsmom_lookback)
        self.breakouts = [Breakout(n) for n in cfg.breakouts]
        self.thrust = VolumeThrust(cfg.thrust_k, cfg.thrust_m, cfg.thrust_hold) if cfg.thrust else None
        self.n = 0
        self.last_tr = 1.0


class TrendStrategy(Strategy):
    strategy_id = "A_trend"

    def __init__(self, cfg: TrendConfig, periods_per_year: int = 252) -> None:
        self.cfg = cfg
        self.periods_per_year = periods_per_year
        for f, s in cfg.speeds:
            if f"{f}_{s}" not in cfg.ewmac_scalars:
                raise ValueError(f"missing forecast scalar for EWMAC {f}/{s}")
        self._state: dict[str, _InstrumentState] = {}

    def on_bar(self, bar: Bar) -> None:
        st = self._state.get(bar.symbol)
        if st is None:
            st = self._state[bar.symbol] = _InstrumentState(self.cfg, self.periods_per_year)
        if bar.ret is not None:
            st.vol.update(bar.ret)
        for fast, slow in st.emas:
            fast.update(bar.tr)
            slow.update(bar.tr)
        st.lagged.update(bar.tr)
        for b in st.breakouts:
            b.update(bar.tr)
        if st.thrust is not None:
            st.thrust.update(bar.tr, bar.ret, float(bar.volume))
        st.n += 1
        st.last_tr = bar.tr

    def raw_forecasts(self, symbol: str) -> dict[str, float] | None:
        """Unscaled rule outputs (used by calibration). None until the instrument is warm."""
        st = self._state.get(symbol)
        cfg = self.cfg
        if st is None or st.n < cfg.min_history or not st.vol.ready:
            return None
        if cfg.use_tsmom and not st.lagged.ready:
            return None
        if any(not b.ready for b in st.breakouts):
            return None
        sd = st.vol.sigma_daily
        out = {}
        for (f, s), (ef, es) in zip(cfg.speeds, st.emas):
            out[f"ewmac_{f}_{s}"] = ewmac_raw(ef.value, es.value, st.last_tr, sd)
        for n, b in zip(cfg.breakouts, st.breakouts):
            out[f"breakout_{n}"] = b.value
        if cfg.use_tsmom:
            out[f"tsmom_{cfg.tsmom_lookback}"] = tsmom_raw(st.last_tr, st.lagged.value_lagged(), st.vol.sigma_ann)
        return out

    def scaled_forecasts(self, raw: dict[str, float]) -> dict[str, float]:
        cfg = self.cfg
        out = {}
        for f, s in cfg.speeds:
            k = f"ewmac_{f}_{s}"
            out[k] = scale_and_cap(raw[k], cfg.ewmac_scalars[f"{f}_{s}"], cfg.forecast_cap)
        for n in cfg.breakouts:
            k = f"breakout_{n}"
            out[k] = scale_and_cap(raw[k], cfg.breakout_scalar(n), cfg.forecast_cap)
        if cfg.use_tsmom:
            k = f"tsmom_{cfg.tsmom_lookback}"
            out[k] = scale_and_cap(raw[k], cfg.tsmom_scalar, cfg.forecast_cap)
        return out

    def forecasts(self, ctx: Context) -> dict[str, Forecast]:
        cfg = self.cfg
        names = cfg.rule_names
        weights = [1.0 / len(names)] * len(names)  # equal weights: no optimisation
        out: dict[str, Forecast] = {}
        for sym in sorted(self._state):
            latest = ctx.view.latest(sym)
            if latest is None:
                continue
            raw = self.raw_forecasts(sym)
            if raw is None:
                continue
            scaled = self.scaled_forecasts(raw)
            votes = [scaled[n] for n in names]
            if cfg.rule_floor:
                votes = [v if v > 0.0 else 0.0 for v in votes]
            combined = combine(votes, weights, cfg.fdm, cfg.forecast_cap)
            st = self._state[sym]
            features = {f"raw.{k}": v for k, v in raw.items()}
            features.update({f"scaled.{k}": v for k, v in scaled.items()})
            if st.thrust is not None:
                features["thrust.active"] = 1.0 if st.thrust.active else 0.0
                if st.thrust.active and combined < cfg.thrust_floor:
                    combined = cfg.thrust_floor
            out[sym] = Forecast(sym, combined, st.vol.sigma_ann, st.vol.sigma_daily, features)
        return out

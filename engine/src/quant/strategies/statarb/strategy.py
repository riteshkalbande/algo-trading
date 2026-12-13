"""Strategy B: cointegrated pairs with Ornstein-Uhlenbeck mean reversion (blueprint §1.B).

Every `reform_every` sessions, on the trailing `formation` sessions of each candidate pair (same group):
  1. prefilter: correlation of daily total-return returns ≥ min_corr
  2. Engle-Granger: ln TR_a = α + β·ln TR_b + e, Dickey-Fuller τ on e, p-value from the simulated
     null table; Benjamini-Hochberg across all candidates tested at this formation (q < fdr_q)
  3. OU via AR(1) on the spread s = ln TR_a − β·ln TR_b:  s_t = c + b·s_{t−1} + ε
        half-life = ln 2 / (−ln b),  μ = c/(1−b),  σ_eq = σ_ε / √(1−b²)
     tradeable only if min_half_life ≤ half-life ≤ max_half_life
Each session, z = (s − μ)/σ_eq with the pair's formation parameters:
  entry  z > +entry_z: short the spread (short a, long β·b);  z < −entry_z: long the spread
  exit   long: z > −exit_z;  short: z < +exit_z
  stops  |z| > stop_z, or held longer than time_stop_mult × half-life
  break  at a re-formation, an open pair whose Engle-Granger p > break_p is closed and blacklisted
Regime filter: no new entries when VP > regime_vp_max, HMM stress probability > regime_hmm_p, or the
average-correlation percentile > regime_corr_pct.

Like every strategy it never sizes in cash: it returns pair signals (direction, β, spread volatility)
and the portfolio layer turns them into leg quantities. Ex-dividend / earnings event filters are not
applied: future ex-dates are not in the point-in-time data, and ETFs have no earnings.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

from ...core.context import Context
from ...core.detmath import LN2, log
from ...data.bars import Bar
from ...features.vol import EWMAVol
from ..base import Strategy
from .egtable import eg_statistic, p_value


@dataclass(frozen=True)
class StatArbConfig:
    groups: dict = field(default_factory=dict)  # group name -> list of symbols; pairs only within a group
    formation: int = 252
    reform_every: int = 21
    min_corr: float = 0.5
    fdr_q: float = 0.05
    min_half_life: float = 2.0
    max_half_life: float = 30.0
    entry_z: float = 2.0
    exit_z: float = 0.5
    stop_z: float = 4.0
    time_stop_mult: float = 3.0
    break_p: float = 0.10
    blacklist: int = 60
    max_pairs: int = 10
    pdm: float = 1.5  # pair diversification multiplier (like the IDM), applied in sizing
    regime_vp_max: float = 0.90
    regime_hmm_p: float = 0.70
    regime_corr_pct: float = 0.90
    vol_span: int = 32

    @property
    def symbols(self) -> list[str]:
        return sorted({s for syms in self.groups.values() for s in syms})

    @classmethod
    def from_dict(cls, d: dict) -> "StatArbConfig":
        d = dict(d)
        groups = {str(k): sorted(str(s) for s in v) for k, v in d.pop("groups", {}).items()}
        unknown = set(d) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"unknown statarb config keys: {sorted(unknown)}")
        kw = {}
        for k, v in d.items():
            kw[k] = int(v) if cls.__dataclass_fields__[k].type == "int" else float(v)
        cfg = cls(groups=groups, **kw)
        if not 0 < cfg.exit_z < cfg.entry_z < cfg.stop_z:
            raise ValueError("statarb needs 0 < exit_z < entry_z < stop_z")
        return cfg

    def to_dict(self) -> dict:
        out = {k: getattr(self, k) for k in self.__dataclass_fields__ if k != "groups"}
        out["groups"] = {k: list(v) for k, v in sorted(self.groups.items())}
        return out


@dataclass(frozen=True)
class PairParams:
    a: str
    b: str
    beta: float
    mu: float
    sigma_eq: float
    sigma_eps: float  # daily std of the spread's innovation: the spread's daily risk
    half_life: float
    p_value: float
    formed: int  # session index of the formation


@dataclass(frozen=True)
class PairSignal:
    a: str
    b: str
    direction: int  # +1 long spread (long a, short β·b), −1 short spread
    beta: float
    sigma_spread_daily: float
    z: float
    half_life: float
    opened: int

    @property
    def key(self) -> str:
        return f"{self.a}/{self.b}"


def benjamini_hochberg(pvals: list[tuple[str, float]], q: float) -> set[str]:
    """Keys rejected at FDR q: the largest k with p_(k) ≤ k/m · q, and every key ranked at or below it."""
    m = len(pvals)
    ranked = sorted(pvals, key=lambda kv: (kv[1], kv[0]))
    cut = 0
    for k, (_, p) in enumerate(ranked, start=1):
        if p <= k / m * q:
            cut = k
    return {key for key, _ in ranked[:cut]}


def ar1(s: list[float]) -> tuple[float, float, float] | None:
    """OLS of s_t on s_{t−1} with a constant: (c, b, σ_ε)."""
    n = len(s) - 1
    if n < 10:
        return None
    mx = my = 0.0
    for t in range(1, len(s)):
        mx += s[t - 1]
        my += s[t]
    mx /= n
    my /= n
    sxx = sxy = 0.0
    for t in range(1, len(s)):
        dx = s[t - 1] - mx
        sxx += dx * dx
        sxy += dx * (s[t] - my)
    if sxx <= 0:
        return None
    b = sxy / sxx
    c = my - b * mx
    ssr = 0.0
    for t in range(1, len(s)):
        u = s[t] - c - b * s[t - 1]
        ssr += u * u
    return c, b, math.sqrt(ssr / (n - 2))


def _corr(x: list[float], y: list[float]) -> float:
    n = len(x)
    mx = my = 0.0
    for a, b in zip(x, y):
        mx += a
        my += b
    mx /= n
    my /= n
    sxy = sxx = syy = 0.0
    for a, b in zip(x, y):
        sxy += (a - mx) * (b - my)
        sxx += (a - mx) * (a - mx)
        syy += (b - my) * (b - my)
    if sxx <= 0 or syy <= 0:
        return 0.0
    return sxy / math.sqrt(sxx * syy)


class StatArbStrategy(Strategy):
    strategy_id = "B_statarb"

    def __init__(self, cfg: StatArbConfig, periods_per_year: int = 252) -> None:
        self.cfg = cfg
        self.periods_per_year = periods_per_year
        self._lntr: dict[str, deque] = {s: deque(maxlen=cfg.formation + 1) for s in cfg.symbols}
        self._vol: dict[str, EWMAVol] = {s: EWMAVol(cfg.vol_span, periods_per_year=periods_per_year) for s in cfg.symbols}
        self._n = 0  # decision counter
        self._params: dict[str, PairParams] = {}  # currently tradeable pairs (latest formation)
        self._open: dict[str, tuple[PairParams, int, int]] = {}  # key -> (params used, direction, opened at)
        self._blacklist: dict[str, int] = {}  # key -> decision index until which entries are blocked
        self.last_formation: dict = {}
        self.events: list[dict] = []  # entries/exits of the latest decision (for the decision record)
        self.round_trips: list[dict] = []

    # -- data --------------------------------------------------------------------------------------
    def on_bar(self, bar: Bar) -> None:
        q = self._lntr.get(bar.symbol)
        if q is None:
            return
        q.append((bar.session, log(float(bar.tr))))
        if bar.ret is not None:
            self._vol[bar.symbol].update(bar.ret)

    def sigma(self, symbol: str) -> tuple[float, float] | None:
        v = self._vol.get(symbol)
        if v is None or not v.ready:
            return None
        return v.sigma_ann, v.sigma_daily

    def _aligned(self, a: str, b: str, n: int) -> tuple[list[float], list[float]] | None:
        qa, qb = self._lntr[a], self._lntr[b]
        if len(qa) < n or len(qb) < n:
            return None
        db = dict(qb)
        xa, xb = [], []
        for sess, v in qa:
            w = db.get(sess)
            if w is not None:
                xa.append(v)
                xb.append(w)
        if len(xa) < n:
            return None
        return xa[-n:], xb[-n:]

    def _candidates(self) -> list[tuple[str, str]]:
        out = set()
        for syms in self.cfg.groups.values():
            s = sorted(syms)
            for i in range(len(s)):
                for j in range(i + 1, len(s)):
                    out.add((s[i], s[j]))
        return sorted(out)

    # -- formation ---------------------------------------------------------------------------------
    def _form(self) -> None:
        cfg = self.cfg
        tested: list[tuple[str, float]] = []
        fits: dict[str, tuple] = {}
        n_corr = 0
        for a, b in self._candidates():
            series = self._aligned(a, b, cfg.formation)
            if series is None:
                continue
            ya, xb = series
            ra = [ya[t] - ya[t - 1] for t in range(1, len(ya))]
            rb = [xb[t] - xb[t - 1] for t in range(1, len(xb))]
            if _corr(ra, rb) < cfg.min_corr:
                continue
            n_corr += 1
            tau, alpha, beta, _ = eg_statistic(ya, xb)
            key = f"{a}/{b}"
            p = p_value(tau)
            tested.append((key, p))
            fits[key] = (a, b, beta, ya, xb, p)
        selected = benjamini_hochberg(tested, cfg.fdr_q)
        params = {}
        for key in sorted(selected):
            a, b, beta, ya, xb, p = fits[key]
            s = [ya[t] - beta * xb[t] for t in range(len(ya))]
            fit = ar1(s)
            if fit is None:
                continue
            c, phi, sig = fit
            if not 0.0 < phi < 1.0 or sig <= 0:
                continue
            hl = LN2 / (-log(phi))
            if not cfg.min_half_life <= hl <= cfg.max_half_life:
                continue
            params[key] = PairParams(a, b, beta, c / (1.0 - phi), sig / math.sqrt(1.0 - phi * phi), sig, hl, p, self._n)
        # relationship break for open pairs (re-test on the latest window)
        broken = []
        for key in sorted(self._open):
            p_now = dict(tested).get(key)
            if p_now is None:
                pp = self._open[key][0]
                series = self._aligned(pp.a, pp.b, cfg.formation)
                p_now = p_value(eg_statistic(*series)[0]) if series is not None else 1.0
            if p_now > cfg.break_p:
                broken.append(key)
        for key in broken:
            self._close(key, "break")
            self._blacklist[key] = self._n + cfg.blacklist
        self._params = params
        self.last_formation = {"at": self._n, "candidates": len(self._candidates()), "passed_corr": n_corr,
                               "fdr_selected": len(selected), "tradeable": sorted(params), "broken": broken}

    # -- signals -----------------------------------------------------------------------------------
    def _z(self, pp: PairParams) -> float | None:
        qa, qb = self._lntr[pp.a], self._lntr[pp.b]
        if not qa or not qb or qa[-1][0] != qb[-1][0]:
            return None  # need both legs' prices from the same session
        s = qa[-1][1] - pp.beta * qb[-1][1]
        return (s - pp.mu) / pp.sigma_eq

    def _close(self, key: str, why: str, z: float | None = None) -> None:
        pp, d, opened = self._open.pop(key)
        ev = {"pair": key, "action": "close", "why": why, "z": z, "held": self._n - opened, "direction": d}
        self.events.append(ev)
        self.round_trips.append(ev)

    def entries_allowed(self, regime) -> bool:
        cfg = self.cfg
        if regime is None:
            return True
        if regime.vol_pct is not None and regime.vol_pct > cfg.regime_vp_max:
            return False
        if regime.hmm_p_stress is not None and regime.hmm_p_stress > cfg.regime_hmm_p:
            return False
        if regime.corr_pct is not None and regime.corr_pct > cfg.regime_corr_pct:
            return False
        return True

    def pair_signals(self, ctx: Context, regime=None) -> list[PairSignal]:
        cfg = self.cfg
        self.events = []
        if self._n % cfg.reform_every == 0:
            self._form()
        # exits and stops on open pairs
        for key in sorted(self._open):
            pp, d, opened = self._open[key]
            z = self._z(pp)
            if z is None:
                continue
            if abs(z) > cfg.stop_z:
                self._close(key, "stop_z", z)
            elif self._n - opened > cfg.time_stop_mult * pp.half_life:
                self._close(key, "time_stop", z)
            elif (d > 0 and z > -cfg.exit_z) or (d < 0 and z < cfg.exit_z):
                self._close(key, "exit", z)
        # entries, strongest |z| first
        if self.entries_allowed(regime):
            cands = []
            for key, pp in self._params.items():
                if key in self._open or self._blacklist.get(key, -1) >= self._n:
                    continue
                z = self._z(pp)
                if z is not None and cfg.entry_z < abs(z) <= cfg.stop_z:
                    cands.append((-abs(z), key, z))
            for _, key, z in sorted(cands):
                if len(self._open) >= cfg.max_pairs:
                    break
                d = -1 if z > 0 else 1
                self._open[key] = (self._params[key], d, self._n)
                self.events.append({"pair": key, "action": "open", "z": z, "direction": d})
        out = []
        for key in sorted(self._open):
            pp, d, opened = self._open[key]
            z = self._z(pp)
            out.append(PairSignal(pp.a, pp.b, d, pp.beta, pp.sigma_eps, z if z is not None else 0.0, pp.half_life, opened))
        self._n += 1
        return out

    def forecasts(self, ctx: Context) -> dict:  # pragma: no cover - B produces pair signals, not forecasts
        return {}

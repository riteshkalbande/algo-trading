"""Regime detection (blueprint §2.3), strictly causal: the state at session t uses only bars up to t.

Three detectors, combined into one label per session:
  (a) volatility percentile VP: 20-session realised vol of the benchmark's total-return index, ranked
      within the trailing `vp_lookback` sessions (expanding until then)
  (b) breadth: share of instruments whose total-return index is above its `breadth_ma`-session average
  (c) a 2-state Gaussian HMM on [benchmark daily return, log realised vol], fitted walk-forward on the
      trailing `hmm_window` sessions every `hmm_refit` sessions; only forward-filtered probabilities are
      used, and the confirmed state changes only after `hysteresis` sessions with p > `hmm_stress_p`
  plus the cross-sectional average pairwise correlation and its percentile (Strategy B's filter).

Labels: stress   (confirmed HMM turbulent state with VP ≥ vp_stress, or VP ≥ vp_extreme)
        elevated (confirmed HMM turbulent state, VP ≥ vp_elevated, or breadth < breadth_low while the
                  benchmark's 20-session return < 0)
        normal (VP ≥ 0.40) / calm otherwise

On equity-index data the 2-state HMM's high-variance state is "turbulent" (about 20 % annualised vol on SPY),
not a crisis by itself: it is ~40 % of sessions. So it confirms stress together with a high VP rather than
defining it alone (the blueprint lists HMM, VP and term structure together for the stress row). Thresholds were
set from label frequencies (stress ≈ 10-15 % of sessions), never from strategy results.
"""

from __future__ import annotations

import bisect
import datetime as dt
import math
from collections import deque
from dataclasses import dataclass, field

from ..core.detmath import log
from ..data.bars import Bar
from .hmm import HMMParams, filter_step, fit, forward_filter

LABELS = ("calm", "normal", "elevated", "stress")

DEFAULT_THROTTLE = {
    "calm": {"A_trend": 1.0, "B_statarb": 1.0, "C_vrp": 1.0, "E_carry": 1.0},
    "normal": {"A_trend": 1.0, "B_statarb": 1.0, "C_vrp": 1.0, "E_carry": 1.0},
    "elevated": {"A_trend": 1.0, "B_statarb": 0.5, "C_vrp": 0.5, "E_carry": 0.5},
    "stress": {"A_trend": 1.0, "B_statarb": 0.25, "C_vrp": 0.0, "E_carry": 0.25},
}


@dataclass(frozen=True)
class RegimeConfig:
    enabled: bool = False  # opt-in per config: [regime] enabled = true
    benchmark: str | None = None  # defaults to run.benchmark, else the first symbol
    vol_window: int = 20
    vp_lookback: int = 1260
    vp_min_obs: int = 252
    vp_elevated: float = 0.80
    vp_stress: float = 0.90  # with a confirmed turbulent HMM state
    vp_extreme: float = 0.95
    breadth_ma: int = 200
    breadth_low: float = 0.30
    corr_window: int = 60
    corr_lookback: int = 1260
    hmm: bool = True
    hmm_states: int = 2
    hmm_min_obs: int = 504
    hmm_window: int = 1008
    hmm_refit: int = 63
    hmm_iters: int = 50
    hmm_refit_iters: int = 10
    hmm_stress_p: float = 0.7
    hysteresis: int = 3
    throttle: dict = field(default_factory=lambda: {k: dict(v) for k, v in DEFAULT_THROTTLE.items()})

    @classmethod
    def from_dict(cls, d: dict) -> "RegimeConfig":
        d = dict(d)
        throttle = {k: dict(v) for k, v in DEFAULT_THROTTLE.items()}
        for label, row in d.pop("throttle", {}).items():
            if label not in throttle:
                raise ValueError(f"unknown regime label in regime.throttle: {label}")
            throttle[label].update({str(k): float(v) for k, v in row.items()})
        unknown = set(d) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"unknown regime config keys: {sorted(unknown)}")
        kw = {}
        for k, v in d.items():
            ftype = cls.__dataclass_fields__[k].type
            if ftype == "bool":
                kw[k] = bool(v)
            elif ftype == "int":
                kw[k] = int(v)
            elif ftype == "str | None":
                kw[k] = None if v in (None, "") else str(v)
            else:
                kw[k] = float(v)
        cfg = cls(throttle=throttle, **kw)
        if not 0.0 < cfg.vp_elevated <= cfg.vp_stress <= cfg.vp_extreme <= 1.0:
            raise ValueError("regime needs 0 < vp_elevated <= vp_stress <= vp_extreme <= 1")
        if cfg.hmm_states < 2 or cfg.hysteresis < 1 or cfg.hmm_window < cfg.hmm_min_obs:
            raise ValueError("regime needs hmm_states >= 2, hysteresis >= 1 and hmm_window >= hmm_min_obs")
        return cfg

    def to_dict(self) -> dict:
        out = {k: getattr(self, k) for k in self.__dataclass_fields__ if k != "throttle"}
        out["throttle"] = {k: dict(sorted(v.items())) for k, v in sorted(self.throttle.items())}
        return out

    def multiplier(self, label: str, sleeve: str) -> float:
        return self.throttle.get(label, {}).get(sleeve, 1.0)


@dataclass(frozen=True)
class RegimeState:
    session: dt.date
    label: str
    vol_pct: float | None
    realised_vol: float | None  # annualised
    breadth: float | None
    avg_corr: float | None
    corr_pct: float | None
    hmm_p_stress: float | None
    hmm_state: int | None  # confirmed (hysteresis) state; the last index is the stress state
    bench_ret_20: float | None
    stress_index: int = 1  # index of the HMM's high-variance state

    @property
    def hmm_stress(self) -> bool:
        return self.hmm_state is not None and self.hmm_state == self.stress_index

    def to_dict(self) -> dict:
        return {"label": self.label, "vol_pct": self.vol_pct, "realised_vol": self.realised_vol, "breadth": self.breadth,
                "avg_corr": self.avg_corr, "corr_pct": self.corr_pct, "hmm_p_stress": self.hmm_p_stress,
                "hmm_state": self.hmm_state}


class _RollingPercentile:
    """Percentile of the newest value among the trailing `lookback` values (including itself)."""

    def __init__(self, lookback: int) -> None:
        self.lookback = lookback
        self.window: deque[float] = deque()
        self.sorted: list[float] = []

    def push(self, x: float) -> float:
        self.window.append(x)
        bisect.insort(self.sorted, x)
        if len(self.window) > self.lookback:
            old = self.window.popleft()
            del self.sorted[bisect.bisect_left(self.sorted, old)]
        return bisect.bisect_right(self.sorted, x) / len(self.sorted)

    def __len__(self) -> int:
        return len(self.window)


class RegimeDetector:
    def __init__(self, cfg: RegimeConfig, benchmark: str, symbols: list[str], periods_per_year: int = 252) -> None:
        self.cfg = cfg
        self.benchmark = benchmark
        self.symbols = sorted(symbols)
        self.sqrt_ppy = math.sqrt(periods_per_year)
        self._last_tr: dict[str, float] = {}
        self._today: dict[str, float] = {}
        self._bench_rets: deque[float] = deque(maxlen=cfg.vol_window)
        self._bench_tr: deque[float] = deque(maxlen=cfg.vol_window + 1)
        self._vp = _RollingPercentile(cfg.vp_lookback)
        self._ma: dict[str, deque] = {s: deque(maxlen=cfg.breadth_ma) for s in self.symbols}
        self._ma_sum: dict[str, float] = {s: 0.0 for s in self.symbols}
        self._ret_rows: deque[dict[str, float]] = deque(maxlen=cfg.corr_window)
        self._corr_pct = _RollingPercentile(cfg.corr_lookback)
        # HMM
        self._features: deque[list[float]] = deque(maxlen=cfg.hmm_window)
        self._n_feat = 0
        self._params: HMMParams | None = None
        self._filt: list[float] | None = None
        self._since_fit = 0
        self._confirmed: int | None = None
        self._candidate: int | None = None
        self._candidate_days = 0

    def on_bar(self, bar: Bar) -> None:
        tr = float(bar.tr)
        prev = self._last_tr.get(bar.symbol)
        if prev is not None and prev > 0.0:
            self._today[bar.symbol] = tr / prev - 1.0
        self._last_tr[bar.symbol] = tr
        q = self._ma.get(bar.symbol)
        if q is not None:
            if len(q) == q.maxlen:
                self._ma_sum[bar.symbol] -= q[0]
            q.append(tr)
            self._ma_sum[bar.symbol] += tr
        if bar.symbol == self.benchmark:
            self._bench_tr.append(tr)

    def end_session(self, session: dt.date) -> RegimeState:
        cfg = self.cfg
        today, self._today = self._today, {}
        if today:
            self._ret_rows.append(today)

        vol_pct = rv_ann = ret20 = None
        r = today.get(self.benchmark)
        if r is not None:
            self._bench_rets.append(r)
            if len(self._bench_rets) == cfg.vol_window:
                ss = 0.0
                for x in self._bench_rets:
                    ss += x * x
                rv = math.sqrt(ss / cfg.vol_window)
                rv_ann = rv * self.sqrt_ppy
                pct = self._vp.push(rv)
                if len(self._vp) >= cfg.vp_min_obs:
                    vol_pct = pct
                self._hmm_update([r, log(max(rv, 1e-8))])
        if len(self._bench_tr) == self._bench_tr.maxlen:
            ret20 = self._bench_tr[-1] / self._bench_tr[0] - 1.0

        breadth = self._breadth()
        avg_corr, corr_pct = self._avg_corr()

        p_stress = None
        if self._filt is not None:
            p_stress = self._filt[-1]
        label = "calm"
        if vol_pct is not None and vol_pct >= 0.40:
            label = "normal"
        stress_idx = cfg.hmm_states - 1
        turbulent = self._confirmed == stress_idx
        high_vp = vol_pct is not None and vol_pct >= cfg.vp_elevated
        if turbulent or high_vp or (breadth is not None and breadth < cfg.breadth_low and ret20 is not None and ret20 < 0.0):
            label = "elevated"
        if vol_pct is not None and (vol_pct >= cfg.vp_extreme or (turbulent and vol_pct >= cfg.vp_stress)):
            label = "stress"
        return RegimeState(session, label, vol_pct, rv_ann, breadth, avg_corr, corr_pct, p_stress, self._confirmed, ret20,
                           stress_idx)

    # ------------------------------------------------------------------------------------------
    def _breadth(self) -> float | None:
        n = up = 0
        for s in self.symbols:
            q = self._ma[s]
            if len(q) == q.maxlen:
                n += 1
                if q[-1] > self._ma_sum[s] / len(q):
                    up += 1
        return up / n if n else None

    def _avg_corr(self) -> tuple[float | None, float | None]:
        """Average pairwise correlation from the variance of the sum of standardised returns:
        Var(Σ z) = N + N(N−1)·ρ̄  ⇒  ρ̄ = (Var(Σ z) − N) / (N(N−1))."""
        w = self.cfg.corr_window
        if len(self._ret_rows) < w:
            return None, None
        syms = [s for s in self.symbols if all(s in row for row in self._ret_rows)]
        n = len(syms)
        if n < 2:
            return None, None
        cols = []
        for s in syms:
            xs = [row[s] for row in self._ret_rows]
            m = 0.0
            for x in xs:
                m += x
            m /= w
            v = 0.0
            for x in xs:
                v += (x - m) * (x - m)
            if v <= 0.0:
                return None, None
            sd = math.sqrt(v / w)
            cols.append([(x - m) / sd for x in xs])
        sums = [0.0] * w
        for c in cols:
            for t in range(w):
                sums[t] += c[t]
        var = 0.0
        for x in sums:
            var += x * x
        var /= w
        rho = (var - n) / (n * (n - 1))
        pct = self._corr_pct.push(rho)
        return rho, (pct if len(self._corr_pct) >= self.cfg.vp_min_obs else None)

    def _hmm_update(self, y: list[float]) -> None:
        cfg = self.cfg
        if not cfg.hmm:
            return
        self._features.append(y)
        self._n_feat += 1
        need_fit = self._params is None and self._n_feat >= cfg.hmm_min_obs
        if self._params is not None:
            self._since_fit += 1
            if self._since_fit >= cfg.hmm_refit:
                need_fit = True
        if need_fit:
            obs = list(self._features)
            iters = cfg.hmm_iters if self._params is None else cfg.hmm_refit_iters
            self._params = fit(obs, cfg.hmm_states, iters, init=self._params)
            # filtered state at t under the new parameters, from the start of the fit window
            self._filt = forward_filter(obs, self._params)[-1]
            self._since_fit = 0
        elif self._params is not None:
            self._filt = filter_step(self._filt, y, self._params)
        if self._filt is not None:
            self._confirm(self._filt)

    def _confirm(self, filt: list[float]) -> int:
        """Hysteresis: switch the confirmed state only after `hysteresis` consecutive sessions in which another
        state is the most likely one with probability above hmm_stress_p."""
        cfg = self.cfg
        best = max(range(cfg.hmm_states), key=lambda j: (filt[j], -j))
        if self._confirmed is None:
            self._confirmed = best
            return best
        if best != self._confirmed and filt[best] > cfg.hmm_stress_p:
            if best == self._candidate:
                self._candidate_days += 1
            else:
                self._candidate, self._candidate_days = best, 1
            if self._candidate_days >= cfg.hysteresis:
                self._confirmed = best
                self._candidate, self._candidate_days = None, 0
        else:
            self._candidate, self._candidate_days = None, 0
        return self._confirmed


# In-process memo so a validation sweep fits the HMM once per data snapshot, not once per configuration.
_CACHE: dict[str, dict[dt.date, RegimeState]] = {}


def cache_get(key: str | None) -> dict[dt.date, RegimeState] | None:
    return None if key is None else _CACHE.get(key)


def cache_put(key: str | None, states: dict[dt.date, RegimeState]) -> None:
    if key is not None:
        _CACHE[key] = dict(states)

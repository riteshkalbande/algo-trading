"""Correlation estimation for portfolio risk (blueprint §2.1 layer 3). Standard library only.

* `ledoit_wolf_cc`: Ledoit & Wolf (2003) shrinkage toward the constant-correlation target, applied to
  standardised returns, so it shrinks the correlation matrix (volatilities come from the strategy's
  own EWMA estimates, which keeps portfolio risk consistent with sizing).
* `stressed_correlation`: correlations pushed toward whichever sign hurts the current book
  (sign(w_i·w_j)), so a hedge is assumed to work less and a concentration to bite more.
* `portfolio_vol`: σ_p = √(Σ_ij w_i σ_i w_j σ_j ρ_ij) with w as signed fractions of NAV.
* `CorrelationModel`: causal store of total-return-index returns, re-estimated on a cadence.

Float maths is limited to + - * / sqrt and sums run in a fixed (sorted-symbol) order.
"""

from __future__ import annotations

import datetime as dt
import math
from collections import deque
from dataclasses import dataclass

from ..data.bars import Bar


def diversification_multiplier(corr: list[list[float]], cap: float | None = None) -> float:
    """1/√(wᵀρw) with equal weights; negative correlations floored at 0 (they're rarely stable)."""
    n = len(corr)
    w = 1.0 / n
    total = 0.0
    for i in range(n):
        for j in range(n):
            total += w * w * max(corr[i][j], 0.0)
    dm = 1.0 / math.sqrt(total)
    return min(dm, cap) if cap is not None else dm


def standardise(rows: list[list[float]]) -> list[list[float]] | None:
    """Demean each column and scale it to unit (population) variance. None if a column is constant."""
    t = len(rows)
    n = len(rows[0])
    means = [0.0] * n
    for r in rows:
        for j in range(n):
            means[j] += r[j]
    means = [m / t for m in means]
    var = [0.0] * n
    for r in rows:
        for j in range(n):
            d = r[j] - means[j]
            var[j] += d * d
    sd = []
    for v in var:
        if v <= 0.0:
            return None
        sd.append(math.sqrt(v / t))
    return [[(r[j] - means[j]) / sd[j] for j in range(n)] for r in rows]


@dataclass(frozen=True)
class ShrunkCorrelation:
    matrix: list[list[float]]
    sample: list[list[float]]
    delta: float  # shrinkage intensity in [0, 1]
    rbar: float  # average sample correlation (the target's off-diagonal)
    n_obs: int


def ledoit_wolf_cc(rows: list[list[float]]) -> ShrunkCorrelation | None:
    """Constant-correlation Ledoit-Wolf shrinkage of the correlation of `rows` (T observations x N assets).

    On standardised data y (s_ii = 1), with s_ij the sample correlation and r̄ its off-diagonal mean:
      π̂ = Σ_ij [ (1/T)Σ_t (y_ti y_tj)² − s_ij² ]
      ρ̂ = Σ_i π̂_ii + Σ_{i≠j} (r̄/2) (ϑ_ii,ij + ϑ_jj,ij),   ϑ_ii,ij = (1/T)Σ_t y_ti³ y_tj − s_ij
      γ̂ = Σ_{i≠j} (r̄ − s_ij)²
      δ = clamp((π̂ − ρ̂) / γ̂ / T, 0, 1)
    """
    t = len(rows)
    if t < 3:
        return None
    n = len(rows[0])
    if n == 1:
        return ShrunkCorrelation([[1.0]], [[1.0]], 0.0, 0.0, t)
    y = standardise(rows)
    if y is None:
        return None
    s = [[0.0] * n for _ in range(n)]
    q = [[0.0] * n for _ in range(n)]  # Σ y_i² y_j²
    c = [[0.0] * n for _ in range(n)]  # Σ y_i³ y_j
    for r in y:
        sq = [v * v for v in r]
        for i in range(n):
            ri, si = r[i], sq[i]
            cube = si * ri
            for j in range(n):
                rj = r[j]
                s[i][j] += ri * rj
                q[i][j] += si * sq[j]
                c[i][j] += cube * rj
    for i in range(n):
        for j in range(n):
            s[i][j] /= t
    # numerical tidy-up: the diagonal is 1 by construction
    for i in range(n):
        s[i][i] = 1.0
    tot = 0.0
    for i in range(n):
        for j in range(i + 1, n):
            tot += s[i][j]
    rbar = tot / (n * (n - 1) / 2)

    pi_hat = 0.0
    for i in range(n):
        for j in range(n):
            pi_hat += q[i][j] / t - s[i][j] * s[i][j]
    rho_hat = 0.0
    for i in range(n):
        rho_hat += q[i][i] / t - 1.0
    for i in range(n):
        for j in range(n):
            if i != j:
                th_ii = c[i][j] / t - s[i][j]
                th_jj = c[j][i] / t - s[i][j]
                rho_hat += (rbar / 2.0) * (th_ii + th_jj)
    gamma_hat = 0.0
    for i in range(n):
        for j in range(n):
            if i != j:
                d = rbar - s[i][j]
                gamma_hat += d * d
    if gamma_hat <= 0.0:
        delta = 1.0  # sample already equals the target
    else:
        delta = max(0.0, min(1.0, (pi_hat - rho_hat) / gamma_hat / t))
    shrunk = [[1.0 if i == j else delta * rbar + (1.0 - delta) * s[i][j] for j in range(n)] for i in range(n)]
    return ShrunkCorrelation(shrunk, s, delta, rbar, t)


def stressed_correlation(corr: list[list[float]], weights: list[float], blend: float) -> list[list[float]]:
    """ρ_stress_ij = ρ_ij + blend · (sign(w_i w_j) − ρ_ij). Never lowers portfolio variance."""
    n = len(corr)
    out = [[1.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            p = weights[i] * weights[j]
            if p == 0.0:
                out[i][j] = corr[i][j]
                continue
            target = 1.0 if p > 0.0 else -1.0
            out[i][j] = corr[i][j] + blend * (target - corr[i][j])
    return out


def portfolio_vol(weights: list[float], sigmas: list[float], corr: list[list[float]]) -> float:
    n = len(weights)
    var = 0.0
    for i in range(n):
        a = weights[i] * sigmas[i]
        if a == 0.0:
            continue
        for j in range(n):
            var += a * weights[j] * sigmas[j] * corr[i][j]
    return math.sqrt(var) if var > 0.0 else 0.0


class CorrelationModel:
    """Causal correlation estimate for the active instruments.

    Bars arrive through `on_bar` (only once visible); `end_session` closes the day's return row.
    `estimate(symbols)` returns the Ledoit-Wolf-shrunk correlation over the last `window` sessions in
    which every requested symbol has a return, re-estimated every `refresh` sessions or whenever
    the requested set changes.
    """

    def __init__(self, window: int = 252, min_obs: int = 126, refresh: int = 21) -> None:
        self.window = window
        self.min_obs = min_obs
        self.refresh = refresh
        self._last_tr: dict[str, float] = {}
        self._today: dict[str, float] = {}
        self._rows: deque = deque(maxlen=window * 2)  # (session, {sym: ret})
        self._cache_syms: tuple[str, ...] | None = None
        self._cache: ShrunkCorrelation | None = None
        self._age = 0

    def on_bar(self, bar: Bar) -> None:
        tr = float(bar.tr)
        prev = self._last_tr.get(bar.symbol)
        if prev is not None and prev > 0.0:
            self._today[bar.symbol] = tr / prev - 1.0
        self._last_tr[bar.symbol] = tr

    def end_session(self, session: dt.date) -> None:
        if self._today:
            self._rows.append((session, self._today))
        self._today = {}
        self._age += 1

    def estimate(self, symbols: list[str]) -> ShrunkCorrelation | None:
        key = tuple(symbols)
        if key == self._cache_syms and self._age < self.refresh:
            return self._cache
        rows = []
        for _, r in reversed(self._rows):
            if all(s in r for s in key):
                rows.append([r[s] for s in key])
                if len(rows) == self.window:
                    break
        rows.reverse()
        self._cache_syms = key
        self._age = 0
        self._cache = ledoit_wolf_cc(rows) if len(rows) >= self.min_obs else None
        return self._cache

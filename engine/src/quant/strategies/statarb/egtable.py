"""Null distribution of the Engle-Granger cointegration statistic, by simulation.

Statistic (two series, constant in the cointegrating regression, no lags):
    y_t = α + β·x_t + e_t                  (OLS)
    Δe_t = γ·e_{t-1} + u_t                 (OLS, no constant: the residuals have mean zero)
    τ = γ̂ / se(γ̂)

Under the null x and y are independent random walks. The table stores quantiles of τ from
`N_SIMS` simulations at T = 252 observations; `p_value(τ)` interpolates it. It was generated once with
`python -m quant gen-eg-table` (seeded) and is committed as a fixture, so the engine reads fixed
numbers and stays deterministic. Sanity check (tests): the 1/5/10 % quantiles sit close to MacKinnon's
(2010) published critical values for this case (−3.90 / −3.34 / −3.04 asymptotically, slightly more
negative at T = 252).

Formation windows other than 252 use the same table: the finite-sample correction is O(1/T) and
moves the 5 % critical value by ~0.01 between T = 200 and T = 320.
"""

from __future__ import annotations

import bisect
import json
import math
import random
from functools import lru_cache
from pathlib import Path

TABLE_PATH = Path(__file__).resolve().parent / "eg_null_t252.json"
N_SIMS = 200000
T_OBS = 252
SEED = 20261213

# probabilities at which quantiles are stored: dense in the lower tail where FDR decisions are made
PROBS = ([round(0.0005 * k, 4) for k in range(1, 20)] + [round(0.01 + 0.0025 * k, 4) for k in range(0, 77)]
         + [round(0.2 + 0.01 * k, 2) for k in range(0, 81)])


def eg_statistic(y: list[float], x: list[float]) -> tuple[float, float, float, list[float]]:
    """(τ, α, β, residuals) for the regression of y on x."""
    n = len(y)
    mx = my = 0.0
    for a, b in zip(x, y):
        mx += a
        my += b
    mx /= n
    my /= n
    sxx = sxy = 0.0
    for a, b in zip(x, y):
        dx = a - mx
        sxx += dx * dx
        sxy += dx * (b - my)
    beta = sxy / sxx if sxx > 0 else 0.0
    alpha = my - beta * mx
    e = [b - alpha - beta * a for a, b in zip(x, y)]
    num = den = 0.0
    for t in range(1, n):
        num += e[t - 1] * (e[t] - e[t - 1])
        den += e[t - 1] * e[t - 1]
    if den <= 0:
        return 0.0, alpha, beta, e
    gamma = num / den
    ssr = 0.0
    for t in range(1, n):
        u = (e[t] - e[t - 1]) - gamma * e[t - 1]
        ssr += u * u
    s2 = ssr / (n - 2)
    se = math.sqrt(s2 / den)
    return (gamma / se if se > 0 else 0.0), alpha, beta, e


def generate(n_sims: int = N_SIMS, t_obs: int = T_OBS, seed: int = SEED) -> dict:
    rng = random.Random(seed)
    stats = []
    for _ in range(n_sims):
        x, y = [0.0], [0.0]
        for _ in range(t_obs - 1):
            x.append(x[-1] + rng.gauss(0.0, 1.0))
            y.append(y[-1] + rng.gauss(0.0, 1.0))
        stats.append(eg_statistic(y, x)[0])
    stats.sort()
    q = []
    for p in PROBS:
        pos = p * (len(stats) - 1)
        lo = int(pos)
        frac = pos - lo
        hi = min(lo + 1, len(stats) - 1)
        q.append(round(stats[lo] + frac * (stats[hi] - stats[lo]), 6))
    return {"statistic": "Engle-Granger tau, constant, no lags", "t_obs": t_obs, "n_sims": n_sims, "seed": seed,
            "min": round(stats[0], 6), "probs": PROBS, "quantiles": q}


def write_table(path: Path = TABLE_PATH) -> dict:
    table = generate()
    path.write_text(json.dumps(table, indent=1) + "\n", encoding="utf-8", newline="\n")
    return table


@lru_cache(maxsize=1)
def _table() -> tuple[tuple[float, ...], tuple[float, ...], float]:
    t = json.loads(TABLE_PATH.read_text(encoding="utf-8"))
    return tuple(t["quantiles"]), tuple(t["probs"]), float(t["min"])


def p_value(tau: float) -> float:
    """P(τ_null ≤ tau): small (very negative τ) means evidence of cointegration."""
    qs, ps, mn = _table()
    if tau <= mn:
        return 1.0 / N_SIMS
    if tau <= qs[0]:
        # linear between the sample minimum and the first stored quantile
        return (1.0 / N_SIMS) + (ps[0] - 1.0 / N_SIMS) * (tau - mn) / (qs[0] - mn)
    if tau >= qs[-1]:
        return 1.0
    i = bisect.bisect_right(qs, tau)
    q0, q1 = qs[i - 1], qs[i]
    p0, p1 = ps[i - 1], ps[i]
    return p0 + (p1 - p0) * ((tau - q0) / (q1 - q0) if q1 > q0 else 0.0)

"""Sharpe-ratio statistics for promotion: moments, PSR, deflated Sharpe (Bailey & López de Prado 2012, 2014).

All Sharpe ratios here are per period (daily) unless a name says `_ann`. Normal CDF / quantile come from
`quant.core.detmath`, so the numbers do not depend on the platform's libm.
"""

from __future__ import annotations

import math

from ..core.detmath import exp, norm_cdf, norm_ppf

EULER_GAMMA = 0.5772156649015329


def mean(xs: list[float]) -> float:
    t = 0.0
    for x in xs:
        t += x
    return t / len(xs)


def moments(xs: list[float]) -> tuple[float, float, float, float]:
    """(mean, sample std, skewness, kurtosis — not excess, normal = 3)."""
    n = len(xs)
    m = mean(xs)
    m2 = m3 = m4 = 0.0
    for x in xs:
        d = x - m
        d2 = d * d
        m2 += d2
        m3 += d2 * d
        m4 += d2 * d2
    m2 /= n
    m3 /= n
    m4 /= n
    sd = math.sqrt(m2 * n / (n - 1)) if n > 1 else 0.0
    if m2 <= 0:
        return m, sd, 0.0, 3.0
    return m, sd, m3 / (m2 * math.sqrt(m2)), m4 / (m2 * m2)


def sharpe(xs: list[float]) -> float | None:
    if len(xs) < 2:
        return None
    m, sd, _, _ = moments(xs)
    return None if sd == 0 else m / sd


def sharpe_from_sums(s1: float, s2: float, n: int) -> float | None:
    """Per-period Sharpe from Σx, Σx², n (sample std)."""
    if n < 2:
        return None
    var = (s2 - s1 * s1 / n) / (n - 1)
    return None if var <= 0 else (s1 / n) / math.sqrt(var)


def psr(sr: float, sr_star: float, n: int, skew: float, kurt: float) -> float:
    """Probabilistic Sharpe ratio: P(true SR > sr_star) given the estimate, its length and the return moments."""
    den = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if den <= 0 or n < 2:
        return 0.0
    return norm_cdf((sr - sr_star) * math.sqrt(n - 1) / math.sqrt(den))


def expected_max_sharpe(n_trials: int, var_sr: float) -> float:
    """E[max of n_trials Sharpe estimates] under the null of zero skill (False Strategy Theorem)."""
    if n_trials <= 1 or var_sr <= 0:
        return 0.0
    e = exp(1.0)
    return math.sqrt(var_sr) * ((1.0 - EULER_GAMMA) * norm_ppf(1.0 - 1.0 / n_trials)
                                + EULER_GAMMA * norm_ppf(1.0 - 1.0 / (n_trials * e)))


def deflated_sharpe(returns: list[float], n_trials: int, trial_srs: list[float]) -> dict:
    """DSR = PSR against the expected maximum Sharpe of n_trials unskilled trials.

    The variance of Sharpe across trials is taken from the trials we have returns for (`trial_srs`, per period),
    floored at 1/(T−1): the sampling variance of a Sharpe estimate under the null. With a parameter grid of close
    neighbours the cross-sectional variance is tiny, and using it alone would make the deflation almost free."""
    n = len(returns)
    m, sd, sk, ku = moments(returns)
    sr = m / sd if sd > 0 else 0.0
    if len(trial_srs) > 1:
        mu = mean(trial_srs)
        v = 0.0
        for x in trial_srs:
            v += (x - mu) * (x - mu)
        v /= len(trial_srs) - 1
    else:
        v = 0.0
    v_used = max(v, 1.0 / (n - 1))
    sr0 = expected_max_sharpe(n_trials, v_used)
    return {"sr": sr, "skew": sk, "kurtosis": ku, "n_obs": n, "n_trials": n_trials, "var_sr_trials": v,
            "var_sr_used": v_used, "sr_benchmark": sr0, "psr_zero": psr(sr, 0.0, n, sk, ku),
            "dsr": psr(sr, sr0, n, sk, ku)}


def t_stat(returns: list[float]) -> float | None:
    sr = sharpe(returns)
    return None if sr is None else sr * math.sqrt(len(returns))


def max_drawdown(returns: list[float]) -> float:
    level = peak = 1.0
    worst = 0.0
    for r in returns:
        level *= 1.0 + r
        peak = max(peak, level)
        worst = min(worst, level / peak - 1.0)
    return worst


def compound(returns: list[float]) -> float:
    level = 1.0
    for r in returns:
        level *= 1.0 + r
    return level - 1.0

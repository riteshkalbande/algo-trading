"""Deterministic exp, log and normal-distribution functions.

`math.exp`, `math.log` and `math.erf` come from the platform's C library, which is not required to be
correctly rounded, so their last bits can differ between machines. The results path must be
byte-identical everywhere, so these versions use only + - * / sqrt (correctly rounded under IEEE-754)
and the exact `math.frexp` / `math.ldexp`. Accuracy is a few ulp, checked against the stdlib in tests.
"""

from __future__ import annotations

import math

# Cody-Waite split of ln 2 (fdlibm): k·LN2_HI is exact for |k| < 2^11.
LN2_HI = 6.93147180369123816490e-01
LN2_LO = 1.90821492927058770002e-10
LN2 = 0.6931471805599453
INV_LN2 = 1.4426950408889634
SQRT2 = 1.4142135623730951
SQRT_PI = 1.7724538509055159
INV_SQRT_PI = 0.5641895835477563

_EXP_TERMS = 22  # |r| <= ln2/2 => r^22/22! < 1e-32


def exp(x: float) -> float:
    if x != x:
        return x
    if x > 709.78:
        raise OverflowError("exp overflow")
    if x < -745.0:
        return 0.0
    k = int(x * INV_LN2 + (0.5 if x >= 0 else -0.5))
    r = (x - k * LN2_HI) - k * LN2_LO
    p = 1.0
    for n in range(_EXP_TERMS, 0, -1):  # Horner on Σ r^n/n!
        p = 1.0 + p * r / n
    return math.ldexp(p, k)


def log(x: float) -> float:
    if not x > 0.0:
        raise ValueError("log of a non-positive number")
    if x == math.inf:
        return x
    m, e = math.frexp(x)  # x = m·2^e, m in [0.5, 1)
    if m < 0.7071067811865476:
        m *= 2.0
        e -= 1
    s = (m - 1.0) / (m + 1.0)  # |s| <= 0.1716
    s2 = s * s
    acc = 0.0
    for n in range(41, 0, -2):  # Σ s^(n)/n over odd n, Horner in s²
        acc = 1.0 / n + s2 * acc
    log_m = 2.0 * s * acc
    return e * LN2_HI + (log_m + e * LN2_LO)


def erfc(z: float) -> float:
    if z < 0.0:
        return 2.0 - erfc(-z)
    if z < 2.5:
        # erf(z) = 2/√π Σ (−1)^n z^(2n+1) / (n! (2n+1))
        z2 = z * z
        term = z
        total = z
        n = 0
        while True:
            n += 1
            term = -term * z2 / n
            add = term / (2 * n + 1)
            total += add
            if abs(add) < 1e-17 * abs(total) or n > 200:
                break
        return 1.0 - 2.0 * INV_SQRT_PI * total
    # continued fraction, evaluated backward: erfc(z) = e^(−z²)/√π · 1/(z + (1/2)/(z + 1/(z + (3/2)/(z + ...))))
    f = z
    for k in range(80, 0, -1):
        f = z + (k / 2.0) / f
    return exp(-z * z) * INV_SQRT_PI / f


def norm_cdf(x: float) -> float:
    return 0.5 * erfc(-x / SQRT2)


_A = (-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02, 1.383577518672690e+02,
      -3.066479806614716e+01, 2.506628277459239e+00)
_B = (-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02, 6.680131188771972e+01,
      -1.328068155288572e+01)
_C = (-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00, -2.549732539343734e+00,
      4.374664141464968e+00, 2.938163982698783e+00)
_D = (7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00, 3.754408661907416e+00)


def norm_ppf(p: float) -> float:
    """Inverse standard normal CDF: Acklam's rational approximation plus two Halley refinements."""
    if not 0.0 < p < 1.0:
        raise ValueError("norm_ppf needs 0 < p < 1")
    lo = 0.02425
    if p < lo:
        q = math.sqrt(-2.0 * log(p))
        x = ((((((_C[0] * q + _C[1]) * q + _C[2]) * q + _C[3]) * q + _C[4]) * q + _C[5])
             / ((((_D[0] * q + _D[1]) * q + _D[2]) * q + _D[3]) * q + 1.0))
    elif p <= 1.0 - lo:
        q = p - 0.5
        r = q * q
        x = ((((((_A[0] * r + _A[1]) * r + _A[2]) * r + _A[3]) * r + _A[4]) * r + _A[5]) * q
             / (((((_B[0] * r + _B[1]) * r + _B[2]) * r + _B[3]) * r + _B[4]) * r + 1.0))
    else:
        q = math.sqrt(-2.0 * log(1.0 - p))
        x = -((((((_C[0] * q + _C[1]) * q + _C[2]) * q + _C[3]) * q + _C[4]) * q + _C[5])
              / ((((_D[0] * q + _D[1]) * q + _D[2]) * q + _D[3]) * q + 1.0))
    for _ in range(2):
        e = norm_cdf(x) - p
        u = e * SQRT2 * SQRT_PI * exp(x * x / 2.0)
        x = x - u / (1.0 + x * u / 2.0)
    return x


def norm_logpdf_diag(x: list[float], mean: list[float], var: list[float]) -> float:
    """log N(x | mean, diag(var)), used by the HMM."""
    t = 0.0
    for xi, mi, vi in zip(x, mean, var):
        d = xi - mi
        t += d * d / vi + log(vi)
    return -0.5 * (t + len(x) * 1.8378770664093453)  # ln(2π)

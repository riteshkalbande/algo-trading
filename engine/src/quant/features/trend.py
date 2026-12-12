"""Trend features: EMA, EWMAC crossover and 12-month time-series momentum. Incremental and causal."""

from __future__ import annotations

from collections import deque


class EMA:
    """EMA_t = α·x_t + (1-α)·EMA_{t-1}, α = 2/(span+1), EMA_0 = x_0."""

    def __init__(self, span: int) -> None:
        self.alpha = 2.0 / (span + 1.0)
        self.value: float | None = None
        self.count = 0

    def update(self, x: float) -> float:
        self.value = x if self.value is None else self.alpha * x + (1.0 - self.alpha) * self.value
        self.count += 1
        return self.value


def ewmac_raw(ema_fast: float, ema_slow: float, price: float, sigma_daily: float) -> float:
    """(EMA_f - EMA_s) / (P_t · σ_t): the crossover in units of daily price volatility."""
    return (ema_fast - ema_slow) / (price * sigma_daily)


def tsmom_raw(price_now: float, price_then: float, sigma_ann: float) -> float:
    """r_{t-L → t} / σ_ann: the trailing return in units of annual volatility."""
    return (price_now / price_then - 1.0) / sigma_ann


def scale_and_cap(raw: float, scalar: float, cap: float = 20.0) -> float:
    f = raw * scalar
    if f > cap:
        return cap
    if f < -cap:
        return -cap
    return f


def combine(forecasts: list[float], weights: list[float], fdm: float, cap: float = 20.0) -> float:
    """F = clip(FDM · Σ w_k F_k, −cap, +cap)."""
    total = 0.0
    for f, w in zip(forecasts, weights):
        total += w * f
    return scale_and_cap(total, fdm, cap)


class Lagged:
    """Keeps the last `lag`+1 values so value_lagged() returns x_{t-lag}."""

    def __init__(self, lag: int) -> None:
        self.lag = lag
        self._buf: deque[float] = deque(maxlen=lag + 1)

    def update(self, x: float) -> None:
        self._buf.append(x)

    @property
    def ready(self) -> bool:
        return len(self._buf) == self.lag + 1

    def value_lagged(self) -> float:
        return self._buf[0]

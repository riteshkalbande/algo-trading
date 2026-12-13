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


class Breakout:
    """Carver-style continuous breakout over `lookback` bars: (p − mid)/(high − low) ∈ [−0.5, 0.5], smoothed with an
    EMA of span lookback/4. Positive when the price sits in the upper half of its recent range."""

    def __init__(self, lookback: int) -> None:
        self.lookback = lookback
        self._buf: deque[float] = deque(maxlen=lookback)
        self._smooth = EMA(max(2, lookback // 4))

    def update(self, x: float) -> None:
        self._buf.append(x)
        if len(self._buf) == self.lookback:
            hi = max(self._buf)
            lo = min(self._buf)
            raw = 0.0 if hi <= lo else (x - 0.5 * (hi + lo)) / (hi - lo)
            self._smooth.update(raw)

    @property
    def ready(self) -> bool:
        return self._smooth.count >= self.lookback // 4

    @property
    def value(self) -> float:
        return self._smooth.value


def _median(xs: list[float]) -> float:
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


class VolumeThrust:
    """Volume-confirmed up-thrust out of a drawdown (research/hypotheses/A_trend_crypto_variants.md, rule R).

    Fires on bar t when, using only data up to t's close:
      the lowest close of the last 20 bars is <= (1 - dd) x the highest close of the 90 bars before t,
      r_t >= k * sigma_{t-1} (EWMA span-32 daily vol of returns before t),
      volume_t >= m x the median volume of the previous 30 bars,
      close_t >= 1.05 x the lowest close of the last 20 bars.
    `active` stays true for `hold` bars after the latest firing.
    """

    def __init__(self, k: float = 2.0, m: float = 1.2, hold: int = 20, dd: float = 0.20) -> None:
        self.k, self.m, self.hold, self.dd = k, m, hold, dd
        self._px: deque[float] = deque(maxlen=90)  # closes before t
        self._vol: deque[float] = deque(maxlen=30)
        self._var: float | None = None
        self._alpha = 2.0 / 33.0
        self.left = 0
        self.fired = False

    def update(self, price: float, ret: float | None, volume: float) -> None:
        self.fired = False
        if self.left > 0:
            self.left -= 1
        if ret is not None and self._var is not None and len(self._px) == 90 and len(self._vol) == 30:
            lo20 = min(min(list(self._px)[-19:]), price)
            base = _median(list(self._vol))
            if (lo20 <= (1.0 - self.dd) * max(self._px) and ret * ret >= self.k * self.k * self._var and ret > 0
                    and base > 0 and volume >= self.m * base and price >= 1.05 * lo20):
                self.fired = True
                self.left = self.hold
        self._px.append(price)
        if ret is not None:
            r2 = ret * ret
            self._var = r2 if self._var is None else self._alpha * r2 + (1.0 - self._alpha) * self._var
        self._vol.append(volume)

    @property
    def active(self) -> bool:
        return self.left > 0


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

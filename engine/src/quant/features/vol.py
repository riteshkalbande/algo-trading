"""Ex-ante volatility estimators. Incremental and causal: update(r_t) uses only returns up to t.

Only + - * / and sqrt (correctly rounded under IEEE-754) are used, so values are bit-identical
across machines.
"""

from __future__ import annotations

import math
from collections import deque

TRADING_DAYS = 252
SQRT_252 = math.sqrt(TRADING_DAYS)


def ewma_lambda(span: int) -> float:
    """λ for an EWMA with the given span: α = 2/(span+1), λ = 1 - α."""
    return 1.0 - 2.0 / (span + 1.0)


class EWMAVol:
    """σ²_t = λ·σ²_{t-1} + (1-λ)·r²_t, seeded with the mean of r² over the first `span` returns.

    `ready` once `span` returns have been seen. Optionally blends with a long-run average of σ_ann
    (0.7 short + 0.3 long-run) to damp vol-estimate whipsaw, as in the blueprint.
    """

    def __init__(self, span: int = 32, blend_long_run: bool = False, long_run_window: int | None = None,
                 short_weight: float = 0.7, periods_per_year: int = TRADING_DAYS) -> None:
        self.span = span
        self.sqrt_ppy = math.sqrt(periods_per_year)
        if long_run_window is None:
            long_run_window = 10 * periods_per_year
        self.lam = ewma_lambda(span)
        self.blend = blend_long_run
        self.short_weight = short_weight
        self.long_run_window = long_run_window
        self._seed: list[float] = []
        self._var: float | None = None
        self._hist: deque[float] = deque()
        self._hist_sum = 0.0

    @property
    def ready(self) -> bool:
        return self._var is not None

    def update(self, r: float) -> None:
        r2 = r * r
        if self._var is None:
            self._seed.append(r2)
            if len(self._seed) == self.span:
                total = 0.0
                for x in self._seed:
                    total += x
                self._var = total / self.span
                self._seed = []
        else:
            self._var = self.lam * self._var + (1.0 - self.lam) * r2
        if self._var is not None and self.blend:
            s = math.sqrt(self._var) * self.sqrt_ppy
            self._hist.append(s)
            self._hist_sum += s
            if len(self._hist) > self.long_run_window:
                self._hist_sum -= self._hist.popleft()

    @property
    def sigma_daily_raw(self) -> float:
        if self._var is None:
            raise RuntimeError("volatility not ready")
        return math.sqrt(self._var)

    @property
    def sigma_ann(self) -> float:
        short = self.sigma_daily_raw * self.sqrt_ppy
        if not self.blend or not self._hist:
            return short
        long_run = self._hist_sum / len(self._hist)
        return self.short_weight * short + (1.0 - self.short_weight) * long_run

    @property
    def sigma_daily(self) -> float:
        return self.sigma_ann / self.sqrt_ppy

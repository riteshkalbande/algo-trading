"""Volatility-targeted position sizing and the no-trade buffer.

    N*_t = (F_t / 10) · (τ · NAV · W_i · IDM) / (σ_ann · P · M)

The 'average position' is the same formula at F = 10. The buffer suppresses churn: trade only when
the held position leaves [round(N* − B), round(N* + B)], with B = buffer_frac · |average position|,
and then trade only to the nearest edge.

M1 has no portfolio risk engine yet (that is M2); a gross-leverage cap is applied here so that
ETF backtests never assume more leverage than a margin account allows.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SizingConfig:
    vol_target: float = 0.15  # τ, annualised
    idm: float = 1.5  # instrument diversification multiplier (calibrate; capped at idm_cap)
    idm_cap: float = 2.5
    buffer_frac: float = 0.10
    vol_floor_ann: float = 0.02  # σ floor so a quiet instrument cannot get a runaway position
    max_gross_leverage: float = 2.0
    allow_short: bool = True

    @classmethod
    def from_dict(cls, d: dict) -> "SizingConfig":
        unknown = set(d) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"unknown sizing config keys: {sorted(unknown)}")
        return cls(**d)

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


def average_position(nav: float, vol_target: float, weight: float, idm: float, sigma_ann: float, price: float,
                     multiplier: float = 1.0) -> float:
    return (vol_target * nav * weight * idm) / (sigma_ann * price * multiplier)


def ideal_position(forecast: float, nav: float, vol_target: float, weight: float, idm: float, sigma_ann: float,
                   price: float, multiplier: float = 1.0) -> float:
    return (forecast / 10.0) * average_position(nav, vol_target, weight, idm, sigma_ann, price, multiplier)


def buffer_bounds(ideal: float, avg_pos: float, buffer_frac: float) -> tuple[int, int]:
    width = buffer_frac * abs(avg_pos)
    return int(round(ideal - width)), int(round(ideal + width))


def buffered_target(held: int, ideal: float, avg_pos: float, buffer_frac: float) -> int:
    lo, hi = buffer_bounds(ideal, avg_pos, buffer_frac)
    if held < lo:
        return lo
    if held > hi:
        return hi
    return held


def gross_scale(ideal_notional_abs: list[float], nav: float, max_gross: float) -> float:
    """Factor ≤ 1 that brings Σ|notional| within max_gross · NAV."""
    total = 0.0
    for x in ideal_notional_abs:
        total += x
    cap = max_gross * nav
    if total <= cap or total == 0.0:
        return 1.0
    return cap / total

"""Fixed-fractional position sizing from a stop distance (pre-trade risk manager, used by the trendline strategy).

    quantity = floor( equity x risk_pct / (|entry - stop| x contract_multiplier) ), in whole lots

risk_pct must lie in [min_risk_pct, max_risk_pct] (default 1 %-2 %, 1.5 % in the trendline config). If that rounds to
zero lots, one lot is taken only when its risk stays within max_risk_pct; otherwise the trade is rejected. Notional is
capped at max_notional_frac x equity (1.0 = no leverage). Decimal arithmetic throughout, so the result is exact.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal

MIN_RISK_PCT = 0.01
MAX_RISK_PCT = 0.02


@dataclass(frozen=True)
class StopSize:
    qty: Decimal  # units (lots x lot_size); 0 when rejected
    risk_amount: Decimal  # qty x |entry - stop| x multiplier
    risk_pct: Decimal  # risk_amount / equity
    reason: str | None = None  # why it was rejected or adjusted

    @property
    def accepted(self) -> bool:
        return self.qty > 0


def _d(v) -> Decimal:
    return v if isinstance(v, Decimal) else Decimal(str(v))


def size_by_stop(equity, entry, stop, risk_pct: float = 0.015, multiplier=1, lot_size=1,
                 max_risk_pct: float = MAX_RISK_PCT, min_risk_pct: float = MIN_RISK_PCT,
                 max_notional_frac: float | None = 1.0) -> StopSize:
    eq, e, s, m, lot = _d(equity), _d(entry), _d(stop), _d(multiplier), _d(lot_size)
    rp, cap = _d(risk_pct), _d(max_risk_pct)
    if not _d(min_risk_pct) <= rp <= cap:
        raise ValueError(f"risk_pct {risk_pct} must be between {min_risk_pct} and {max_risk_pct}")
    zero = Decimal(0)
    if eq <= 0 or e <= 0 or lot <= 0 or m <= 0:
        return StopSize(zero, zero, zero, "non-positive equity, price, lot size or multiplier")
    per_unit = abs(e - s) * m
    if per_unit == 0:
        return StopSize(zero, zero, zero, "entry equals stop")
    lots = (eq * rp / (per_unit * lot)).to_integral_value(rounding=ROUND_FLOOR)
    reason = None
    if max_notional_frac is not None:
        max_lots = (eq * _d(max_notional_frac) / (e * m * lot)).to_integral_value(rounding=ROUND_FLOOR)
        if lots > max_lots:
            lots, reason = max_lots, f"capped at {max_notional_frac:g} x equity notional"
    if lots == 0:
        one = per_unit * lot
        fits_notional = max_notional_frac is None or e * m * lot <= eq * _d(max_notional_frac)
        if one <= eq * cap and fits_notional:
            lots, reason = Decimal(1), f"rounded up to one lot (risk {one / eq:.4%} <= {cap:.0%})"
        else:
            why = (f"one lot risks {one / eq:.4%} > {cap:.0%}" if one > eq * cap
                   else "one lot exceeds the notional cap")
            return StopSize(zero, zero, zero, f"rejected: {why}")
    qty = lots * lot
    amount = qty * per_unit
    return StopSize(qty, amount, amount / eq, reason)

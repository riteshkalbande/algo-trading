"""Decimal helpers. Cash, prices, quantities and costs are Decimal everywhere in the ledger.

Floats are allowed only for signal maths (forecasts, volatilities), and every float that touches
money goes through `from_float`, which quantizes deterministically.
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext

ZERO = Decimal(0)
ONE = Decimal(1)
MONEY_EXP = Decimal("0.000001")  # 6 dp for cash and costs
PRICE_EXP = Decimal("0.000001")

# A fixed context so results never depend on a caller's decimal settings.
_CTX = Context(prec=34, rounding=ROUND_HALF_EVEN)


def D(value: str | int | Decimal) -> Decimal:
    """Parse a decimal from a string or int. Floats are refused: use from_float."""
    if isinstance(value, float):
        raise TypeError("use from_float() for floats, so rounding is explicit")
    return Decimal(value)


def q_money(value: Decimal) -> Decimal:
    with localcontext(_CTX):
        return value.quantize(MONEY_EXP, rounding=ROUND_HALF_EVEN)


def from_float(value: float, exp: Decimal = MONEY_EXP) -> Decimal:
    """Exact binary expansion of the float, then a half-even quantize: identical on every IEEE-754 machine."""
    with localcontext(_CTX):
        return Decimal(value).quantize(exp, rounding=ROUND_HALF_EVEN)


def dec_str(value: Decimal) -> str:
    """Canonical string: no exponent, no trailing zeros (so '1.50' and '1.5' hash the same)."""
    if value == 0:
        return "0"
    s = format(value.normalize(_CTX), "f")
    return s


def mul(a: Decimal, b: Decimal) -> Decimal:
    with localcontext(_CTX):
        return a * b


def add(a: Decimal, b: Decimal) -> Decimal:
    with localcontext(_CTX):
        return a + b

"""Cost model v1, with one fee schedule per market. All components are on by default.

Common to every schedule:
    spread  = half_spread_bps · notional
    impact  = Y · σ_daily · √(|q| / ADV) · notional                          (square-root law)
    holding = borrow fee on short notional, margin interest on negative cash, credit on positive cash

Fee schedules (`schedule = ...`):
  us_equity            commission = clamp(per_share · |q|, min, max_pct · notional); SEC fee on sells
  nse_equity_delivery  brokerage = min(rate · notional, cap per order) + DP charge on sells;
                       STT (buy/sell rates; per-instrument overrides: equity ETFs pay 0.001 % on sells only,
                       gold/debt/international ETFs none), exchange transaction charge, SEBI fee,
                       stamp duty on buys, GST on (brokerage + exchange + SEBI)
  crypto_spot          taker fee · notional, GST on the fee (Indian venues); TDS withheld on sells

TDS (Indian crypto, 1 % of sell value) is a tax prepayment, not a cost: by default it moves cash into a
receivable that is credited back after the financial year (`tds_treatment = "receivable"`). Set
`tds_treatment = "cost"` to treat it as lost. This backtest is pre-tax: income/capital-gains tax is not modelled.

`multiplier` scales every cost component, for the blueprint's "viable at 2× costs" stress test.
Rates are defaults to verify against your broker's contract notes, not authoritative tariffs.
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, fields
from decimal import Decimal
from typing import Mapping

from ..core.money import ZERO, from_float, q_money

VERSION = "costs-v1"
BPS = Decimal("0.0001")
SCHEDULES = ("us_equity", "nse_equity_delivery", "crypto_spot")

_COMMON = ("schedule", "default_half_spread_bps", "impact_coeff", "borrow_rate_annual", "margin_rate_annual",
           "cash_rate_annual", "multiplier")
_SCHEDULE_FIELDS = {
    "us_equity": ("commission_per_share", "commission_min", "commission_max_pct", "sec_fee_rate"),
    "nse_equity_delivery": ("brokerage_rate", "brokerage_max_per_order", "dp_charge_per_sell", "stt_buy_rate", "stt_sell_rate",
                            "exchange_txn_rate", "sebi_rate", "stamp_buy_rate", "gst_rate"),
    "crypto_spot": ("taker_fee_rate", "gst_rate", "tds_sell_rate", "tds_effective_from", "tds_treatment", "tds_refund_month"),
}
# Fields an instrument may override in its universe entry (`fees = { stt_sell_rate = "0.00001" }`).
OVERRIDABLE = {"stt_buy_rate", "stt_sell_rate", "stamp_buy_rate", "exchange_txn_rate", "taker_fee_rate"}
_NON_DECIMAL = {"schedule": str, "impact_coeff": float, "tds_treatment": str, "tds_refund_month": int,
                "tds_effective_from": lambda v: dt.date.fromisoformat(str(v))}


@dataclass(frozen=True)
class CostConfig:
    schedule: str = "us_equity"
    # common
    default_half_spread_bps: Decimal = Decimal("2")
    impact_coeff: float = 0.7  # Y
    borrow_rate_annual: Decimal = Decimal("0.0030")
    margin_rate_annual: Decimal = Decimal("0.0550")
    cash_rate_annual: Decimal = Decimal("0")
    multiplier: Decimal = Decimal("1")
    # us_equity (IBKR-fixed-style)
    commission_per_share: Decimal = Decimal("0.005")
    commission_min: Decimal = Decimal("1.00")
    commission_max_pct: Decimal = Decimal("0.01")
    sec_fee_rate: Decimal = Decimal("0.0000278")
    # nse_equity_delivery (discount-broker-style delivery; INR)
    brokerage_rate: Decimal = Decimal("0")
    brokerage_max_per_order: Decimal = Decimal("20")
    dp_charge_per_sell: Decimal = Decimal("15.93")  # ₹13.50 + 18 % GST, per scrip per sell day
    stt_buy_rate: Decimal = Decimal("0.001")
    stt_sell_rate: Decimal = Decimal("0.001")
    exchange_txn_rate: Decimal = Decimal("0.0000297")
    sebi_rate: Decimal = Decimal("0.000001")  # ₹10 per crore
    stamp_buy_rate: Decimal = Decimal("0.00015")
    gst_rate: Decimal = Decimal("0.18")
    # crypto_spot (Indian-venue defaults)
    taker_fee_rate: Decimal = Decimal("0.002")
    tds_sell_rate: Decimal = Decimal("0.01")
    tds_effective_from: dt.date = dt.date(2022, 7, 1)  # Section 194S, Income-tax Act
    tds_treatment: str = "receivable"  # receivable | cost
    tds_refund_month: int = 10  # credited on the 1st of this month after the Apr–Mar financial year ends

    def __post_init__(self) -> None:
        if self.schedule not in SCHEDULES:
            raise ValueError(f"costs.schedule must be one of {SCHEDULES}")
        if self.tds_treatment not in ("receivable", "cost"):
            raise ValueError("costs.tds_treatment must be 'receivable' or 'cost'")

    @property
    def tds_active(self) -> bool:
        return self.schedule == "crypto_spot" and self.tds_sell_rate > 0

    def tds_applies(self, session: dt.date) -> bool:
        return self.tds_active and session >= self.tds_effective_from

    @classmethod
    def from_dict(cls, d: dict) -> "CostConfig":
        known = {f.name for f in fields(cls)}
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"unknown cost config keys: {sorted(unknown)}")
        schedule = d.get("schedule", "us_equity")
        allowed = set(_COMMON) | set(_SCHEDULE_FIELDS.get(schedule, ()))
        stray = set(d) - allowed
        if stray:
            raise ValueError(f"cost keys {sorted(stray)} do not apply to schedule {schedule!r}")
        kw = {}
        for k, v in d.items():
            kw[k] = _NON_DECIMAL[k](v) if k in _NON_DECIMAL else Decimal(str(v))
        return cls(**kw)

    def to_dict(self) -> dict:
        keys = _COMMON + _SCHEDULE_FIELDS[self.schedule]
        return {k: getattr(self, k) for k in keys} | {"version": VERSION}


@dataclass(frozen=True)
class TradeCost:
    commission: Decimal  # broker charges (commission, brokerage, DP, exchange fee)
    spread: Decimal
    impact: Decimal
    reg_fee: Decimal  # regulatory fees and transaction taxes (SEC fee, STT, stamp, GST, ...)

    @property
    def total(self) -> Decimal:
        return self.commission + self.spread + self.impact + self.reg_fee


def _rate(cfg: CostConfig, overrides: Mapping[str, Decimal] | None, name: str) -> Decimal:
    if overrides and name in overrides:
        return overrides[name]
    return getattr(cfg, name)


def trade_cost(cfg: CostConfig, qty: Decimal, px: Decimal, is_sell: bool, half_spread_bps: Decimal | None,
               sigma_daily: float, adv: float, overrides: Mapping[str, Decimal] | None = None,
               tds_applies: bool = False) -> TradeCost:
    q = abs(qty)
    if q == 0:
        return TradeCost(ZERO, ZERO, ZERO, ZERO)
    if overrides:
        bad = set(overrides) - OVERRIDABLE
        if bad:
            raise ValueError(f"fee overrides not allowed: {sorted(bad)}")
    notional = q * px
    m = cfg.multiplier

    hs = cfg.default_half_spread_bps if half_spread_bps is None else half_spread_bps
    spread = hs * BPS * notional
    participation = 1.0 if adv <= 0.0 else min(float(q) / adv, 1.0)
    impact = from_float(cfg.impact_coeff * sigma_daily * math.sqrt(participation) * float(notional))

    if cfg.schedule == "us_equity":
        commission = max(cfg.commission_per_share * q, cfg.commission_min)
        commission = min(commission, cfg.commission_max_pct * notional)
        reg_fee = cfg.sec_fee_rate * notional if is_sell else ZERO
    elif cfg.schedule == "nse_equity_delivery":
        brokerage = min(cfg.brokerage_rate * notional, cfg.brokerage_max_per_order)
        exchange = _rate(cfg, overrides, "exchange_txn_rate") * notional
        sebi = cfg.sebi_rate * notional
        stt = _rate(cfg, overrides, "stt_sell_rate" if is_sell else "stt_buy_rate") * notional
        stamp = ZERO if is_sell else _rate(cfg, overrides, "stamp_buy_rate") * notional
        gst = cfg.gst_rate * (brokerage + exchange + sebi)
        commission = brokerage + exchange + (cfg.dp_charge_per_sell if is_sell else ZERO)
        reg_fee = stt + sebi + stamp + gst
    else:  # crypto_spot
        fee = _rate(cfg, overrides, "taker_fee_rate") * notional
        commission = fee
        reg_fee = cfg.gst_rate * fee
        if is_sell and tds_applies and cfg.tds_treatment == "cost":
            reg_fee += cfg.tds_sell_rate * notional
    return TradeCost(q_money(commission * m), q_money(spread * m), q_money(impact * m), q_money(reg_fee * m))


def tds_withheld(cfg: CostConfig, notional: Decimal, is_sell: bool, applies: bool) -> Decimal:
    """TDS moved into the receivable (only when tds_treatment = receivable). Not scaled by `multiplier`: it is tax, not cost."""
    if not (is_sell and applies and cfg.tds_treatment == "receivable"):
        return ZERO
    return q_money(cfg.tds_sell_rate * notional)


def holding_cost(cfg: CostConfig, short_notional: Decimal, cash: Decimal, days: int) -> tuple[Decimal, Decimal]:
    """(borrow fee, net interest paid) for `days` calendar days, actual/365. Interest is negative when credited."""
    if days <= 0:
        return ZERO, ZERO
    frac = Decimal(days) / Decimal(365)
    borrow = q_money(abs(short_notional) * cfg.borrow_rate_annual * frac * cfg.multiplier)
    if cash < 0:
        interest = q_money(-cash * cfg.margin_rate_annual * frac * cfg.multiplier)
    else:
        interest = q_money(-cash * cfg.cash_rate_annual * frac)
    return borrow, interest

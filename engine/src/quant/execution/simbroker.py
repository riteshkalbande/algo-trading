"""SimBroker: the backtest's exchange. Fills orders at the next session's open (or close), applying the
cost model, and keeps the cash/position ledger in Decimal.

It reads market data directly (it *is* the market), but only fields that exist at fill time:
the open at the session open, the close at the session close. Strategies never see this object.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

from ..core.hashing import short_id
from ..core.money import ZERO, q_money
from ..data.bars import Bar
from .costs import CostConfig, TradeCost, holding_cost, tds_withheld, trade_cost


@dataclass(frozen=True)
class Order:
    client_order_id: str
    decision_id: str
    strategy_id: str
    symbol: str
    side: str  # BUY | SELL
    qty: Decimal  # > 0
    order_type: str  # MARKET_ON_OPEN | MARKET_ON_CLOSE
    sigma_daily: float  # known at decision time, for the impact model
    adv: float
    half_spread_bps: Decimal | None
    created_ts: dt.datetime
    fees: tuple[tuple[str, Decimal], ...] = ()  # instrument fee overrides for the cost model


@dataclass(frozen=True)
class Fill:
    exec_id: str
    client_order_id: str
    symbol: str
    side: str
    qty: Decimal
    px: Decimal
    cost: TradeCost
    ts: dt.datetime
    session: dt.date


class SimBroker:
    def __init__(self, cash: Decimal, costs: CostConfig) -> None:
        self.cash = cash
        self.positions: dict[str, Decimal] = {}
        self.costs = costs
        self.pending: list[Order] = []
        self.fills: list[Fill] = []
        self.expired: list[Order] = []
        # running totals for reporting
        self.totals = {k: ZERO for k in ("commission", "spread", "impact", "reg_fee", "borrow", "interest", "dividends")}
        # TDS withheld, keyed by the Indian financial year (Apr-Mar) it ends in; credited back after it.
        self.tds_receivable: dict[int, Decimal] = {}
        if costs.tds_active:
            self.totals["tds_withheld"] = ZERO
            self.totals["tds_refunded"] = ZERO

    # -- corporate actions -------------------------------------------------------------------
    def apply_split(self, symbol: str, ratio: Decimal) -> None:
        held = self.positions.get(symbol, ZERO)
        if held:
            self.positions[symbol] = held * ratio
        self.pending = [
            Order(o.client_order_id, o.decision_id, o.strategy_id, o.symbol, o.side,
                  (o.qty * ratio).to_integral_value(), o.order_type, o.sigma_daily, o.adv * float(ratio),
                  o.half_spread_bps, o.created_ts, o.fees) if o.symbol == symbol else o
            for o in self.pending
        ]
        self.pending = [o for o in self.pending if o.qty > 0]

    def apply_dividend(self, symbol: str, cash_per_share: Decimal) -> None:
        held = self.positions.get(symbol, ZERO)
        if held:
            amount = q_money(held * cash_per_share)  # shorts pay the dividend
            self.cash += amount
            self.totals["dividends"] += amount

    def begin_close(self, session: dt.date) -> None:
        """Called at the start of each session close. The backtest needs nothing here; the paper runtime's
        ReplayBroker loads the paper account's actual cash and positions (quant.runtime.paper)."""

    # -- orders ------------------------------------------------------------------------------
    def submit(self, order: Order) -> None:
        if order.qty <= 0:
            raise ValueError("order qty must be positive")
        if any(o.client_order_id == order.client_order_id for o in self.pending):
            return  # idempotent: same id is the same order
        self.pending.append(order)

    def fill_pending(self, order_type: str, session: dt.date, bars: dict[str, Bar], ts: dt.datetime) -> list[Fill]:
        """Fill every pending order of this type whose instrument trades this session; expire the rest (DAY)."""
        keep, filled = [], []
        for o in sorted(self.pending, key=lambda x: (x.symbol, x.client_order_id)):
            if o.order_type != order_type:
                keep.append(o)
                continue
            bar = bars.get(o.symbol)
            if bar is None or bar.volume == 0:  # no bar, or nothing traded that session: cannot fill
                self.expired.append(o)
                continue
            px = bar.open if order_type == "MARKET_ON_OPEN" else bar.close
            filled.append(self._fill(o, px, ts, session))
        self.pending = keep
        return filled

    def _fill(self, o: Order, px: Decimal, ts: dt.datetime, session: dt.date) -> Fill:
        is_sell = o.side == "SELL"
        tds_on = self.costs.tds_applies(session)
        cost = trade_cost(self.costs, o.qty, px, is_sell, o.half_spread_bps, o.sigma_daily, o.adv, dict(o.fees) or None, tds_on)
        notional = o.qty * px
        signed = -o.qty if is_sell else o.qty
        self.positions[o.symbol] = self.positions.get(o.symbol, ZERO) + signed
        if self.positions[o.symbol] == 0:
            del self.positions[o.symbol]
        self.cash += (notional if is_sell else -notional) - cost.total
        tds = tds_withheld(self.costs, notional, is_sell, tds_on)
        if tds:
            fy_end = session.year + 1 if session.month >= 4 else session.year
            self.tds_receivable[fy_end] = self.tds_receivable.get(fy_end, ZERO) + tds
            self.totals["tds_withheld"] += tds
            self.cash -= tds
        self.cash = q_money(self.cash)
        for k, v in (("commission", cost.commission), ("spread", cost.spread), ("impact", cost.impact), ("reg_fee", cost.reg_fee)):
            self.totals[k] += v
        fill = Fill(short_id(o.client_order_id, "fill", "1"), o.client_order_id, o.symbol, o.side, o.qty, px, cost, ts, session)
        self.fills.append(fill)
        return fill

    def refund_tds(self, session: dt.date) -> Decimal:
        """Credit back TDS for every financial year whose refund date has passed."""
        refunded = ZERO
        for fy_end in sorted(self.tds_receivable):
            if session >= dt.date(fy_end, self.costs.tds_refund_month, 1):
                refunded += self.tds_receivable.pop(fy_end)
        if refunded:
            self.cash += refunded
            self.totals["tds_refunded"] += refunded
        return refunded

    @property
    def receivable(self) -> Decimal:
        return sum(self.tds_receivable.values(), ZERO)

    # -- holding costs and valuation ---------------------------------------------------------
    def accrue(self, closes: dict[str, Decimal], days: int) -> tuple[Decimal, Decimal]:
        short_notional = ZERO
        for sym, q in self.positions.items():
            if q < 0:
                short_notional += -q * closes[sym]
        borrow, interest = holding_cost(self.costs, short_notional, self.cash, days)
        self.cash = q_money(self.cash - borrow - interest)
        self.totals["borrow"] += borrow
        self.totals["interest"] += interest
        return borrow, interest

    def nav(self, closes: dict[str, Decimal]) -> Decimal:
        """Investor equity: cash + positions + tax receivable (the receivable cannot be traded with)."""
        total = self.cash + self.receivable
        for sym, q in self.positions.items():
            total += q * closes[sym]
        return q_money(total)

    def gross_exposure(self, closes: dict[str, Decimal]) -> Decimal:
        return q_money(sum((abs(q) * closes[s] for s, q in self.positions.items()), ZERO))

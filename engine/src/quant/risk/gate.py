"""Pre-trade risk gate (blueprint §2.2): independent hard checks on every order before it reaches a broker.

The gate does not trust the risk engine that produced the orders. It re-checks each order against
the limits and returns a verdict; the caller (SimBroker wiring in backtests, the OMS from M3) sends
only ACCEPTed orders. Its rules are the ones the Node gateway will mirror.

Risk-reducing orders (the position moves toward zero without flipping) skip every limit except
the quantity sanity check, the duplicate-id check and the duplicate-order window, so a flatten or
kill sequence is never blocked by the limits it is trying to restore.

`check_batch` evaluates a basket atomically: per-order checks in order, then portfolio limits
(gross, net, sector) on the basket's end state. If the end state breaks a portfolio limit, every
risk-increasing order in the basket is rejected and the risk-reducing ones still go.

`AccountState.positions` must already include working orders (the OMS's projected positions);
the gate projects only the orders inside the batch it is checking.
"""

from __future__ import annotations

import datetime as dt
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Mapping, Sequence

from ..core.money import ZERO
from .breakers import ARMED
from .limits import RiskLimits, cluster_key

ACCEPT = "ACCEPT"
REJECT = "REJECT"
THROTTLE = "THROTTLE"  # not sent now; the OMS may resend after the rate window
DUPLICATE = "DUPLICATE"  # client_order_id already seen: the existing order stands (idempotent)

MINUTE = dt.timedelta(seconds=60)


@dataclass(frozen=True)
class OrderRequest:
    client_order_id: str
    strategy_id: str
    symbol: str
    side: str  # BUY | SELL
    qty: Decimal  # > 0, a multiple of the lot size
    ts: dt.datetime  # when the order reaches the gate


@dataclass(frozen=True)
class MarketSnapshot:
    as_of: dt.datetime  # last trade/quote time (a bar's close in backtests)
    price: Decimal
    sigma_daily: float
    adv: float  # average daily volume in units traded
    avg_position: float  # |normal vol-targeted position| in units: the fat-finger reference
    spread_bps: float | None = None  # full bid-ask spread; None = unknown (not checked)


@dataclass(frozen=True)
class AccountState:
    nav: Decimal  # deployable NAV the limits are measured against
    positions: Mapping[str, Decimal]  # including working orders
    halt: str = ARMED  # breaker state (quant.risk.breakers)


@dataclass(frozen=True)
class Verdict:
    client_order_id: str
    action: str
    reasons: tuple[str, ...] = ()
    risk_reducing: bool = False

    @property
    def accepted(self) -> bool:
        return self.action == ACCEPT


@dataclass
class _Flow:
    accepted: deque = field(default_factory=deque)  # (ts, symbol, side, qty) of accepted orders
    attempts: deque = field(default_factory=deque)  # ts of every risk-increasing attempt


def is_risk_reducing(before: Decimal, after: Decimal) -> bool:
    if before == 0:
        return False
    if after != 0 and (after > 0) != (before > 0):
        return False  # a flip opens new risk on the other side
    return abs(after) < abs(before)


def order_breaches(qty: Decimal, price: float, avg_position: float, adv: float, nav: float, lim: RiskLimits) -> list[str]:
    """Order-size limits on a risk-increasing order. Shared with the risk engine so both use identical float maths."""
    q = float(qty)
    r = []
    if q > lim.fat_finger_mult * avg_position:
        r.append("FAT_FINGER_QTY")
    if q * price > lim.max_order_notional * nav:
        r.append("FAT_FINGER_NOTIONAL")
    if q > lim.max_adv_frac * adv:
        r.append("ADV_LIMIT")
    return r


def position_breaches(after: Decimal, price: float, sigma_daily: float, nav: float, lim: RiskLimits,
                      symbol: str | None = None) -> list[str]:
    """Per-symbol limits on the position after the order."""
    notional = abs(float(after)) * price
    r = []
    if notional > lim.symbol_cap(symbol) * nav:
        r.append("SYMBOL_LIMIT")
    if notional * sigma_daily * lim.stop_k > lim.max_position_risk * nav:
        r.append("POSITION_RISK")
    return r


def portfolio_breaches(exposures: list[tuple[str, float]], nav: float, lim: RiskLimits) -> list[str]:
    """Gross, net and sector limits on (cluster, signed notional) pairs, summed in the order given."""
    gross = net = 0.0
    sectors: dict[str, float] = {}
    for key, v in exposures:
        gross += abs(v)
        net += v
        sectors[key] = sectors.get(key, 0.0) + abs(v)
    out = []
    if gross > lim.max_gross * nav:
        out.append("GROSS_LIMIT")
    if abs(net) > lim.max_net * nav:
        out.append("NET_LIMIT")
    if any(v > lim.max_sector_gross * nav for v in sectors.values()):
        out.append("SECTOR_LIMIT")
    return out


class PreTradeGate:
    def __init__(self, limits: RiskLimits, whitelist: Sequence[str], sectors: Mapping[str, str],
                 lot_sizes: Mapping[str, Decimal]) -> None:
        self.limits = limits
        self.whitelist = frozenset(whitelist)
        self.sectors = dict(sectors)
        self.lot_sizes = dict(lot_sizes)
        self.verdicts: dict[str, Verdict] = {}
        self.halted_strategies: set[str] = set()
        self._flows: dict[str, _Flow] = {}
        self.counts: dict[str, int] = {}

    # ------------------------------------------------------------------------------------------
    def check(self, order: OrderRequest, account: AccountState, market: Mapping[str, MarketSnapshot]) -> Verdict:
        return self.check_batch([order], account, market)[0]

    def check_batch(self, orders: Sequence[OrderRequest], account: AccountState,
                    market: Mapping[str, MarketSnapshot]) -> list[Verdict]:
        nav = float(account.nav)
        projected = dict(account.positions)
        out: list[Verdict | None] = [None] * len(orders)
        pending: list[tuple[int, OrderRequest, bool]] = []  # accepted so far: (index, order, risk_reducing)
        batch_ids: set[str] = set()

        for i, o in enumerate(orders):
            if o.client_order_id in self.verdicts or o.client_order_id in batch_ids:
                out[i] = Verdict(o.client_order_id, DUPLICATE, ("DUPLICATE_ID",))
                continue
            batch_ids.add(o.client_order_id)
            lot = self.lot_sizes.get(o.symbol)
            if o.side not in ("BUY", "SELL") or o.qty <= 0 or (lot is not None and o.qty % lot != 0):
                out[i] = Verdict(o.client_order_id, REJECT, ("BAD_QTY",))
                continue
            before = projected.get(o.symbol, ZERO)
            after = before + (o.qty if o.side == "BUY" else -o.qty)
            reducing = is_risk_reducing(before, after)
            reasons: list[str] = []
            if self._duplicate_order(o, pending):
                reasons.append("DUPLICATE_ORDER")
            if not reducing:
                reasons.extend(self._increase_checks(o, after, account, market.get(o.symbol), nav))
            if reasons:
                out[i] = Verdict(o.client_order_id, REJECT, tuple(reasons), reducing)
                continue
            if not reducing:
                throttle = self._rate_check(o, pending)
                if throttle is not None:
                    out[i] = Verdict(o.client_order_id, THROTTLE if throttle == "RATE_LIMIT" else REJECT,
                                     (throttle,), reducing)
                    continue
            projected[o.symbol] = after
            pending.append((i, o, reducing))

        breaches = self._portfolio_breaches(projected, market, nav)
        if breaches:
            keep = []
            for i, o, reducing in pending:
                if reducing:
                    keep.append((i, o, reducing))
                else:
                    out[i] = Verdict(o.client_order_id, REJECT, tuple(breaches), False)
            pending = keep
        for i, o, reducing in pending:
            out[i] = Verdict(o.client_order_id, ACCEPT, (), reducing)
            self._flow(o.strategy_id).accepted.append((o.ts, o.symbol, o.side, o.qty))

        for v in out:
            self.verdicts.setdefault(v.client_order_id, v)
            self.counts[v.action] = self.counts.get(v.action, 0) + 1
            for r in v.reasons:
                self.counts[r] = self.counts.get(r, 0) + 1
        return out  # type: ignore[return-value]

    # ------------------------------------------------------------------------------------------
    def _increase_checks(self, o: OrderRequest, after: Decimal, account: AccountState, snap: MarketSnapshot | None,
                         nav: float) -> list[str]:
        lim = self.limits
        r: list[str] = []
        if account.halt != ARMED:
            r.append("HALTED")
        if o.strategy_id in self.halted_strategies:
            r.append("STRATEGY_HALTED")
        if o.symbol not in self.whitelist:
            r.append("NOT_WHITELISTED")
        if snap is None:
            r.append("NO_MARKET_DATA")
            return r
        if (o.ts - snap.as_of).total_seconds() > lim.max_data_age_s:
            r.append("STALE_DATA")
        if snap.spread_bps is not None and snap.spread_bps > lim.max_spread_bps:
            r.append("WIDE_SPREAD")
        px = float(snap.price)
        r.extend(order_breaches(o.qty, px, snap.avg_position, snap.adv, nav, lim))
        r.extend(position_breaches(after, px, snap.sigma_daily, nav, lim, o.symbol))
        return r

    def _duplicate_order(self, o: OrderRequest, pending: list) -> bool:
        window = self.limits.duplicate_window_s
        recent = list(self._flow(o.strategy_id).accepted) + [(p.ts, p.symbol, p.side, p.qty) for _, p, _ in pending
                                                              if p.strategy_id == o.strategy_id]
        for ts, sym, side, qty in recent:
            if sym == o.symbol and side == o.side and qty == o.qty and 0 <= (o.ts - ts).total_seconds() <= window:
                return True
        return False

    def _rate_check(self, o: OrderRequest, pending: list) -> str | None:
        lim = self.limits
        flow = self._flow(o.strategy_id)
        start = o.ts - MINUTE
        keep_from = o.ts - max(MINUTE, dt.timedelta(seconds=lim.duplicate_window_s))
        while flow.accepted and flow.accepted[0][0] < keep_from:
            flow.accepted.popleft()
        while flow.attempts and flow.attempts[0] <= start:
            flow.attempts.popleft()
        flow.attempts.append(o.ts)
        if len(flow.attempts) > lim.throttle_halt_mult * lim.max_orders_per_min:
            self.halted_strategies.add(o.strategy_id)
            return "STRATEGY_HALTED"
        in_window = sum(1 for a in flow.accepted if a[0] > start)
        in_window += sum(1 for _, p, red in pending if p.strategy_id == o.strategy_id and not red and p.ts > start)
        if in_window >= lim.max_orders_per_min:
            return "RATE_LIMIT"
        return None

    def _portfolio_breaches(self, projected: Mapping[str, Decimal], market: Mapping[str, MarketSnapshot],
                            nav: float) -> list[str]:
        exposures = []
        for sym in sorted(projected):
            q = projected[sym]
            snap = market.get(sym)
            if q == 0 or snap is None:
                continue  # an unpriced legacy position is the reconciler's problem, not new risk
            exposures.append((cluster_key(sym, self.sectors.get(sym)), float(q) * float(snap.price)))
        return portfolio_breaches(exposures, nav, self.limits)

    def _flow(self, strategy_id: str) -> _Flow:
        f = self._flows.get(strategy_id)
        if f is None:
            f = self._flows[strategy_id] = _Flow()
        return f

    def halt_strategy(self, strategy_id: str) -> None:
        self.halted_strategies.add(strategy_id)

    def rearm_strategy(self, strategy_id: str) -> None:
        self.halted_strategies.discard(strategy_id)

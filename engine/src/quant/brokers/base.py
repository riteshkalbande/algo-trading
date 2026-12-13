"""The broker adapter interface. The gateway is the only component that holds an adapter (and so broker
credentials); the engine never talks to a broker (blueprint §3.5).

Adapters translate a venue's API into a few plain events. They do not track order state: the OMS does,
and it alone decides what an event means (for example an unrequested cancel is an expiry).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Mapping, Protocol

ACK = "ack"
REJECT = "reject"
FILL = "fill"
CANCELED = "canceled"
CANCEL_REJECT = "cancel_reject"
REPLACED = "replaced"
REPLACE_REJECT = "replace_reject"
EXPIRED = "expired"
EVENT_KINDS = (ACK, REJECT, FILL, CANCELED, CANCEL_REJECT, REPLACED, REPLACE_REJECT, EXPIRED)


class BrokerError(RuntimeError):
    pass


class RateLimited(BrokerError):
    def __init__(self, retry_after: float, msg: str = "rate limited") -> None:
        super().__init__(msg)
        self.retry_after = retry_after


class Disconnected(BrokerError):
    pass


class NotPaperAccount(BrokerError):
    """Raised when an adapter finds itself connected to anything but a paper account. Never caught to continue."""


@dataclass(frozen=True)
class BrokerOrder:
    client_order_id: str
    symbol: str
    side: str  # BUY | SELL
    qty: Decimal
    order_type: str  # MARKET_ON_OPEN | MARKET_ON_CLOSE | LIMIT | MARKETABLE_LIMIT
    tif: str
    limit: Decimal | None = None
    session: str | None = None  # decision session (ISO date): MOO/MOC orders fill in the session after it
    broker_order_id: str | None = None  # set on a resend so the venue treats it as the same order
    sigma_daily: float = 0.0  # cost-model inputs for the simulated venue
    adv: float = 0.0


@dataclass(frozen=True)
class BrokerEvent:
    kind: str
    client_order_id: str
    broker_order_id: str | None = None
    exec_id: str | None = None
    qty: Decimal | None = None  # fill qty, or the new qty of a replace
    px: Decimal | None = None
    fee: Decimal = Decimal(0)
    limit: Decimal | None = None
    ts: dt.datetime | None = None
    reason: str | None = None
    session: str | None = None  # trading session of a fill (ISO date), when the venue knows it


@dataclass(frozen=True)
class OrderStatus:
    """What the venue says about one order, for reconciliation."""
    client_order_id: str
    broker_order_id: str | None
    status: str  # open | filled | canceled | rejected | expired
    qty: Decimal
    filled_qty: Decimal


@dataclass(frozen=True)
class Execution:
    exec_id: str
    client_order_id: str
    symbol: str
    side: str
    qty: Decimal
    px: Decimal
    fee: Decimal
    ts: dt.datetime
    session: str | None = None


@dataclass(frozen=True)
class Quote:
    symbol: str
    bid: Decimal | None
    ask: Decimal | None
    last: Decimal | None
    ts: dt.datetime

    @property
    def mid(self) -> Decimal | None:
        if self.bid is not None and self.ask is not None and self.bid > 0 and self.ask >= self.bid:
            return (self.bid + self.ask) / 2
        return self.last

    @property
    def spread_bps(self) -> float | None:
        m = self.mid
        if self.bid is None or self.ask is None or not m:
            return None
        return float((self.ask - self.bid) / m) * 10_000.0


@dataclass(frozen=True)
class Account:
    cash: Decimal
    positions: Mapping[str, Decimal] = field(default_factory=dict)
    currency: str = "USD"
    nav: Decimal | None = None  # the venue's own net liquidation value, when it reports one (IB does)


class BrokerAdapter(Protocol):
    name: str

    def connect(self) -> None: ...
    def is_connected(self) -> bool: ...
    def close(self) -> None: ...
    def place(self, order: BrokerOrder) -> str | None: ...
    def cancel(self, client_order_id: str) -> None: ...
    def replace(self, client_order_id: str, qty: Decimal, limit: Decimal | None) -> None: ...
    def poll(self) -> list[BrokerEvent]: ...
    def order_status(self, client_order_id: str) -> OrderStatus | None: ...
    def executions(self, since: dt.datetime | None) -> list[Execution]: ...
    def account(self) -> Account: ...
    def quote(self, symbol: str) -> Quote | None: ...

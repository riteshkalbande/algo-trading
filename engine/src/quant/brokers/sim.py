"""SimExchange: an in-process paper venue behind the BrokerAdapter interface.

Two uses:
  * conformance and chaos tests: scenarios drive it step by step (ack, fill, expire) and inject faults:
    rate limits (429), lost acks, orders lost in transit, delayed acks, dropped connections that lose
    pushed events, duplicated events;
  * `broker = "sim"` paper trading where no real paper account fits (e.g. the INR crypto venue the
    crypto configs model): market-on-open / market-on-close orders settle against the next session's bar
    with the backtest's own cost model, so paper fills cost exactly what the backtest charges.

It dedupes by client_order_id like venues that accept a client order id, so a resend is never a second
order. With `state_path` set, its whole state survives restarts (atomic JSON rewrite after each change).
"""

from __future__ import annotations

import datetime as dt
import json
import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Callable

from ..core.hashing import short_id
from ..core.money import ZERO, dec_str, q_money
from .base import (ACK, CANCEL_REJECT, CANCELED, EXPIRED, FILL, REJECT, REPLACED, Account, BrokerEvent, BrokerOrder,
                   Disconnected, Execution, OrderStatus, Quote, RateLimited)

UTC = dt.timezone.utc

# (symbol, decision session) -> (fill session, open, close, volume) of the next bar, or None if not available yet
NextBar = Callable[[str, dt.date], "tuple[dt.date, Decimal, Decimal, Decimal] | None"]
# (symbol, qty, px, is_sell, sigma_daily, adv, session) -> fee charged on the fill
FeeModel = Callable[[str, Decimal, Decimal, bool, float, float, dt.date], Decimal]


@dataclass
class Faults:
    rate_limit_calls: int = 0  # the next N place/cancel/replace calls raise RateLimited
    retry_after: float = 1.0
    lose_orders: int = 0  # the next N orders vanish in transit: no exception, never at the venue
    drop_acks: int = 0  # the next N acks are lost (the order is live at the venue)
    ack_delay_polls: int = 0  # acks are held back for this many polls
    duplicate_events: bool = False  # every pushed event is delivered twice
    refuse_connect: int = 0  # the next N connect() calls fail


@dataclass
class _VOrder:
    order: BrokerOrder
    broker_order_id: str
    status: str = "open"  # open | filled | canceled | rejected | expired
    filled: Decimal = ZERO
    qty: Decimal = ZERO
    limit: Decimal | None = None


@dataclass
class SimExchange:
    cash: Decimal = Decimal("100000")
    currency: str = "USD"
    fee_model: FeeModel | None = None
    state_path: Path | None = None
    clock: Callable[[], dt.datetime] = field(default=lambda: dt.datetime.now(UTC))
    faults: Faults = field(default_factory=Faults)
    name: str = "sim"

    def __post_init__(self) -> None:
        self.positions: dict[str, Decimal] = {}
        self.orders: dict[str, _VOrder] = {}
        self.execs: list[Execution] = []
        self.quotes: dict[str, Quote] = {}
        self._outbox: list[tuple[int, BrokerEvent]] = []  # (polls to wait, event)
        self._connected = False
        self._seq = 0
        self.calls = {"place": 0, "cancel": 0, "replace": 0}
        if self.state_path is not None and Path(self.state_path).exists():
            self._load()

    # -- connection ----------------------------------------------------------------------------
    def connect(self) -> None:
        if self.faults.refuse_connect > 0:
            self.faults.refuse_connect -= 1
            raise Disconnected("connect refused")
        self._connected = True

    def is_connected(self) -> bool:
        return self._connected

    def close(self) -> None:
        self._connected = False

    def drop_connection(self) -> None:
        """The socket dies: pushed events in flight are lost; the venue keeps working."""
        self._connected = False
        self._outbox.clear()

    def _require(self) -> None:
        if not self._connected:
            raise Disconnected("not connected")

    def _rate(self) -> None:
        if self.faults.rate_limit_calls > 0:
            self.faults.rate_limit_calls -= 1
            raise RateLimited(self.faults.retry_after)

    # -- orders ---------------------------------------------------------------------------------
    def place(self, order: BrokerOrder) -> str | None:
        self._require()
        self._rate()
        self.calls["place"] += 1
        if order.client_order_id in self.orders:  # idempotent: same id, same order
            return self.orders[order.client_order_id].broker_order_id
        if self.faults.lose_orders > 0:
            self.faults.lose_orders -= 1
            return None
        self._seq += 1
        boid = f"SIM-{self._seq}"
        self.orders[order.client_order_id] = _VOrder(order, boid, qty=order.qty, limit=order.limit)
        if self.faults.drop_acks > 0:
            self.faults.drop_acks -= 1
        else:
            self._push(BrokerEvent(ACK, order.client_order_id, boid, ts=self.clock()), self.faults.ack_delay_polls)
        self._save()
        return boid

    def cancel(self, client_order_id: str) -> None:
        self._require()
        self._rate()
        self.calls["cancel"] += 1
        vo = self.orders.get(client_order_id)
        if vo is None or vo.status != "open":
            self._push(BrokerEvent(CANCEL_REJECT, client_order_id, vo.broker_order_id if vo else None, ts=self.clock(),
                                   reason="not open"))
            return
        vo.status = "canceled"
        self._push(BrokerEvent(CANCELED, client_order_id, vo.broker_order_id, ts=self.clock()))
        self._save()

    def replace(self, client_order_id: str, qty: Decimal, limit: Decimal | None) -> None:
        self._require()
        self._rate()
        self.calls["replace"] += 1
        vo = self.orders.get(client_order_id)
        if vo is None or vo.status != "open" or qty < vo.filled:
            self._push(BrokerEvent("replace_reject", client_order_id, vo.broker_order_id if vo else None,
                                   ts=self.clock(), reason="cannot replace"))
            return
        vo.qty, vo.limit = qty, limit
        self._push(BrokerEvent(REPLACED, client_order_id, vo.broker_order_id, qty=qty, limit=limit, ts=self.clock()))
        if vo.filled == qty:
            vo.status = "filled"
        self._save()

    # -- venue-side actions (scenarios and settlement) ------------------------------------------
    def ack(self, client_order_id: str) -> None:
        vo = self.orders[client_order_id]
        self._push(BrokerEvent(ACK, client_order_id, vo.broker_order_id, ts=self.clock()))

    def reject(self, client_order_id: str, reason: str = "venue reject") -> None:
        vo = self.orders[client_order_id]
        vo.status = "rejected"
        self._push(BrokerEvent(REJECT, client_order_id, vo.broker_order_id, ts=self.clock(), reason=reason))
        self._save()

    def fill(self, client_order_id: str, qty: Decimal, px: Decimal, session: dt.date | None = None) -> Execution:
        vo = self.orders[client_order_id]
        if vo.status != "open":
            raise ValueError(f"cannot fill a {vo.status} order")
        qty = min(qty, vo.qty - vo.filled)
        o = vo.order
        fee = ZERO
        if self.fee_model is not None:
            fee = self.fee_model(o.symbol, qty, px, o.side == "SELL", o.sigma_daily, o.adv,
                                 session or self.clock().date())
        n = sum(1 for e in self.execs if e.client_order_id == client_order_id) + 1
        ex = Execution(short_id(client_order_id, "exec", str(n)), client_order_id, o.symbol, o.side, qty, px, fee,
                       self.clock(), session.isoformat() if session is not None else None)
        self.execs.append(ex)
        vo.filled += qty
        if vo.filled == vo.qty:
            vo.status = "filled"
        signed = qty if o.side == "BUY" else -qty
        self.positions[o.symbol] = self.positions.get(o.symbol, ZERO) + signed
        if self.positions[o.symbol] == 0:
            del self.positions[o.symbol]
        self.cash = q_money(self.cash - signed * px - fee)
        self._push(BrokerEvent(FILL, client_order_id, vo.broker_order_id, exec_id=ex.exec_id, qty=qty, px=px, fee=fee,
                               ts=ex.ts, session=ex.session))
        self._save()
        return ex

    def expire(self, client_order_id: str, reason: str = "time in force") -> None:
        vo = self.orders[client_order_id]
        if vo.status != "open":
            return
        vo.status = "expired"
        self._push(BrokerEvent(CANCELED, client_order_id, vo.broker_order_id, ts=self.clock(), reason=reason))
        self._save()

    def settle(self, next_bar: NextBar) -> int:
        """Fill or expire market-on-open / market-on-close orders whose next session's bar is now available.
        Zero-volume sessions expire the order, like the backtest. Returns how many orders settled."""
        n = 0
        for coid in sorted(self.orders):
            vo = self.orders[coid]
            o = vo.order
            if vo.status != "open" or o.order_type not in ("MARKET_ON_OPEN", "MARKET_ON_CLOSE") or o.session is None:
                continue
            nb = next_bar(o.symbol, dt.date.fromisoformat(o.session))
            if nb is None:
                continue
            session, opx, cpx, vol = nb
            if vol == 0:
                self.expire(coid, "no volume")
            else:
                self.fill(coid, vo.qty - vo.filled, opx if o.order_type == "MARKET_ON_OPEN" else cpx, session)
            n += 1
        return n

    def set_quote(self, symbol: str, bid: Decimal | None, ask: Decimal | None, last: Decimal | None = None,
                  ts: dt.datetime | None = None) -> None:
        self.quotes[symbol] = Quote(symbol, bid, ask, last, ts or self.clock())

    # -- events and queries ---------------------------------------------------------------------
    def _push(self, ev: BrokerEvent, delay: int = 0) -> None:
        if not self._connected:
            return  # pushed while the socket is down: lost (reconciliation recovers it)
        self._outbox.append((delay, ev))
        if self.faults.duplicate_events:
            self._outbox.append((delay, ev))

    def poll(self) -> list[BrokerEvent]:
        if not self._connected:
            raise Disconnected("not connected")
        out, keep = [], []
        for delay, ev in self._outbox:
            if delay <= 0:
                out.append(ev)
            else:
                keep.append((delay - 1, ev))
        self._outbox = keep
        return out

    def order_status(self, client_order_id: str) -> OrderStatus | None:
        self._require()
        vo = self.orders.get(client_order_id)
        if vo is None:
            return None
        return OrderStatus(client_order_id, vo.broker_order_id, vo.status, vo.qty, vo.filled)

    def open_orders(self) -> list[OrderStatus]:
        self._require()
        return [OrderStatus(c, v.broker_order_id, v.status, v.qty, v.filled)
                for c, v in sorted(self.orders.items()) if v.status == "open"]

    def executions(self, since: dt.datetime | None) -> list[Execution]:
        self._require()
        return [e for e in self.execs if since is None or e.ts >= since]

    def account(self) -> Account:
        self._require()
        return Account(self.cash, dict(sorted(self.positions.items())), self.currency)

    def quote(self, symbol: str) -> Quote | None:
        return self.quotes.get(symbol)

    # -- persistence ----------------------------------------------------------------------------
    def _save(self) -> None:
        if self.state_path is None:
            return
        d = {
            "cash": dec_str(self.cash), "currency": self.currency, "seq": self._seq,
            "positions": {k: dec_str(v) for k, v in sorted(self.positions.items())},
            "orders": {c: {"order": _order_dict(v.order), "broker_order_id": v.broker_order_id, "status": v.status,
                           "filled": dec_str(v.filled), "qty": dec_str(v.qty),
                           "limit": dec_str(v.limit) if v.limit is not None else None}
                       for c, v in sorted(self.orders.items())},
            "execs": [{"exec_id": e.exec_id, "client_order_id": e.client_order_id, "symbol": e.symbol, "side": e.side,
                       "qty": dec_str(e.qty), "px": dec_str(e.px), "fee": dec_str(e.fee), "ts": e.ts.isoformat(), "session": e.session}
                      for e in self.execs],
        }
        p = Path(self.state_path)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1, sort_keys=True), encoding="utf-8", newline="\n")
        os.replace(tmp, p)

    def _load(self) -> None:
        d = json.loads(Path(self.state_path).read_text(encoding="utf-8"))
        self.cash = Decimal(d["cash"])
        self.currency = d["currency"]
        self._seq = d["seq"]
        self.positions = {k: Decimal(v) for k, v in d["positions"].items()}
        for c, v in d["orders"].items():
            o = v["order"]
            bo = BrokerOrder(o["client_order_id"], o["symbol"], o["side"], Decimal(o["qty"]), o["order_type"], o["tif"],
                             Decimal(o["limit"]) if o["limit"] is not None else None, o["session"], None,
                             o["sigma_daily"], o["adv"])
            self.orders[c] = _VOrder(bo, v["broker_order_id"], v["status"], Decimal(v["filled"]), Decimal(v["qty"]),
                                     Decimal(v["limit"]) if v["limit"] is not None else None)
        self.execs = [Execution(e["exec_id"], e["client_order_id"], e["symbol"], e["side"], Decimal(e["qty"]),
                                Decimal(e["px"]), Decimal(e["fee"]), dt.datetime.fromisoformat(e["ts"]), e.get("session"))
                      for e in d["execs"]]


def _order_dict(o: BrokerOrder) -> dict:
    return {"client_order_id": o.client_order_id, "symbol": o.symbol, "side": o.side, "qty": dec_str(o.qty),
            "order_type": o.order_type, "tif": o.tif, "limit": dec_str(o.limit) if o.limit is not None else None,
            "session": o.session, "sigma_daily": o.sigma_daily, "adv": o.adv}


# Re-exported for adapters' users
__all__ = ["SimExchange", "Faults", "ACK", "REJECT", "FILL", "EXPIRED"]

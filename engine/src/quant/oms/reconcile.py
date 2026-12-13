"""Reconciliation (blueprint §2.4): make the OMS agree with the venue, then compare positions.

1. Executions since `last_exec_ts - 60 s` go through the OMS (exec_id dedupe), recovering fills whose pushed
   events were lost (a dropped socket, a crash).
2. Every working order is looked up at the venue: UNKNOWN / unacked orders the venue has are acked;
   UNKNOWN ones it never received are rejected (NOT_AT_BROKER: retrying with the same id is safe); venue-side
   cancels, rejects and expiries are applied.
3. Internal positions (baseline + booked fills) are compared with the venue's positions, symbol by symbol.

The result lists mismatches; the gateway halts a mismatched symbol, and everything if more than one.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from ..brokers import base as b
from ..core.money import ZERO
from . import states as S
from .oms import OrderManager

LOOKBACK = dt.timedelta(seconds=60)


@dataclass
class ReconcileResult:
    events: list[dict] = field(default_factory=list)  # OrderEvent messages produced
    mismatches: dict[str, dict] = field(default_factory=dict)  # symbol -> {"internal", "broker"}
    recovered_fills: int = 0
    resolved: dict[str, str] = field(default_factory=dict)  # client_order_id -> new state
    account: b.Account | None = None

    @property
    def clean(self) -> bool:
        return not self.mismatches


def reconcile(oms: OrderManager, broker: b.BrokerAdapter, now: dt.datetime) -> ReconcileResult:
    res = ReconcileResult()
    since = oms.last_exec_ts - LOOKBACK if oms.last_exec_ts is not None else None
    for ex in sorted(broker.executions(since), key=lambda e: (e.ts, e.exec_id)):
        if ex.client_order_id not in oms.orders or ex.exec_id in oms.exec_ids:
            continue  # foreign executions show up as a position mismatch below
        ev = b.BrokerEvent(b.FILL, ex.client_order_id, exec_id=ex.exec_id, qty=ex.qty, px=ex.px, fee=ex.fee, ts=ex.ts,
                           session=ex.session)
        res.events.extend(oms.on_event(ev, now))
        res.recovered_fills += 1

    for rec in oms.working():
        st = broker.order_status(rec.client_order_id)
        coid = rec.client_order_id
        if st is None:
            if rec.state == S.UNKNOWN:
                res.events.append(oms.reject(rec, "NOT_AT_BROKER", now))
                res.resolved[coid] = S.REJECTED
            elif rec.state == S.PENDING_NEW:
                pass  # not sent yet, or sent moments ago: the ack timeout turns it UNKNOWN if it never arrives
            else:
                oms._anomaly("MISSING_AT_BROKER", coid, rec.symbol, f"{rec.state} order unknown to the venue")
            continue
        if st.broker_order_id and not rec.broker_order_id:
            rec.broker_order_id = st.broker_order_id
        if rec.state in (S.UNKNOWN, S.PENDING_NEW) and st.status in ("open", "filled", "canceled", "expired"):
            res.events.extend(oms.on_event(b.BrokerEvent(b.ACK, coid, st.broker_order_id, reason="reconciled"), now))
        if st.status == "rejected":
            res.events.extend(oms.on_event(b.BrokerEvent(b.REJECT, coid, st.broker_order_id, reason="reconciled"), now))
        elif st.status in ("canceled", "expired"):
            res.events.extend(oms.on_event(b.BrokerEvent(b.CANCELED, coid, st.broker_order_id, reason=f"reconciled: {st.status}"), now))
        elif st.status == "filled" and rec.filled_qty < st.filled_qty:
            oms._anomaly("FILLS_MISSING", coid, rec.symbol, f"venue filled {st.filled_qty}, OMS booked {rec.filled_qty}")
        res.resolved.setdefault(coid, rec.state)

    acct = broker.account()
    res.account = acct
    internal = oms.positions
    for sym in sorted(set(internal) | set(acct.positions)):
        a, c = internal.get(sym, ZERO), Decimal(acct.positions.get(sym, ZERO))
        if a != c:
            res.mismatches[sym] = {"internal": a, "broker": c}
    return res

"""The order manager: one record per client_order_id, driven only by the transition table.

* Idempotent: a command whose client_order_id exists returns the existing order; a fill whose exec_id was
  seen is ignored; event ids are deterministic (client_order_id, seq), so a replay produces the same ids.
* Ledger first: every transition, fill and annotation is appended (fsynced) before the caller acks the
  message that caused it, and `OrderManager.restore` rebuilds the full state from the ledger after a crash.
* Positions follow fills: internal position = baseline (what the account held when paper trading began)
  + every booked fill. Fills are booked even on an order in a terminal state (and flagged), because the
  venue's executions are facts.
* Anything the table does not allow becomes an anomaly (the gateway halts the symbol and raises a P1).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from ..brokers import base as b
from ..core.hashing import uuid_from
from ..core.money import ZERO, dec_str
from . import states as S
from .ledger import Ledger

UTC = dt.timezone.utc


def iso(ts: dt.datetime | None) -> str | None:
    if ts is None:
        return None
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_ts(s: str | None) -> dt.datetime | None:
    if s is None:
        return None
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


@dataclass
class OrderRecord:
    client_order_id: str
    strategy_id: str
    decision_id: str
    symbol: str
    side: str
    qty: Decimal
    order_type: str
    tif: str
    limit: Decimal | None = None
    reduce_only: bool = False
    session: str | None = None
    risk_ref: dict | None = None
    state: str = S.PENDING_NEW
    filled_qty: Decimal = ZERO
    notional: Decimal = ZERO  # sum of fill qty * px, for avg_px
    fees: Decimal = ZERO
    broker_order_id: str | None = None
    seq: int = 0
    reason: str | None = None
    sent_at: dt.datetime | None = None
    send_attempts: int = 0
    cancel_after_ack: bool = False
    created_at: dt.datetime | None = None

    @property
    def avg_px(self) -> Decimal | None:
        return (self.notional / self.filled_qty) if self.filled_qty else None

    @property
    def remaining(self) -> Decimal:
        return self.qty - self.filled_qty

    @property
    def terminal(self) -> bool:
        return S.is_terminal(self.state)

    def broker_order(self) -> b.BrokerOrder:
        ref = self.risk_ref or {}
        return b.BrokerOrder(self.client_order_id, self.symbol, self.side, self.qty, self.order_type, self.tif,
                             self.limit, self.session, self.broker_order_id, float(ref.get("sigma_daily") or 0.0),
                             float(ref.get("adv") or 0.0))


@dataclass
class Anomaly:
    kind: str
    client_order_id: str | None
    symbol: str | None
    detail: str


@dataclass
class OrderManager:
    ledger: Ledger
    baseline: dict[str, Decimal] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.orders: dict[str, OrderRecord] = {}
        self.exec_ids: set[str] = set()
        self.fill_positions: dict[str, Decimal] = {}
        self.last_exec_ts: dt.datetime | None = None
        self.anomalies: list[Anomaly] = []
        self._replaying = False

    # -- queries --------------------------------------------------------------------------------
    @property
    def positions(self) -> dict[str, Decimal]:
        out = dict(self.baseline)
        for s, q in self.fill_positions.items():
            out[s] = out.get(s, ZERO) + q
        return {s: q for s, q in sorted(out.items()) if q != 0}

    def working(self) -> list[OrderRecord]:
        return [r for _, r in sorted(self.orders.items()) if not r.terminal]

    def projected_positions(self) -> dict[str, Decimal]:
        """Positions as if every working order filled completely (what the pre-trade gate measures against)."""
        out = self.positions
        for r in self.working():
            signed = r.remaining if r.side == "BUY" else -r.remaining
            out[r.symbol] = out.get(r.symbol, ZERO) + signed
        return out

    # -- commands -------------------------------------------------------------------------------
    def create(self, cmd: dict, now: dt.datetime) -> tuple[OrderRecord, bool]:
        """Register a NEW command. Returns (record, created); an existing id returns (existing, False)."""
        coid = cmd["client_order_id"]
        if coid in self.orders:
            return self.orders[coid], False
        rec = OrderRecord(coid, cmd["strategy_id"], cmd["decision_id"], cmd["symbol"], cmd["side"], Decimal(cmd["qty"]),
                          cmd["order_type"], cmd["tif"], Decimal(cmd["limit"]) if cmd.get("limit") else None,
                          bool(cmd.get("reduce_only", False)), cmd.get("session"), cmd.get("risk_ref"), created_at=now)
        self.orders[coid] = rec
        self.ledger.append("orders", {
            "client_order_id": coid, "strategy_id": rec.strategy_id, "decision_id": rec.decision_id, "symbol": rec.symbol,
            "side": rec.side, "qty": rec.qty, "order_type": rec.order_type, "tif": rec.tif, "limit": rec.limit,
            "reduce_only": rec.reduce_only, "session": rec.session, "risk_ref": rec.risk_ref, "created_at": iso(now)})
        self._log_event(rec, None, S.PENDING_NEW, now, None, None)
        return rec, True

    def reject(self, rec: OrderRecord, reason: str, now: dt.datetime) -> dict:
        return self._move(rec, S.REJECTED, now, reason=reason)

    def mark_sent(self, rec: OrderRecord, now: dt.datetime, broker_order_id: str | None) -> None:
        rec.sent_at = now
        rec.send_attempts += 1
        if broker_order_id:
            rec.broker_order_id = broker_order_id
        self._annotate(rec, "SENT", now, broker_order_id=broker_order_id)

    def mark_unknown(self, rec: OrderRecord, now: dt.datetime, reason: str = "ack timeout") -> dict:
        return self._move(rec, S.UNKNOWN, now, reason=reason)

    def request_cancel(self, rec: OrderRecord, now: dt.datetime, reason: str) -> dict | None:
        """ACKED / PARTIALLY_FILLED -> PENDING_CANCEL (the caller sends the cancel). An order not yet acked is
        cancelled as soon as it is."""
        if rec.state in (S.ACKED, S.PARTIALLY_FILLED):
            return self._move(rec, S.PENDING_CANCEL, now, reason=reason)
        if rec.state in (S.PENDING_NEW, S.UNKNOWN, S.PENDING_REPLACE):
            rec.cancel_after_ack = True
            self._annotate(rec, "CANCEL_AFTER_ACK", now, reason=reason)
        return None

    def request_replace(self, rec: OrderRecord, now: dt.datetime) -> dict:
        return self._move(rec, S.PENDING_REPLACE, now, reason="replace sent")

    # -- broker events --------------------------------------------------------------------------
    def on_event(self, ev: b.BrokerEvent, now: dt.datetime) -> list[dict]:
        """Apply one broker event; returns the OrderEvent messages it produced (possibly none)."""
        rec = self.orders.get(ev.client_order_id)
        if rec is None:
            self._anomaly("UNKNOWN_ORDER", ev.client_order_id, None, f"{ev.kind} for an order this OMS never sent")
            return []
        if ev.broker_order_id and not rec.broker_order_id:
            rec.broker_order_id = ev.broker_order_id
        k = ev.kind
        out: list[dict] = []
        if k == b.ACK:
            if rec.state in (S.PENDING_NEW, S.UNKNOWN):
                out.append(self._move(rec, S.ACKED, now, ev))
            elif rec.state == S.REJECTED:
                self._anomaly("ACK_AFTER_REJECT", rec.client_order_id, rec.symbol, "venue acked an order marked rejected")
            # any other state: a duplicate or late ack, nothing to do
        elif k == b.REJECT:
            if rec.state in (S.PENDING_NEW, S.UNKNOWN):
                out.append(self._move(rec, S.REJECTED, now, ev, reason=ev.reason or "broker reject"))
            elif rec.state != S.REJECTED:
                self._anomaly("REJECT_AFTER_ACK", rec.client_order_id, rec.symbol, f"reject while {rec.state}")
        elif k == b.FILL:
            out.extend(self._fill(rec, ev, now))
        elif k in (b.CANCELED, b.EXPIRED):
            if rec.state == S.PENDING_CANCEL:
                out.append(self._move(rec, S.CANCELED, now, ev, reason=ev.reason))
            elif rec.state in (S.ACKED, S.PARTIALLY_FILLED):
                out.append(self._move(rec, S.EXPIRED, now, ev, reason=ev.reason or "ended by venue"))
            elif rec.state in (S.PENDING_NEW, S.UNKNOWN):
                out.append(self._move(rec, S.REJECTED, now, ev, reason=ev.reason or "cancelled by venue before ack"))
            elif rec.state == S.PENDING_REPLACE:
                self._anomaly("CANCEL_DURING_REPLACE", rec.client_order_id, rec.symbol, "venue ended an order mid-replace")
        elif k == b.CANCEL_REJECT:
            if rec.state == S.PENDING_CANCEL:
                out.append(self._move(rec, S.PARTIALLY_FILLED if rec.filled_qty else S.ACKED, now, ev,
                                      reason=ev.reason or "cancel rejected"))
        elif k in (b.REPLACED, b.REPLACE_REJECT):
            if k == b.REPLACED and ev.qty is not None:
                rec.qty = ev.qty
                rec.limit = ev.limit
                self._annotate(rec, "REPLACED", now, qty=rec.qty, limit=rec.limit)
            if rec.state == S.PENDING_REPLACE:
                dst = S.FILLED if rec.filled_qty >= rec.qty else (S.PARTIALLY_FILLED if rec.filled_qty else S.ACKED)
                out.append(self._move(rec, dst, now, ev, reason=None if k == b.REPLACED else (ev.reason or "replace rejected")))
        else:
            self._anomaly("UNKNOWN_EVENT", rec.client_order_id, rec.symbol, k)
        if rec.cancel_after_ack and rec.state in (S.ACKED, S.PARTIALLY_FILLED):
            rec.cancel_after_ack = False  # the gateway sees PENDING_CANCEL in the returned events and sends the cancel
            out.append(self._move(rec, S.PENDING_CANCEL, now, reason="cancel after ack"))
        return out

    def _fill(self, rec: OrderRecord, ev: b.BrokerEvent, now: dt.datetime) -> list[dict]:
        if ev.exec_id is None or ev.qty is None or ev.px is None:
            self._anomaly("BAD_FILL", rec.client_order_id, rec.symbol, "fill without exec_id/qty/px")
            return []
        if ev.exec_id in self.exec_ids:
            return []  # duplicate delivery
        out = []
        self._book_fill(rec, ev, now)
        if rec.state in (S.PENDING_NEW, S.UNKNOWN):
            out.append(self._move(rec, S.ACKED, now, ev, reason="implicit ack (fill)"))
        if rec.terminal:
            self._anomaly("FILL_ON_TERMINAL", rec.client_order_id, rec.symbol, f"fill after {rec.state}")
            self._annotate(rec, "LATE_FILL", now, exec_id=ev.exec_id)
            return out
        if rec.filled_qty > rec.qty:
            self._anomaly("OVERFILL", rec.client_order_id, rec.symbol, f"filled {rec.filled_qty} of {rec.qty}")
        if rec.filled_qty >= rec.qty:
            dst = S.FILLED
        elif rec.state == S.PENDING_CANCEL:
            dst = S.PENDING_CANCEL
        else:
            dst = S.PARTIALLY_FILLED
        out.append(self._move(rec, dst, now, ev))
        return out

    def _book_fill(self, rec: OrderRecord, ev: b.BrokerEvent, now: dt.datetime) -> None:
        self.exec_ids.add(ev.exec_id)
        rec.filled_qty += ev.qty
        rec.notional += ev.qty * ev.px
        rec.fees += ev.fee
        signed = ev.qty if rec.side == "BUY" else -ev.qty
        self.fill_positions[rec.symbol] = self.fill_positions.get(rec.symbol, ZERO) + signed
        ts = ev.ts or now
        if self.last_exec_ts is None or ts > self.last_exec_ts:
            self.last_exec_ts = ts
        if not self._replaying:
            self.ledger.append("fills", {
                "exec_id": ev.exec_id, "client_order_id": rec.client_order_id, "symbol": rec.symbol, "side": rec.side,
                "qty": ev.qty, "px": ev.px, "fee": ev.fee, "ts": iso(ts), "session": ev.session,
                "strategy_id": rec.strategy_id, "decision_id": rec.decision_id})

    # -- internals ------------------------------------------------------------------------------
    def _move(self, rec: OrderRecord, dst: str, now: dt.datetime, ev: b.BrokerEvent | None = None,
              reason: str | None = None) -> dict:
        src = rec.state
        S.check(src, dst)
        rec.state = dst
        rec.reason = reason
        return self._log_event(rec, src, dst, now, ev, reason)

    def _log_event(self, rec: OrderRecord, src: str | None, dst: str, now: dt.datetime, ev: b.BrokerEvent | None,
                   reason: str | None) -> dict:
        rec.seq += 1
        msg = {
            "schema_version": 1,
            "event_id": uuid_from(rec.client_order_id, str(rec.seq)),
            "client_order_id": rec.client_order_id,
            "broker_order_id": rec.broker_order_id,
            "state": dst,
            "filled_qty": dec_str(rec.filled_qty),
            "avg_px": dec_str(rec.avg_px) if rec.avg_px is not None else None,
            "exec_id": ev.exec_id if ev is not None else None,
            "reason": reason,
            "ts_broker": iso(ev.ts) if ev is not None and ev.ts is not None else None,
            "ts_recv": iso(now),
        }
        if not self._replaying:
            self.ledger.append("order_events", {**{k: v for k, v in msg.items() if k != "schema_version"},
                                                "seq": rec.seq, "from_state": src, "to_state": dst})
        return msg

    def _annotate(self, rec: OrderRecord, note: str, now: dt.datetime, **extra) -> None:
        if self._replaying:
            return
        self.ledger.append("order_events", {"client_order_id": rec.client_order_id, "seq": rec.seq, "note": note,
                                            "from_state": rec.state, "to_state": rec.state, "ts_recv": iso(now),
                                            **{k: v for k, v in extra.items()}})

    def _anomaly(self, kind: str, coid: str | None, symbol: str | None, detail: str) -> None:
        self.anomalies.append(Anomaly(kind, coid, symbol, detail))

    def drain_anomalies(self) -> list[Anomaly]:
        out, self.anomalies = self.anomalies, []
        return out

    # -- restart --------------------------------------------------------------------------------
    @classmethod
    def restore(cls, ledger: Ledger, baseline: dict[str, Decimal] | None = None) -> "OrderManager":
        """Rebuild orders, states, fills and positions from the ledger (after a crash or a restart)."""
        ledger.verify("orders") if ledger.path("orders").exists() else None
        oms = cls(ledger, dict(baseline or {}))
        oms._replaying = True
        try:
            for row in ledger.rows("orders"):
                rec = OrderRecord(row["client_order_id"], row["strategy_id"], row["decision_id"], row["symbol"],
                                  row["side"], Decimal(row["qty"]), row["order_type"], row["tif"],
                                  Decimal(row["limit"]) if row.get("limit") else None, row["reduce_only"],
                                  row.get("session"), row.get("risk_ref"), created_at=parse_ts(row.get("created_at")))
                oms.orders[rec.client_order_id] = rec
            fills: dict[str, list[dict]] = {}
            for f in ledger.rows("fills"):
                fills.setdefault(f["client_order_id"], []).append(f)
            booked: set[str] = set()
            for row in ledger.rows("order_events"):
                rec = oms.orders[row["client_order_id"]]
                note = row.get("note")
                if note == "SENT":
                    rec.sent_at = parse_ts(row["ts_recv"])
                    rec.send_attempts += 1
                    if row.get("broker_order_id"):
                        rec.broker_order_id = row["broker_order_id"]
                    continue
                if note == "CANCEL_AFTER_ACK":
                    rec.cancel_after_ack = True
                    continue
                if note == "REPLACED":
                    rec.qty = Decimal(row["qty"])
                    rec.limit = Decimal(row["limit"]) if row.get("limit") else None
                    continue
                if note is not None:
                    continue
                rec.state = row["to_state"]
                rec.seq = row["seq"]
                rec.reason = row.get("reason")
                if row.get("broker_order_id"):
                    rec.broker_order_id = row["broker_order_id"]
                if rec.state == S.PENDING_CANCEL:
                    rec.cancel_after_ack = False
            for coid, fs in fills.items():
                rec = oms.orders[coid]
                for f in fs:
                    if f["exec_id"] in booked:
                        continue
                    booked.add(f["exec_id"])
                    oms._book_fill(rec, b.BrokerEvent(b.FILL, coid, exec_id=f["exec_id"], qty=Decimal(f["qty"]),
                                                      px=Decimal(f["px"]), fee=Decimal(f["fee"]), ts=parse_ts(f["ts"]),
                                                      session=f.get("session")), parse_ts(f["ts"]))
        finally:
            oms._replaying = False
        return oms

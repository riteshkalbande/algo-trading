"""The gateway service: the only process that holds a broker connection (blueprint §3.1, Python first; the
Node gateway replaces it later against the same contracts and conformance scenarios).

Each `step(now)`:
  1. operator controls (ctl.system) and engine breaker trips (evt.risk)
  2. broker connection: detect a drop -> DEGRADED (no new risk), reconnect with exponential backoff and full
     jitter (cap 30 s), reconcile, then clear
  3. broker events -> OMS -> evt.orders
  4. order commands (cmd.orders): schema check, idempotency, independent pre-trade gate, priority queue
  5. send what the token bucket allows (cancels first); honour 429 Retry-After
  6. ack timeouts -> UNKNOWN (resolved by reconciliation)
  7. heartbeat watchdog: while the engine holds a lease, a missing heartbeat halts new risk and cancels
     every working order (positions are kept)
  8. reconciliation on its interval, on request, after UNKNOWNs and reconnects -> evt.account
Time comes in through `now`, so tests drive it deterministically; `run_forever` supplies the wall clock.

Halts (any one blocks new risk; risk-reducing orders still pass the gate):
  operator (HALT_NEW / HALT_ALL), breaker (an engine hard breaker), watchdog, broker (connection degraded),
  reconcile:ALL; plus per-symbol reconcile:<SYM>. RESUME (with a written reason) clears operator, breaker
  and watchdog halts. Broker and reconciliation halts clear themselves once the cause is gone.
"""

from __future__ import annotations

import datetime as dt
import os
import random
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable

from ..brokers import base as b
from ..core.hashing import uuid_from
from ..core.money import ZERO, dec_str
from ..core.schema import errors as schema_errors
from ..data.calendars import Calendar
from ..oms import states as S
from ..oms.ledger import Ledger
from ..oms.oms import OrderManager, iso, parse_ts
from ..oms.ratelimit import P_CANCEL, P_NEW, P_REDUCE, P_REPLACE, PriorityLimiter, TokenBucket
from ..oms.reconcile import reconcile
from ..risk.breakers import ARMED, HALT
from ..risk.gate import ACCEPT, THROTTLE, AccountState, MarketSnapshot, OrderRequest, PreTradeGate, is_risk_reducing
from .bus import CMD_ORDERS, CTL_SYSTEM, EVT_ACCOUNT, EVT_ORDERS, EVT_RISK

GROUP = "gateway"
LEASE_KEY = "engine:lease"
HB_ENGINE = "hb:engine"
HB_GATEWAY = "hb:gateway"
HALTS_KEY = "gateway:halts"
RESUMABLE = {"operator", "breaker", "watchdog"}


@dataclass(frozen=True)
class GatewayConfig:
    ack_timeout_s: float = 10.0
    reconcile_interval_s: float = 30.0
    watchdog_timeout_s: float = 5.0
    broker_msgs_per_s: float = 40.0  # IB allows 50 messages/s; keep headroom
    broker_burst: float = 10.0
    reconnect_base_s: float = 1.0
    reconnect_cap_s: float = 30.0
    claim_idle_s: float = 30.0
    seed: int = 0  # reconnect jitter

    @classmethod
    def from_dict(cls, d: dict) -> "GatewayConfig":
        unknown = set(d) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"unknown gateway config keys: {sorted(unknown)}")
        return cls(**{k: (int(v) if k == "seed" else float(v)) for k, v in d.items()})


@dataclass
class Gateway:
    bus: object
    broker: b.BrokerAdapter
    oms: OrderManager
    gate: PreTradeGate
    calendar: Calendar
    ledger: Ledger
    cfg: GatewayConfig = GatewayConfig()
    settle: Callable[[], int] | None = None  # sim venue: settle market-on-open/close orders against new bars
    price_fn: Callable[[str], Decimal | None] | None = None  # fallback prices for positions (last daily close)
    consumer: str = "gw-1"
    halts: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        for stream in (CMD_ORDERS, CTL_SYSTEM, EVT_RISK):
            self.bus.ensure_group(stream, GROUP, "$" if stream == EVT_RISK else "0")
        saved = self.bus.get(HALTS_KEY)
        if saved:
            self.halts |= set(saved.get("halts", []))
        self.limiter = PriorityLimiter(TokenBucket(self.cfg.broker_msgs_per_s, self.cfg.broker_burst))
        self.connected = False
        self.reconnect_attempt = 0
        self.next_reconnect: dt.datetime | None = None
        self.last_reconcile: dt.datetime | None = None
        self.reconcile_due = True
        self.snapshot_requests: list[str] = []
        self.deferred: list[tuple[str, dict]] = []
        self.account: b.Account | None = None
        self.mismatches: dict[str, dict] = {}
        self.prices: dict[str, Decimal] = {}
        self.seen_controls = {r["cmd_id"] for r in self.ledger.rows("control_events") if "cmd_id" in r}
        self._rng = random.Random(self.cfg.seed)
        # After a restart: orders accepted but never sent go back in the queue, cancels in flight are resent
        # (both idempotent at the venue); sent-but-unacked orders time out into UNKNOWN and get reconciled.
        for rec in self.oms.working():
            if rec.state == S.PENDING_NEW and rec.sent_at is None:
                self.limiter.push(P_NEW, ("new", rec.client_order_id))
            elif rec.state == S.PENDING_CANCEL:
                self.limiter.push(P_CANCEL, ("cancel", rec.client_order_id))
        self.stats = {"sent": 0, "rate_limited": 0, "reconciles": 0, "watchdog_trips": 0, "reconnects": 0}

    # ------------------------------------------------------------------------------------------
    def start(self, now: dt.datetime) -> None:
        self._try_connect(now)

    def step(self, now: dt.datetime) -> None:
        self._controls(now)
        self._connection(now)
        if self.settle is not None and self.connected:
            self.settle()
        if self.connected:
            self._broker_events(now)
        self._commands(now)
        self._send(now)
        if self.connected:
            self._broker_events(now)  # acks and rejects for what was just sent
        self._timeouts(now)
        self._watchdog(now)
        if self.connected and (self.reconcile_due or self.snapshot_requests or self.last_reconcile is None
                               or (now - self.last_reconcile).total_seconds() >= self.cfg.reconcile_interval_s):
            self._reconcile(now)
        self.bus.set(HB_GATEWAY, {"schema_version": 1, "service": "gateway", "ts": iso(now), "pid": os.getpid()},
                     ttl_s=self.cfg.watchdog_timeout_s)

    def run_forever(self, poll_s: float = 0.5, clock: Callable[[], dt.datetime] | None = None) -> None:
        clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        self.start(clock())
        while True:
            self.step(clock())
            time.sleep(poll_s)

    # -- halts ----------------------------------------------------------------------------------
    @property
    def halted(self) -> bool:
        return any(not h.startswith("reconcile:") or h == "reconcile:ALL" for h in self.halts)

    def _set_halts(self, add: set[str] = frozenset(), remove: set[str] = frozenset()) -> None:
        before = set(self.halts)
        self.halts = (self.halts | set(add)) - set(remove)
        if self.halts != before:
            self.bus.set(HALTS_KEY, {"halts": sorted(self.halts)})

    # -- 1. controls ----------------------------------------------------------------------------
    def _controls(self, now: dt.datetime) -> None:
        for mid, msg in self.bus.read(CTL_SYSTEM, GROUP, self.consumer):
            errs = schema_errors(msg, "control_command.json")
            if errs:
                self._risk("GATE_REJECT", "P2", now, None, {"control_rejected": errs[:3]})
            elif msg["cmd_id"] not in self.seen_controls:
                self._apply_control(msg, now)
            self.bus.ack(CTL_SYSTEM, GROUP, [mid])
        for mid, msg in self.bus.read(EVT_RISK, GROUP, self.consumer):
            if msg.get("kind") == "BREAKER_TRIP" and msg.get("detail", {}).get("state") in (HALT, "FLATTEN_HALT"):
                if "breaker" not in self.halts:
                    self._set_halts({"breaker"})
            self.bus.ack(EVT_RISK, GROUP, [mid])

    def _apply_control(self, msg: dict, now: dt.datetime) -> None:
        a = msg["action"]
        self.seen_controls.add(msg["cmd_id"])
        if a == "RESUME" and not (msg.get("reason") or "").strip():
            self._risk("GATE_REJECT", "P2", now, None, {"control_rejected": "RESUME needs a written reason"})
            return
        self.ledger.append("control_events", {"cmd_id": msg["cmd_id"], "ts": iso(now), "actor": msg["actor"],
                                              "action": a, "reason": msg.get("reason"),
                                              "strategy_id": msg.get("strategy_id"), "halts_before": sorted(self.halts)})
        if a in ("HALT_NEW", "HALT_ALL"):
            self._set_halts({"operator"})
            if a == "HALT_ALL":
                self.cancel_all(now, "HALT_ALL")
        elif a == "RESUME":
            self._set_halts(remove=RESUMABLE)
            for sid in list(self.gate.halted_strategies):
                self.gate.rearm_strategy(sid)
        elif a == "STRATEGY_DISABLE" and msg.get("strategy_id"):
            self.gate.halt_strategy(msg["strategy_id"])
        elif a == "STRATEGY_ENABLE" and msg.get("strategy_id"):
            self.gate.rearm_strategy(msg["strategy_id"])
        elif a == "SNAPSHOT_REQUEST":
            self.snapshot_requests.append(msg["cmd_id"])

    def cancel_all(self, now: dt.datetime, reason: str) -> int:
        n = 0
        for rec in self.oms.working():
            self._publish_events(self._safe(lambda r=rec: [m for m in [self.oms.request_cancel(r, now, reason)] if m], rec, now))
            if rec.state == S.PENDING_CANCEL:
                self.limiter.push(P_CANCEL, ("cancel", rec.client_order_id))
                n += 1
        return n

    # -- 2. connection --------------------------------------------------------------------------
    def _connection(self, now: dt.datetime) -> None:
        if self.connected and not self.broker.is_connected():
            self._degraded(now, "connection lost")
        if not self.connected and (self.next_reconnect is None or now >= self.next_reconnect):
            self._try_connect(now)

    def _try_connect(self, now: dt.datetime) -> None:
        try:
            self.broker.connect()
        except b.NotPaperAccount:
            raise
        except b.BrokerError as e:
            self._schedule_reconnect(now, str(e))
            return
        was_degraded = "broker" in self.halts
        self.connected = True
        self.reconnect_attempt = 0
        self.next_reconnect = None
        self._reconcile(now)  # mismatches it finds raise their own reconcile halts
        if self.connected and was_degraded:
            self._set_halts(remove={"broker"})
            self.stats["reconnects"] += 1
            self._risk("BROKER_RESTORED", "P3", now, None, {})

    def _degraded(self, now: dt.datetime, why: str) -> None:
        if self.connected:
            self._risk("BROKER_DEGRADED", "P2", now, None, {"why": why})
        self.connected = False
        self._set_halts({"broker"})
        self._schedule_reconnect(now, why)

    def _schedule_reconnect(self, now: dt.datetime, why: str) -> None:
        self._set_halts({"broker"})
        cap = min(self.cfg.reconnect_cap_s, self.cfg.reconnect_base_s * (2 ** self.reconnect_attempt))
        self.reconnect_attempt += 1
        self.next_reconnect = now + dt.timedelta(seconds=self._rng.uniform(0, cap))  # full jitter

    # -- 3. broker events -----------------------------------------------------------------------
    def _broker_events(self, now: dt.datetime) -> None:
        try:
            events = self.broker.poll()
        except b.Disconnected as e:
            self._degraded(now, str(e))
            return
        for ev in events:
            rec = self.oms.orders.get(ev.client_order_id)
            msgs = self._safe(lambda e=ev: self.oms.on_event(e, now), rec, now)
            self._publish_events(msgs)
            if rec is not None and rec.state == S.PENDING_CANCEL and any(m["state"] == S.PENDING_CANCEL for m in msgs):
                self.limiter.push(P_CANCEL, ("cancel", rec.client_order_id))
        self._flush_anomalies(now)

    def _safe(self, fn, rec, now: dt.datetime) -> list[dict]:
        try:
            return fn()
        except S.StateAnomaly as e:
            self.oms._anomaly("STATE_ANOMALY", rec.client_order_id if rec else None, rec.symbol if rec else None, str(e))
            return []

    def _flush_anomalies(self, now: dt.datetime) -> None:
        for a in self.oms.drain_anomalies():
            if a.symbol:
                self._set_halts({f"reconcile:{a.symbol}"})
            self.reconcile_due = True
            self._risk("STATE_ANOMALY", "P1", now, a.symbol, {"kind": a.kind, "client_order_id": a.client_order_id,
                                                              "detail": a.detail})

    def _publish_events(self, msgs: list[dict]) -> None:
        for m in msgs:
            self.bus.publish(EVT_ORDERS, m)

    # -- 4. commands ----------------------------------------------------------------------------
    def _commands(self, now: dt.datetime) -> None:
        msgs = self.deferred + self.bus.claim_stale(CMD_ORDERS, GROUP, self.consumer, self.cfg.claim_idle_s) \
            + self.bus.read(CMD_ORDERS, GROUP, self.consumer)
        self.deferred = []
        new: list[tuple[str, dict]] = []
        seen_batch: set[str] = set()
        for mid, cmd in msgs:
            errs = schema_errors(cmd, "order_command.json")
            if errs:
                self._risk("GATE_REJECT", "P2", now, cmd.get("symbol") if isinstance(cmd, dict) else None,
                           {"bad_command": errs[:3]})
                self.bus.ack(CMD_ORDERS, GROUP, [mid])
                continue
            coid = cmd["client_order_id"]
            rec = self.oms.orders.get(coid)
            if cmd["type"] == "NEW":
                if rec is not None or coid in seen_batch:  # idempotent: the existing order stands
                    if rec is not None:
                        self.bus.publish(EVT_ORDERS, self._current(rec, now))
                    self.bus.ack(CMD_ORDERS, GROUP, [mid])
                    continue
                seen_batch.add(coid)
                new.append((mid, cmd))
            elif cmd["type"] == "CANCEL":
                if rec is not None and not rec.terminal:
                    m = self._safe(lambda r=rec: [x for x in [self.oms.request_cancel(r, now, "engine cancel")] if x], rec, now)
                    self._publish_events(m)
                    if rec.state == S.PENDING_CANCEL:
                        self.limiter.push(P_CANCEL, ("cancel", coid))
                self.bus.ack(CMD_ORDERS, GROUP, [mid])
            elif cmd["type"] == "REPLACE":
                if rec is not None and rec.state in (S.ACKED, S.PARTIALLY_FILLED):
                    self._publish_events([self.oms.request_replace(rec, now)])
                    self.limiter.push(P_REPLACE, ("replace", coid, Decimal(cmd["qty"]),
                                                  Decimal(cmd["limit"]) if cmd.get("limit") else None))
                self.bus.ack(CMD_ORDERS, GROUP, [mid])
        if new:
            self._gate_new(new, now)
        self._flush_anomalies(now)

    def _gate_new(self, new: list[tuple[str, dict]], now: dt.datetime) -> None:
        reqs, snaps = [], {}
        for _, cmd in new:
            reqs.append(OrderRequest(cmd["client_order_id"], cmd["strategy_id"], cmd["symbol"], cmd["side"],
                                     Decimal(cmd["qty"]), now))
            snap = self._snapshot(cmd, now)
            if snap is not None:
                snaps[cmd["symbol"]] = snap
        positions = self.oms.projected_positions()
        acct = AccountState(self._nav(), positions, HALT if self.halted else ARMED)
        verdicts = self.gate.check_batch(reqs, acct, snaps)
        for (mid, cmd), v in zip(new, verdicts):
            if v.action == THROTTLE:
                self.gate.verdicts.pop(cmd["client_order_id"], None)  # re-checked next step
                self.deferred.append((mid, cmd))
                continue
            rec, _ = self.oms.create(cmd, now)
            msgs = [self._current(rec, now)]
            sym_halt = f"reconcile:{rec.symbol}" in self.halts
            if v.action == ACCEPT and sym_halt and not v.risk_reducing:
                v = type(v)(v.client_order_id, "REJECT", ("SYMBOL_HALTED",), False)
            if v.action == ACCEPT:
                self.limiter.push(P_REDUCE if v.risk_reducing else P_NEW, ("new", rec.client_order_id))
            else:
                msgs.append(self.oms.reject(rec, ",".join(v.reasons) or v.action, now))
                self._risk("GATE_REJECT", "P3", now, rec.symbol, {"client_order_id": rec.client_order_id,
                                                                  "reasons": list(v.reasons)})
            self._publish_events(msgs)
            self.bus.ack(CMD_ORDERS, GROUP, [mid])

    def _snapshot(self, cmd: dict, now: dt.datetime) -> MarketSnapshot | None:
        sym = cmd["symbol"]
        ref = cmd.get("risk_ref") or {}
        q = self.broker.quote(sym) if self.connected else None
        spread = None
        if q is not None and q.mid:
            price, as_of, spread = q.mid, q.ts, q.spread_bps
        elif ref.get("price"):
            price = Decimal(ref["price"])
            as_of = parse_ts(ref["as_of"])
            # A daily decision's data is current until the next session's bar exists (same rule as the backtest).
            if cmd.get("session") and now < self._next_close(dt.date.fromisoformat(cmd["session"])):
                as_of = now
        else:
            return None
        self.prices[sym] = price
        inf = float("inf")
        avg = ref.get("avg_position")
        return MarketSnapshot(as_of, price, float(ref.get("sigma_daily") or 0.0), float(ref.get("adv") or inf),
                              float(avg) if avg else inf, spread)

    def _next_close(self, session: dt.date) -> dt.datetime:
        d = session + dt.timedelta(days=1)
        for _ in range(15):
            if self.calendar.is_session(d):
                return self.calendar.close_utc(d)
            d += dt.timedelta(days=1)
        return self.calendar.close_utc(session) + dt.timedelta(days=15)

    def _nav(self) -> Decimal:
        """NAV the gate measures limits against: the venue's own figure if it reports one, else cash plus
        positions at the last daily close (or, failing that, the last price a command or quote carried)."""
        if self.account is None:
            return ZERO
        if self.account.nav is not None:
            return self.account.nav
        nav = self.account.cash
        for sym, q in self.account.positions.items():
            px = self.price_fn(sym) if self.price_fn is not None else None
            if px is None:
                px = self.prices.get(sym)
            if px is not None:
                nav += Decimal(q) * px
        return nav

    def _current(self, rec, now: dt.datetime) -> dict:
        return {"schema_version": 1, "event_id": uuid_from(rec.client_order_id, str(rec.seq)),
                "client_order_id": rec.client_order_id, "broker_order_id": rec.broker_order_id, "state": rec.state,
                "filled_qty": dec_str(rec.filled_qty), "avg_px": dec_str(rec.avg_px) if rec.avg_px is not None else None,
                "exec_id": None, "reason": rec.reason, "ts_broker": None, "ts_recv": iso(now)}

    # -- 5. sending -----------------------------------------------------------------------------
    def _send(self, now: dt.datetime) -> None:
        if not self.connected:
            return
        while (nxt := self.limiter.pop_next(now)) is not None:
            prio, item = nxt
            kind, coid = item[0], item[1]
            rec = self.oms.orders.get(coid)
            if rec is None:
                continue
            try:
                if kind == "new":
                    if rec.state != S.PENDING_NEW:
                        continue
                    boid = self.broker.place(rec.broker_order())
                    self.oms.mark_sent(rec, now, boid)
                elif kind == "cancel":
                    if rec.state != S.PENDING_CANCEL:
                        continue
                    self.broker.cancel(coid)
                elif kind == "replace":
                    if rec.state != S.PENDING_REPLACE:
                        continue
                    self.broker.replace(coid, item[2], item[3])
                self.stats["sent"] += 1
            except b.RateLimited as e:
                self.limiter.bucket.penalize(now, e.retry_after)
                self.limiter.requeue_front(prio, item)
                self.stats["rate_limited"] += 1
                self._risk("RATE_LIMITED", "P2", now, rec.symbol, {"retry_after": e.retry_after})
                break
            except b.Disconnected as e:
                self.limiter.requeue_front(prio, item)
                self._degraded(now, str(e))
                break

    # -- 6. timeouts ----------------------------------------------------------------------------
    def _timeouts(self, now: dt.datetime) -> None:
        for rec in self.oms.working():
            if rec.state == S.PENDING_NEW and rec.sent_at is not None \
                    and (now - rec.sent_at).total_seconds() > self.cfg.ack_timeout_s:
                self._publish_events([self.oms.mark_unknown(rec, now)])
                self.reconcile_due = True

    # -- 7. watchdog ----------------------------------------------------------------------------
    def _watchdog(self, now: dt.datetime) -> None:
        lease = self.bus.get(LEASE_KEY)
        if lease is None:
            return
        started = parse_ts(lease["ts"])
        if (now - started).total_seconds() <= self.cfg.watchdog_timeout_s or self.bus.get(HB_ENGINE) is not None:
            return
        self.stats["watchdog_trips"] += 1
        self._set_halts({"watchdog"})
        n = self.cancel_all(now, "watchdog: engine heartbeat lost")
        self.bus.delete(LEASE_KEY)
        self._risk("WATCHDOG", "P1", now, None, {"lease": lease, "cancelled": n})

    # -- 8. reconciliation ----------------------------------------------------------------------
    def _reconcile(self, now: dt.datetime) -> None:
        try:
            res = reconcile(self.oms, self.broker, now)
        except b.Disconnected as e:
            self._degraded(now, str(e))
            return
        self.stats["reconciles"] += 1
        self._publish_events(res.events)
        self.account = res.account
        self.last_reconcile = now
        self.reconcile_due = False
        old = set(self.mismatches)
        self.mismatches = res.mismatches
        new_halts = {f"reconcile:{s}" for s in res.mismatches}
        if len(res.mismatches) > 1:
            new_halts.add("reconcile:ALL")
        stale = {h for h in self.halts if h.startswith("reconcile:")} - new_halts
        # symbol halts raised by an anomaly clear once the symbol reconciles cleanly
        self._set_halts(new_halts, stale)
        if res.mismatches and set(res.mismatches) != old:
            self._risk("RECONCILE_MISMATCH", "P1", now, None,
                       {s: {k: dec_str(v) for k, v in m.items()} for s, m in res.mismatches.items()})
        elif old and not res.mismatches:
            self._risk("RECONCILED", "P3", now, None, {"cleared": sorted(old)})
        self._flush_anomalies(now)
        requests = self.snapshot_requests or [None]
        self.snapshot_requests = []
        for rid in requests:
            self.bus.publish(EVT_ACCOUNT, self.account_snapshot(now, rid))

    def account_snapshot(self, now: dt.datetime, request_id: str | None = None) -> dict:
        a = self.account or b.Account(ZERO)
        return {"schema_version": 1, "snapshot_id": uuid_from("acct", iso(now), str(request_id)), "request_id": request_id,
                "ts": iso(now), "currency": a.currency, "cash": dec_str(a.cash),
                "positions": {s: dec_str(Decimal(q)) for s, q in sorted(a.positions.items())},
                "working_orders": len(self.oms.working()),
                "working_ids": [r.client_order_id for r in self.oms.working()], "reconciled": not self.mismatches and self.connected,
                "mismatches": {s: {k: dec_str(v) for k, v in m.items()} for s, m in self.mismatches.items()},
                "halts": sorted(self.halts)}

    # ------------------------------------------------------------------------------------------
    def _risk(self, kind: str, severity: str, now: dt.datetime, symbol: str | None, detail: dict) -> None:
        msg = {"schema_version": 1, "event_id": uuid_from("risk", kind, iso(now), str(symbol), str(sorted(detail.items()))),
               "kind": kind, "severity": severity, "symbol": symbol, "ts": iso(now), "detail": {**detail, "source": "gateway"}}
        self.ledger.append("risk_events", {k: v for k, v in msg.items() if k != "schema_version"})
        self.bus.publish(EVT_RISK, msg)

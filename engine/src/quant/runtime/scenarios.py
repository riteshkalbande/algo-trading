"""OMS conformance scenarios (`contracts/scenarios/*.json`), run against the gateway + OMS + SimExchange.

The scenario files are the cross-language contract: the future Node OMS must pass the same files.
A scenario is a list of steps on a deterministic clock (each `step` advances it by one second):

  {"do": "command", "alias": "o1", "cmd": {...}}       publish a NEW / CANCEL / REPLACE (defaults fill the rest)
  {"do": "step", "n": 1}                               run the gateway n times
  {"do": "advance", "seconds": 15}                     move the clock
  {"do": "venue", "action": "fill", "order": "o1", "qty": "40", "px": "100.5"}
        actions: ack, fill, expire, reject, drop_connection, set_quote
  {"do": "fault", "set": {"rate_limit_calls": 2}}      SimExchange fault switches
  {"do": "control", "action": "HALT_NEW", "reason": "..."}
  {"do": "engine_lease"} / {"do": "engine_beat"} / {"do": "engine_release"}
  {"do": "restart_gateway"}                            new gateway + OMS restored from the ledger
  {"do": "expect", "order": "o1", "state": "FILLED", "filled_qty": "100"}
  {"do": "expect_positions", "positions": {"SPY": "100"}}
  {"do": "expect_venue", "orders": 1, "place_calls": 1}
  {"do": "expect_halts", "halts": ["operator"]}
  {"do": "expect_clean"}                               reconciled, no anomalies left, ledger chains verify
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import tempfile
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from ..brokers.sim import Faults, SimExchange
from ..core.hashing import uuid_from
from ..core.schema import CONTRACTS, validate
from ..data.calendars import get_calendar
from ..oms.ledger import Ledger
from ..oms.oms import OrderManager, iso
from ..risk.gate import PreTradeGate
from ..risk.limits import RiskLimits
from .bus import CMD_ORDERS, CTL_SYSTEM, EVT_ORDERS, SqliteBus
from .gateway import HB_ENGINE, LEASE_KEY, Gateway, GatewayConfig

SCENARIOS = CONTRACTS / "scenarios"
UTC = dt.timezone.utc
START = dt.datetime(2026, 12, 18, 22, 0, tzinfo=UTC)  # after Friday's NYSE close
SYMBOLS = ("SPY", "TLT", "GLD")
# Loose limits: scenarios test OMS behaviour, not the risk limits (those have their own tests).
LIMITS = RiskLimits(max_gross=10.0, max_net=10.0, max_symbol_gross=5.0, max_sector_gross=10.0, max_position_risk=1.0,
                    max_order_notional=5.0, max_orders_per_min=100, throttle_halt_mult=10.0)


class ManualClock:
    def __init__(self, start: dt.datetime = START) -> None:
        self.t = start

    def __call__(self) -> dt.datetime:
        return self.t

    def epoch(self) -> float:
        return self.t.timestamp()

    def advance(self, seconds: float) -> None:
        self.t += dt.timedelta(seconds=seconds)


@dataclass
class Harness:
    root: Path
    cash: Decimal = Decimal("1000000")
    duplicate_bus: bool = False
    cfg: GatewayConfig = field(default_factory=GatewayConfig)

    def __post_init__(self) -> None:
        self.clock = ManualClock()
        self.bus = SqliteBus(self.root / "bus.sqlite", now=self.clock.epoch)
        if self.duplicate_bus:
            from .bus import ChaosBus

            self.bus = ChaosBus(self.bus)
        self.venue = SimExchange(cash=self.cash, clock=self.clock, faults=Faults())
        self.ledger = Ledger(self.root / "ledger", fsync=False)
        self.aliases: dict[str, str] = {}
        self.events: list[dict] = []
        self.bus.ensure_group(EVT_ORDERS, "observer", "0")
        self._new_gateway(OrderManager(self.ledger))
        self.gw.start(self.clock())

    def _new_gateway(self, oms: OrderManager) -> None:
        gate = PreTradeGate(LIMITS, SYMBOLS, {s: "unknown" for s in SYMBOLS}, {s: Decimal(1) for s in SYMBOLS})
        self.gw = Gateway(self.bus, self.venue, oms, gate, get_calendar("XNYS"), self.ledger, self.cfg)

    def restart_gateway(self) -> None:
        """The gateway process dies and restarts: OMS state comes back from the ledger only."""
        self._new_gateway(OrderManager.restore(self.ledger))
        self.gw.start(self.clock())

    def coid(self, alias: str) -> str:
        return self.aliases.setdefault(alias, "scn-" + uuid_from("scenario", alias).replace("-", "")[:20])

    def command(self, alias: str, cmd: dict) -> None:
        full = {"schema_version": 1, "cmd_id": uuid_from("cmd", alias, cmd.get("type", "NEW"), str(len(self.events))),
                "client_order_id": self.coid(alias), "type": "NEW", "symbol": "SPY", "side": "BUY", "qty": "100",
                "order_type": "MARKET_ON_OPEN", "limit": None, "tif": "OPG", "strategy_id": "A_trend",
                "decision_id": "scenario", "reduce_only": False, "session": "2026-12-18",
                "risk_ref": {"price": "100", "as_of": "2026-12-18T21:00:00Z", "sigma_daily": 0.01, "adv": 1e9,
                             "avg_position": 1e6}}
        full.update(cmd)
        validate(full, "order_command.json")
        self.bus.publish(CMD_ORDERS, full)

    def control(self, action: str, reason: str | None = None, strategy_id: str | None = None) -> None:
        msg = {"schema_version": 1, "cmd_id": uuid_from("ctl", action, iso(self.clock())), "action": action,
               "actor": "scenario", "reason": reason, "strategy_id": strategy_id, "ts": iso(self.clock())}
        validate(msg, "control_command.json")
        self.bus.publish(CTL_SYSTEM, msg)

    def step(self, n: int = 1) -> None:
        for _ in range(n):
            self.clock.advance(1)
            self.gw.step(self.clock())
            for mid, m in self.bus.read(EVT_ORDERS, "observer", "obs"):
                validate(m, "order_event.json")
                self.events.append(m)
                self.bus.ack(EVT_ORDERS, "observer", [mid])

    def order(self, alias: str):
        return self.gw.oms.orders.get(self.coid(alias))


def run_scenario(spec: dict, root: Path | None = None) -> Harness:
    tmp = root or Path(tempfile.mkdtemp(prefix="scn-"))
    h = Harness(tmp, duplicate_bus=bool(spec.get("duplicate_bus", False)))
    try:
        for i, st in enumerate(spec["steps"]):
            where = f"{spec['name']} step {i} ({st['do']})"
            _do(h, st, where)
    finally:
        h.bus.close()
        if root is None:
            shutil.rmtree(tmp, ignore_errors=True)
    return h


def _do(h: Harness, st: dict, where: str) -> None:
    d = st["do"]
    if d == "command":
        cmd = dict(st.get("cmd", {}))
        h.command(st["alias"], cmd)
    elif d == "step":
        h.step(int(st.get("n", 1)))
    elif d == "advance":
        h.clock.advance(float(st["seconds"]))
    elif d == "venue":
        a = st["action"]
        if a == "drop_connection":
            h.venue.drop_connection()
        elif a == "set_quote":
            h.venue.set_quote(st["symbol"], Decimal(st["bid"]), Decimal(st["ask"]), None, h.clock())
        else:
            coid = h.coid(st["order"])
            if a == "ack":
                h.venue.ack(coid)
            elif a == "fill":
                h.venue.fill(coid, Decimal(st["qty"]), Decimal(st["px"]))
            elif a == "expire":
                h.venue.expire(coid)
            elif a == "reject":
                h.venue.reject(coid, st.get("reason", "venue reject"))
            else:
                raise ValueError(f"{where}: unknown venue action {a}")
    elif d == "fault":
        for k, v in st["set"].items():
            setattr(h.venue.faults, k, v)
    elif d == "control":
        h.control(st["action"], st.get("reason"), st.get("strategy_id"))
    elif d == "engine_lease":
        h.bus.set(LEASE_KEY, {"ts": iso(h.clock()), "run": "scenario"})
        h.bus.set(HB_ENGINE, {"ts": iso(h.clock())}, ttl_s=h.cfg.watchdog_timeout_s)
    elif d == "engine_beat":
        h.bus.set(HB_ENGINE, {"ts": iso(h.clock())}, ttl_s=h.cfg.watchdog_timeout_s)
    elif d == "engine_release":
        h.bus.delete(LEASE_KEY)
    elif d == "restart_gateway":
        h.restart_gateway()
    elif d == "expect":
        rec = h.order(st["order"])
        if rec is None:
            raise AssertionError(f"{where}: order {st['order']} unknown to the OMS")
        if "state" in st and rec.state != st["state"]:
            raise AssertionError(f"{where}: {st['order']} is {rec.state}, expected {st['state']} ({rec.reason})")
        if "filled_qty" in st and rec.filled_qty != Decimal(st["filled_qty"]):
            raise AssertionError(f"{where}: {st['order']} filled {rec.filled_qty}, expected {st['filled_qty']}")
        if "reason_contains" in st and st["reason_contains"] not in (rec.reason or ""):
            raise AssertionError(f"{where}: reason {rec.reason!r} lacks {st['reason_contains']!r}")
    elif d == "expect_absent":
        if h.order(st["order"]) is not None:
            raise AssertionError(f"{where}: {st['order']} should not exist")
    elif d == "expect_positions":
        want = {k: Decimal(v) for k, v in st["positions"].items() if Decimal(v) != 0}
        got = h.gw.oms.positions
        if got != want:
            raise AssertionError(f"{where}: OMS positions {got}, expected {want}")
        venue = {k: v for k, v in h.venue.positions.items() if v != 0}
        if venue != want:
            raise AssertionError(f"{where}: venue positions {venue}, expected {want}")
    elif d == "expect_venue":
        if "orders" in st and len(h.venue.orders) != st["orders"]:
            raise AssertionError(f"{where}: venue has {len(h.venue.orders)} orders, expected {st['orders']}")
        if "place_calls_max" in st and h.venue.calls["place"] > st["place_calls_max"]:
            raise AssertionError(f"{where}: {h.venue.calls['place']} place calls > {st['place_calls_max']}")
        if "open" in st:
            n = sum(1 for o in h.venue.orders.values() if o.status == "open")
            if n != st["open"]:
                raise AssertionError(f"{where}: {n} open venue orders, expected {st['open']}")
    elif d == "expect_halts":
        if sorted(h.gw.halts) != sorted(st["halts"]):
            raise AssertionError(f"{where}: halts {sorted(h.gw.halts)}, expected {sorted(st['halts'])}")
    elif d == "expect_clean":
        if h.gw.mismatches:
            raise AssertionError(f"{where}: unreconciled {h.gw.mismatches}")
        if h.gw.oms.anomalies:
            raise AssertionError(f"{where}: anomalies {h.gw.oms.anomalies}")
        h.ledger.verify_all()
        ids = [e["event_id"] for e in h.events]
        states = {}
        for e in h.events:
            states.setdefault(e["event_id"], e["state"])
            if states[e["event_id"]] != e["state"]:
                raise AssertionError(f"{where}: event id {e['event_id']} reused for a different state")
        del ids
    else:
        raise ValueError(f"{where}: unknown step")


def load_scenarios() -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(SCENARIOS.glob("*.json"))]

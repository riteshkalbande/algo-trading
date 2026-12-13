"""Milestone 3 building blocks: transition table, ledger hash chain, OMS restore, rate limiter, bus, schemas."""

import datetime as dt
import json
import unittest
from decimal import Decimal

from quant.brokers import base as b
from quant.core.schema import errors, validate
from quant.oms import states as S
from quant.oms.ledger import Ledger, LedgerError
from quant.oms.oms import OrderManager
from quant.oms.ratelimit import P_CANCEL, P_NEW, P_REDUCE, PriorityLimiter, TokenBucket
from quant.runtime.bus import ChaosBus, SqliteBus
from quant.runtime.scenarios import load_scenarios, run_scenario

from .helpers import TempDir

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 12, 18, 22, 0, tzinfo=UTC)


def cmd(coid="c" * 20, **kw):
    d = {"schema_version": 1, "cmd_id": "x", "client_order_id": coid, "type": "NEW", "symbol": "SPY", "side": "BUY",
         "qty": "100", "order_type": "MARKET_ON_OPEN", "limit": None, "tif": "OPG", "strategy_id": "A_trend",
         "decision_id": "d", "reduce_only": False, "session": "2026-12-18", "risk_ref": None}
    d.update(kw)
    return d


class TransitionTableTest(unittest.TestCase):
    def test_table_matches_blueprint(self):
        t = S.transitions()
        self.assertEqual(S.TERMINAL, {"FILLED", "CANCELED", "REJECTED", "EXPIRED"})
        for terminal in S.TERMINAL:
            self.assertEqual(t[terminal], frozenset())
        # every edge of the blueprint section 2.4 diagram is present
        for src, dst in [("PENDING_NEW", "REJECTED"), ("PENDING_NEW", "ACKED"), ("PENDING_NEW", "UNKNOWN"),
                         ("UNKNOWN", "ACKED"), ("UNKNOWN", "REJECTED"), ("ACKED", "PARTIALLY_FILLED"),
                         ("PARTIALLY_FILLED", "PARTIALLY_FILLED"), ("PARTIALLY_FILLED", "FILLED"), ("ACKED", "FILLED"),
                         ("ACKED", "PENDING_REPLACE"), ("PARTIALLY_FILLED", "PENDING_REPLACE"),
                         ("PENDING_REPLACE", "ACKED"), ("PENDING_REPLACE", "PARTIALLY_FILLED"),
                         ("ACKED", "PENDING_CANCEL"), ("PARTIALLY_FILLED", "PENDING_CANCEL"),
                         ("PENDING_CANCEL", "CANCELED"), ("PENDING_CANCEL", "FILLED"), ("ACKED", "EXPIRED")]:
            self.assertTrue(S.allowed(src, dst), (src, dst))
        with self.assertRaises(S.StateAnomaly):
            S.check("FILLED", "CANCELED")
        with self.assertRaises(S.StateAnomaly):
            S.check("PENDING_NEW", "FILLED")  # a fill before an ack goes through ACKED first

    def test_implicit_ack_and_late_fill(self):
        with TempDir() as root:
            oms = OrderManager(Ledger(root, fsync=False))
            rec, _ = oms.create(cmd(), T0)
            msgs = oms.on_event(b.BrokerEvent(b.FILL, rec.client_order_id, exec_id="e1", qty=Decimal(100), px=Decimal(10)), T0)
            self.assertEqual([m["state"] for m in msgs], ["ACKED", "FILLED"])
            # a fill on a terminal order is booked (positions follow the venue) and flagged
            oms.on_event(b.BrokerEvent(b.FILL, rec.client_order_id, exec_id="e2", qty=Decimal(5), px=Decimal(10)), T0)
            self.assertEqual(oms.positions, {"SPY": Decimal(105)})
            self.assertEqual([a.kind for a in oms.drain_anomalies()], ["FILL_ON_TERMINAL"])

    def test_unrequested_cancel_is_expiry(self):
        with TempDir() as root:
            oms = OrderManager(Ledger(root, fsync=False))
            rec, _ = oms.create(cmd(), T0)
            oms.on_event(b.BrokerEvent(b.ACK, rec.client_order_id, "B1"), T0)
            oms.on_event(b.BrokerEvent(b.CANCELED, rec.client_order_id, "B1"), T0)
            self.assertEqual(rec.state, S.EXPIRED)


class LedgerTest(unittest.TestCase):
    def test_chain_detects_tampering(self):
        with TempDir() as root:
            led = Ledger(root, fsync=False)
            for i in range(5):
                led.append("fills", {"exec_id": f"e{i}", "qty": Decimal("1.5"), "ts": T0})
            self.assertEqual(led.verify("fills"), 5)
            p = led.path("fills")
            lines = p.read_text(encoding="utf-8").splitlines()
            row = json.loads(lines[2])
            row["qty"] = "100"
            lines[2] = json.dumps(row, sort_keys=True, separators=(",", ":"))
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            with self.assertRaises(LedgerError):
                Ledger(root).verify("fills")
            # deleting a row also breaks the chain
            del lines[2]
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            with self.assertRaises(LedgerError):
                Ledger(root).verify("fills")

    def test_restore_rebuilds_state(self):
        with TempDir() as root:
            led = Ledger(root, fsync=False)
            oms = OrderManager(led, {"TLT": Decimal(7)})
            a, _ = oms.create(cmd("a" * 20), T0)
            c, _ = oms.create(cmd("c" * 20, side="SELL", symbol="TLT", qty="5"), T0)
            oms.mark_sent(a, T0, "B1")
            oms.on_event(b.BrokerEvent(b.ACK, a.client_order_id, "B1"), T0)
            oms.on_event(b.BrokerEvent(b.FILL, a.client_order_id, exec_id="e1", qty=Decimal(40), px=Decimal("10.5")), T0)
            oms.request_cancel(a, T0, "test")
            oms.on_event(b.BrokerEvent(b.ACK, c.client_order_id, "B2"), T0)
            back = OrderManager.restore(Ledger(root), {"TLT": Decimal(7)})
            for coid, rec in oms.orders.items():
                r2 = back.orders[coid]
                self.assertEqual((r2.state, r2.filled_qty, r2.avg_px, r2.broker_order_id, r2.seq),
                                 (rec.state, rec.filled_qty, rec.avg_px, rec.broker_order_id, rec.seq))
            self.assertEqual(back.positions, oms.positions)
            self.assertEqual(back.positions, {"SPY": Decimal(40), "TLT": Decimal(7)})
            self.assertEqual(back.exec_ids, {"e1"})
            self.assertEqual(back.orders["a" * 20].sent_at, T0)


class RateLimiterTest(unittest.TestCase):
    def test_priority_and_retry_after(self):
        lim = PriorityLimiter(TokenBucket(rate_per_s=1.0, burst=2.0))
        lim.push(P_NEW, "new1")
        lim.push(P_REDUCE, "reduce1")
        lim.push(P_CANCEL, "cancel1")
        lim.push(P_NEW, "new2")
        got = [lim.pop_next(T0), lim.pop_next(T0), lim.pop_next(T0)]
        self.assertEqual([g[1] if g else None for g in got], ["cancel1", "reduce1", None])  # burst of 2
        lim.bucket.penalize(T0, retry_after=5.0)
        self.assertIsNone(lim.pop_next(T0 + dt.timedelta(seconds=4)))  # Retry-After honoured
        self.assertEqual(lim.pop_next(T0 + dt.timedelta(seconds=5))[1], "new1")  # one probe when it ends
        # then the rate is halved for 60 s: one token per 2 s
        self.assertIsNone(lim.pop_next(T0 + dt.timedelta(seconds=6)))
        self.assertEqual(lim.pop_next(T0 + dt.timedelta(seconds=7))[1], "new2")


class BusTest(unittest.TestCase):
    def test_streams_groups_pending_and_ttl(self):
        with TempDir() as root:
            t = [1000.0]
            bus = SqliteBus(root / "bus.sqlite", now=lambda: t[0])
            bus.ensure_group("s", "g", "0")
            for i in range(3):
                bus.publish("s", {"i": i})
            got = bus.read("s", "g", "c1", count=2)
            self.assertEqual([m["i"] for _, m in got], [0, 1])
            self.assertEqual(bus.pending("s", "g"), 2)
            bus.ack("s", "g", [got[0][0]])
            # consumer c1 died holding message 1: after the idle time another consumer claims it
            self.assertEqual(bus.claim_stale("s", "g", "c2", 30.0), [])
            t[0] += 31
            self.assertEqual([m["i"] for _, m in bus.claim_stale("s", "g", "c2", 30.0)], [1])
            self.assertEqual([m["i"] for _, m in bus.read("s", "g", "c2")], [2])
            bus.ensure_group("s", "late", "$")  # a group created at '$' sees only new messages
            self.assertEqual(bus.read("s", "late", "c"), [])
            bus.set("hb", {"ok": 1}, ttl_s=5)
            self.assertEqual(bus.get("hb"), {"ok": 1})
            t[0] += 6
            self.assertIsNone(bus.get("hb"))
            # a second connection (another process) sees the same streams
            other = SqliteBus(root / "bus.sqlite", now=lambda: t[0])
            self.assertEqual(len(other.tail("s", 10)), 3)
            ChaosBus(other).publish("s", {"i": 3})
            self.assertEqual(len(bus.tail("s", 10)), 5)
            other.close()
            bus.close()


class SchemaTest(unittest.TestCase):
    def test_messages_are_checked(self):
        validate(cmd(), "order_command.json")
        self.assertTrue(errors(cmd(qty="1e3"), "order_command.json"))  # decimals are plain strings
        self.assertTrue(errors(cmd(side="HOLD"), "order_command.json"))
        self.assertTrue(errors({**cmd(), "extra": 1}, "order_command.json"))
        self.assertTrue(errors(cmd(risk_ref={"price": "10"}), "order_command.json"))  # as_of required


class ConformanceTest(unittest.TestCase):
    """contracts/scenarios: the OMS conformance suite (the Node OMS must pass the same files later)."""

    def test_scenarios(self):
        specs = load_scenarios()
        self.assertGreaterEqual(len(specs), 20)
        for spec in specs:
            with self.subTest(spec["name"]):
                run_scenario(spec)


if __name__ == "__main__":
    unittest.main()

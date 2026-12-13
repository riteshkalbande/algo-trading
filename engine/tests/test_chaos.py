"""Milestone 3 chaos tests (blueprint exit criteria): kill the engine mid-order, kill the gateway, drop the broker
connection, duplicate every bus message, delay acks, return 429s. Each run must end reconciled, with no
duplicate orders, parity at 100 %, and exactly the clean run's positions and cash."""

import unittest

from quant.oms.ledger import Ledger
from quant.runtime.feed import BarFeed
from quant.runtime.gateway import HB_ENGINE, LEASE_KEY
from quant.runtime.parity import run_parity

from .helpers import TempDir
from .paper_helpers import PaperLoop

DAYS = 6


class _Killed(BaseException):
    pass


def finish(L):
    for _ in range(5):
        L.wait(1)
    return {"cash": L.gw.broker.cash, "positions": dict(L.gw.broker.positions)}


class ChaosTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with TempDir() as root:
            L = PaperLoop(root, sessions=600)
            for d in L.paper_days(DAYS):
                L.day(d)
            cls.clean = finish(L)
            cls.clean_orders = len(L.gw.broker.orders)
            L.bus.close()

    def check(self, L, extra_orders=0):
        end = finish(L)
        self.assertEqual(end, self.clean)
        self.assertEqual(L.gw.mismatches, {})
        self.assertEqual(L.gw.oms.positions, {k: v for k, v in L.gw.broker.positions.items() if v})
        self.assertEqual(len(L.gw.broker.orders), self.clean_orders + extra_orders)  # nothing doubled
        Ledger(L.pcfg.state_dir / "ledger").verify_all()
        rep = run_parity(L.pcfg, full=True, now=L.clock())
        self.assertEqual(rep["mismatches"], [])
        self.assertEqual(rep["parity_pct"], 100.0)

    def test_duplicate_every_bus_message(self):
        with TempDir() as root:
            L = PaperLoop(root, sessions=600, chaos_bus=True)
            for d in L.paper_days(DAYS):
                L.day(d)
            self.check(L)
            L.bus.close()

    def test_delayed_acks(self):
        with TempDir() as root:
            L = PaperLoop(root, sessions=600)
            for d in L.paper_days(DAYS):
                L.gw.broker.faults.ack_delay_polls = 40  # 20 s of gateway steps: past the 10 s ack timeout
                L.day(d)
            self.assertGreater(L.gw.stats["reconciles"], DAYS)
            self.check(L)
            L.bus.close()

    def test_rate_limits(self):
        with TempDir() as root:
            L = PaperLoop(root, sessions=600)
            for d in L.paper_days(DAYS):
                L.gw.broker.faults.rate_limit_calls = 3
                L.gw.broker.faults.retry_after = 2.0
                L.day(d)
            self.assertGreater(L.gw.stats["rate_limited"], 0)
            self.check(L)
            L.bus.close()

    def test_broker_connection_drops_and_fill_events_are_lost(self):
        with TempDir() as root:
            L = PaperLoop(root, sessions=600)
            uni = L.pcfg.strategy().universe
            feed = BarFeed(L.live, uni, now=L.clock)
            days = L.paper_days(DAYS)
            for i, d in enumerate(days):
                if i:
                    # the socket dies overnight; the venue fills the open orders while it is down
                    L.gw.broker.drop_connection()
                    L.publish_until(d)
                    self.assertGreater(L.gw.broker.settle(feed.next_bar), 0)
                L.day(d)
                self.assertNotIn("broker", L.gw.halts)
            self.assertGreaterEqual(L.gw.stats["reconnects"], DAYS - 1)
            self.check(L)
            L.bus.close()

    def test_gateway_restarts_between_order_and_fill(self):
        with TempDir() as root:
            L = PaperLoop(root, sessions=600)
            for d in L.paper_days(DAYS):
                L.day(d)
                L.start_gateway(broker=L.gw.broker)  # the process dies; the venue keeps the orders
            self.check(L)
            L.bus.close()

    def test_engine_killed_mid_decision(self):
        """The engine dies after publishing its orders, before it releases its lease. The watchdog notices the
        missing heartbeat, halts new risk and cancels the working orders. After an operator RESUME, the same
        decision is resent under new ids (--retry) and the run ends exactly where the clean run does."""
        with TempDir() as root:
            L = PaperLoop(root, sessions=600)
            days = L.paper_days(DAYS)
            killed = 0
            for i, d in enumerate(days):
                if i != 2:
                    L.day(d)
                    continue
                L.publish_until(d)
                for _ in range(3):
                    L.wait(1)

                class OneBeat:
                    def __init__(self, bus):
                        self.bus = bus

                    def start(self):
                        self.bus.set(HB_ENGINE, {"ts": "x"}, ttl_s=5)

                    def beat(self):
                        pass

                    def stop(self):
                        pass  # a killed process never stops its heartbeat thread cleanly; it just stops beating

                real_delete = L.bus.delete
                L.bus.delete = lambda key: None if key == LEASE_KEY else real_delete(key)
                L.runner.await_verdicts = lambda coids: (_ for _ in ()).throw(_Killed())
                with self.assertRaises(_Killed):
                    L.runner.decide(heartbeat=OneBeat(L.bus))
                del L.runner.await_verdicts
                L.bus.delete = real_delete
                for _ in range(12):
                    L.wait(1)
                self.assertIn("watchdog", L.gw.halts)
                cancelled = [r for r in L.gw.oms.orders.values() if r.state == "CANCELED"]
                killed = len(cancelled)
                self.assertGreater(killed, 0)
                self.assertEqual(L.gw.oms.working(), [])
                # the operator reviews and resumes; the decision is resent under new ids
                from quant.core.hashing import uuid_from
                from quant.oms.oms import iso
                L.bus.publish("ctl.system", {"schema_version": 1, "cmd_id": uuid_from("resume", iso(L.clock())),
                                             "action": "RESUME", "actor": "test", "reason": "engine restarted",
                                             "strategy_id": None, "ts": iso(L.clock())})
                L.wait(1)
                self.assertEqual(L.gw.halts, set())
                res = L.runner.decide(retry="r1")
                self.assertTrue(all(v == "ACKED" for v in res.verdicts.values()))
                L.results.append(res)
            self.check(L, extra_orders=killed)
            L.bus.close()


if __name__ == "__main__":
    unittest.main()

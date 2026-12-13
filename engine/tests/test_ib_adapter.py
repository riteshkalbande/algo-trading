"""Interactive Brokers adapter against a fake `ib_async.IB`: the paper-only guard, order mapping, event mapping,
idempotent resends, rate errors, and the reconciliation queries. (No real TWS session is involved.)"""

import datetime as dt
import unittest
from decimal import Decimal
from types import SimpleNamespace as NS

from quant.brokers import base as b
from quant.brokers.ib import IBAdapter
from quant.data.universe import Instrument, Universe

UTC = dt.timezone.utc
UNI = Universe("t", "XNYS", "USD", (Instrument("SPY"), Instrument("TLT")))


class Ev:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, h):
        self.handlers.append(h)
        return self

    def emit(self, *a):
        for h in self.handlers:
            h(*a)


class Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


API = NS(IB=None, Stock=lambda s, e, c: NS(symbol=s, exchange=e, currency=c, secType="STK"),
         Crypto=lambda s, e, c: NS(symbol=s, exchange=e, currency=c, secType="CRYPTO"),
         Order=lambda: Obj(orderId=0, lmtPrice=0.0), ExecutionFilter=lambda: Obj(time=""))


class FakeIB:
    def __init__(self, accounts=("DU1234567",)):
        self.accounts = list(accounts)
        self.connected = False
        self.orderStatusEvent, self.commissionReportEvent, self.errorEvent = Ev(), Ev(), Ev()
        self.placed, self.cancelled = [], []
        self._trades = {}
        self.next_id = 100
        self.fills = []
        self.pos = []
        self.summary = [NS(tag="TotalCashValue", value="5000.5", currency="USD"),
                        NS(tag="NetLiquidation", value="9000", currency="USD")]

    def connect(self, host, port, clientId, timeout):
        self.connected = True

    def managedAccounts(self):
        return self.accounts

    def isConnected(self):
        return self.connected

    def disconnect(self):
        self.connected = False

    def reqMarketDataType(self, t):
        self.mdt = t

    def trades(self):
        return list(self._trades.values())

    def reqCompletedOrders(self, api_only):
        return []

    def placeOrder(self, contract, order):
        if not order.orderId:
            order.orderId = self.next_id
            self.next_id += 1
        self.placed.append((contract, order))
        t = self._trades.get(order.orderId)
        if t is None:
            t = self._trades[order.orderId] = NS(order=order, contract=contract,
                                                 orderStatus=NS(status="PendingSubmit", filled=0))
        return t

    def cancelOrder(self, order):
        self.cancelled.append(order.orderId)

    def sleep(self, s):
        pass

    def reqExecutions(self, flt):
        return list(self.fills)

    def positions(self, account):
        return list(self.pos)

    def accountSummary(self, account):
        return list(self.summary)

    def status(self, order_id, status, filled=0):
        t = self._trades[order_id]
        t.orderStatus.status, t.orderStatus.filled = status, filled
        self.orderStatusEvent.emit(t)

    def fill(self, order_id, exec_id, shares, price, commission):
        t = self._trades[order_id]
        f = NS(execution=NS(execId=exec_id, orderId=order_id, shares=shares, price=price, side="BOT",
                            orderRef=t.order.orderRef), contract=t.contract, time=dt.datetime(2026, 12, 21, 14, 30, tzinfo=UTC),
               commissionReport=NS(commission=commission))
        self.fills.append(f)
        self.commissionReportEvent.emit(t, f, f.commissionReport)


def adapter(ib=None, port=7497, account="DU1234567"):
    return IBAdapter(UNI, account, port=port, ib=ib or FakeIB(), api=API)


def order(coid="c" * 20, **kw):
    d = dict(client_order_id=coid, symbol="SPY", side="BUY", qty=Decimal(10), order_type="MARKET_ON_OPEN", tif="OPG")
    d.update(kw)
    return b.BrokerOrder(**d)


class PaperOnlyGuardTest(unittest.TestCase):
    def test_refuses_live_ports(self):
        for port in (7496, 4001, 1234):
            with self.assertRaises(b.NotPaperAccount):
                adapter(port=port).connect()

    def test_refuses_non_paper_accounts(self):
        with self.assertRaises(b.NotPaperAccount):
            adapter(account="U1234567").connect()  # live account ids do not start with DU
        ib = FakeIB(accounts=("DU1234567", "U7654321"))  # a session that also manages a live account
        with self.assertRaises(b.NotPaperAccount):
            adapter(ib).connect()
        self.assertFalse(ib.connected)
        with self.assertRaises(b.NotPaperAccount):
            adapter(FakeIB(accounts=("DU9999999",))).connect()  # not the configured account

    def test_from_config_needs_account(self):
        with self.assertRaises(b.NotPaperAccount):
            IBAdapter.from_config({}, UNI)

    def test_paper_connects(self):
        a = adapter()
        a.connect()
        self.assertTrue(a.is_connected())
        self.assertEqual(a.ib.mdt, 3)


class MappingTest(unittest.TestCase):
    def setUp(self):
        self.ib = FakeIB()
        self.a = adapter(self.ib)
        self.a.connect()

    def test_order_mapping(self):
        boid = self.a.place(order())
        c, o = self.ib.placed[0]
        self.assertEqual((c.symbol, c.exchange, c.currency), ("SPY", "SMART", "USD"))
        self.assertEqual((o.action, o.totalQuantity, o.orderType, o.tif, o.orderRef, o.account),
                         ("BUY", 10.0, "MKT", "OPG", "c" * 20, "DU1234567"))
        self.assertEqual(boid, "100")
        moc = self.a.ib_order(order(order_type="MARKET_ON_CLOSE", tif="CLS"))
        self.assertEqual((moc.orderType, moc.tif), ("MOC", "DAY"))
        lmt = self.a.ib_order(order(order_type="LIMIT", tif="DAY", limit=Decimal("99.5")))
        self.assertEqual((lmt.orderType, lmt.lmtPrice), ("LMT", 99.5))

    def test_resend_is_the_same_order(self):
        self.a.place(order())
        self.a.place(order())  # same client id: not placed again
        self.assertEqual(len(self.ib.placed), 1)
        fresh = adapter(self.ib)  # e.g. after a restart: resend with the stored IB order id
        fresh.connect()
        fresh._trades.clear()
        fresh.place(order(broker_order_id="100"))
        self.assertEqual(self.ib.placed[-1][1].orderId, 100)
        self.assertEqual(len(self.ib.trades()), 1)

    def test_events(self):
        self.a.place(order())
        self.ib.status(100, "PreSubmitted")
        self.ib.status(100, "Submitted")  # a second status is not a second ack
        self.ib.fill(100, "0001.01", 4, 450.25, 1.0)
        self.ib.fill(100, "0001.02", 6, 450.5, 1.0)
        ev = self.a.poll()
        self.assertEqual([e.kind for e in ev], ["ack", "fill", "fill"])
        self.assertEqual((ev[1].exec_id, ev[1].qty, ev[1].px, ev[1].fee), ("0001.01", Decimal(4), Decimal("450.25"),
                                                                         Decimal("1.0")))
        self.a.place(order("d" * 20))
        self.ib.errorEvent.emit(101, 201, "Order rejected - reason: no trading permissions", None)
        self.ib.status(101, "Inactive")
        rej = self.a.poll()
        self.assertEqual(rej[0].kind, "reject")
        self.assertIn("201", rej[0].reason)
        self.ib.status(100, "Cancelled")
        self.assertEqual(self.a.poll()[0].kind, "canceled")

    def test_rate_error_becomes_rate_limited(self):
        self.ib.errorEvent.emit(-1, 100, "Max rate of messages per second has been exceeded", None)
        with self.assertRaises(b.RateLimited):
            self.a.place(order())
        self.a.place(order())  # the next call goes through

    def test_reconciliation_queries(self):
        self.a.place(order())
        self.ib.status(100, "Filled", 10)
        self.ib.fill(100, "0001.01", 10, 450.0, 1.0)
        st = self.a.order_status("c" * 20)
        self.assertEqual((st.status, st.filled_qty, st.broker_order_id), ("filled", Decimal(10), "100"))
        self.assertIsNone(self.a.order_status("z" * 20))
        ex = self.a.executions(dt.datetime(2026, 12, 21, tzinfo=UTC))
        self.assertEqual([(e.exec_id, e.client_order_id, e.symbol, e.side, e.qty) for e in ex],
                         [("0001.01", "c" * 20, "SPY", "BUY", Decimal(10))])
        self.ib.pos = [NS(contract=NS(symbol="SPY"), position=10.0), NS(contract=NS(symbol="TLT"), position=0.0)]
        acct = self.a.account()
        self.assertEqual((acct.cash, acct.nav, acct.positions, acct.currency),
                         (Decimal("5000.5"), Decimal("9000"), {"SPY": Decimal("10.0")}, "USD"))

    def test_disconnect(self):
        self.ib.connected = False
        with self.assertRaises(b.Disconnected):
            self.a.poll()
        with self.assertRaises(b.Disconnected):
            self.a.place(order())


if __name__ == "__main__":
    unittest.main()

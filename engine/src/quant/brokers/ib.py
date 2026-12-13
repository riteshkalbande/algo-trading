"""Interactive Brokers adapter, **paper accounts only**, over `ib_async` (the maintained successor of
ib_insync; optional: `pip install ib_async`). TWS or IB Gateway must be running and logged in to the
paper account, with the API enabled.

Paper-only guard (hard rule: no live account, ever): `connect` refuses the live ports (7496 TWS, 4001
Gateway) and anything outside the paper ports, then refuses any session whose managed accounts are not
all paper accounts (IB paper account ids start with "DU"), and requires the configured account to be one
of them. A refusal raises NotPaperAccount, which the gateway never swallows.

Mapping:
  * client_order_id travels in `orderRef`; IB's own orderId is the broker_order_id. A resend reuses the
    stored orderId, which IB treats as the same order (a modification), so retries never duplicate.
  * MARKET_ON_OPEN -> MKT with TIF OPG; MARKET_ON_CLOSE -> MOC (DAY); LIMIT -> LMT (DAY/GTC/IOC).
  * Status Submitted/PreSubmitted -> ack; Cancelled/ApiCancelled -> canceled (the OMS turns an unrequested
    one into EXPIRED); Inactive -> reject. Fills are emitted on the commission report (exec_id + fee);
    reconciliation picks up any fill whose report never arrived.
  * Error 100 (message rate exceeded) -> RateLimited on the next call.
This adapter has been checked against a fake `IB` object in the tests, not against a live TWS session:
the first paper session is the real test (see the README's M3 runbook).
"""

from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal
from types import SimpleNamespace

from ..data.universe import Universe
from . import base as b

PAPER_PORTS = {7497, 4002}  # TWS paper, IB Gateway paper
LIVE_PORTS = {7496, 4001}
UTC = dt.timezone.utc


def _api():
    import ib_async  # optional dependency

    return SimpleNamespace(IB=ib_async.IB, Stock=ib_async.Stock, Crypto=ib_async.Crypto, Order=ib_async.Order,
                           ExecutionFilter=ib_async.ExecutionFilter)


def _num(x) -> Decimal | None:
    if x is None:
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or f <= 0:
        return None
    return Decimal(str(x))


class IBAdapter:
    name = "ib"

    def __init__(self, universe: Universe, account: str, host: str = "127.0.0.1", port: int = 7497,
                 client_id: int = 17, contracts: dict | None = None, market_data_type: int = 3,
                 timeout: float = 10.0, ib=None, api=None) -> None:
        self.universe = universe
        self.account_id = account
        self.host, self.port, self.client_id = host, int(port), int(client_id)
        self.market_data_type = int(market_data_type)
        self.timeout = timeout
        self.api = api
        self.ib = ib
        self.contracts_cfg = dict(contracts or {})
        self._events: list[b.BrokerEvent] = []
        self._trades: dict[str, object] = {}  # client_order_id -> Trade
        self._acked: set[str] = set()
        self._errors: dict[int, str] = {}  # orderId -> last error text
        self._rate_limited = False
        self._tickers: dict[str, object] = {}
        self._wired = False

    @classmethod
    def from_config(cls, d: dict, universe: Universe) -> "IBAdapter":
        if not d.get("account"):
            raise b.NotPaperAccount("[ib] account is empty: set your DU... paper account id in your untracked paper config")
        return cls(universe, d["account"], d.get("host", "127.0.0.1"), int(d.get("port", 7497)), int(d.get("client_id", 17)),
                   d.get("contracts", {}), int(d.get("market_data_type", 3)), float(d.get("timeout", 10)))

    # -- connection and the paper-only guard ----------------------------------------------------
    def connect(self) -> None:
        if self.port in LIVE_PORTS or self.port not in PAPER_PORTS:
            raise b.NotPaperAccount(f"port {self.port} is not a paper port {sorted(PAPER_PORTS)}: refusing to connect")
        if not str(self.account_id).startswith("DU"):
            raise b.NotPaperAccount(f"account {self.account_id!r} is not a paper account (paper ids start with DU)")
        if self.api is None:
            self.api = _api()
        if self.ib is None:
            self.ib = self.api.IB()
        try:
            self.ib.connect(self.host, self.port, clientId=self.client_id, timeout=self.timeout)
        except Exception as e:  # connection refused, timeout: TWS not running
            raise b.Disconnected(f"IB connect failed: {e}") from e
        accounts = list(self.ib.managedAccounts())
        if not accounts or any(not a.startswith("DU") for a in accounts) or self.account_id not in accounts:
            self.ib.disconnect()
            raise b.NotPaperAccount(f"session manages {accounts}: only paper accounts (DU...) including "
                                    f"{self.account_id} are allowed")
        self.ib.reqMarketDataType(self.market_data_type)
        if not self._wired:
            self.ib.orderStatusEvent += self._on_status
            self.ib.commissionReportEvent += self._on_commission
            self.ib.errorEvent += self._on_error
            self._wired = True
        for t in list(self.ib.trades()) + list(self.ib.reqCompletedOrders(True)):
            ref = getattr(t.order, "orderRef", "") or ""
            if ref:
                self._trades.setdefault(ref, t)

    def is_connected(self) -> bool:
        return self.ib is not None and bool(self.ib.isConnected())

    def close(self) -> None:
        if self.ib is not None:
            self.ib.disconnect()

    def _require(self) -> None:
        if not self.is_connected():
            raise b.Disconnected("IB not connected")
        if self._rate_limited:
            self._rate_limited = False
            raise b.RateLimited(1.0, "IB error 100: message rate exceeded")

    # -- contracts and orders -------------------------------------------------------------------
    def contract(self, symbol: str):
        inst = self.universe.get(symbol)
        c = self.contracts_cfg.get(symbol, {})
        sec = c.get("sec_type", "CRYPTO" if inst.asset_class == "crypto" else "STK")
        if sec == "CRYPTO":
            return self.api.Crypto(c.get("symbol", symbol), c.get("exchange", "PAXOS"), c.get("currency", inst.currency))
        return self.api.Stock(c.get("symbol", symbol), c.get("exchange", "SMART"), c.get("currency", inst.currency))

    def ib_order(self, order: b.BrokerOrder):
        o = self.api.Order()
        o.action = order.side
        o.totalQuantity = float(order.qty)
        o.orderRef = order.client_order_id
        o.account = self.account_id
        o.transmit = True
        if order.order_type == "MARKET_ON_OPEN":
            o.orderType, o.tif = "MKT", "OPG"
        elif order.order_type == "MARKET_ON_CLOSE":
            o.orderType, o.tif = "MOC", "DAY"
        elif order.order_type in ("LIMIT", "MARKETABLE_LIMIT"):
            if order.limit is None:
                raise b.BrokerError("limit order without a limit price")
            o.orderType, o.lmtPrice = "LMT", float(order.limit)
            o.tif = order.tif if order.tif in ("DAY", "GTC", "IOC") else "DAY"
        else:
            raise b.BrokerError(f"unsupported order type {order.order_type}")
        if order.broker_order_id:
            o.orderId = int(order.broker_order_id)  # same IB order id: a resend is the same order
        return o

    def place(self, order: b.BrokerOrder) -> str | None:
        self._require()
        known = self._trades.get(order.client_order_id)
        if known is not None and order.broker_order_id is None:
            return str(known.order.orderId)  # already at IB under this client id
        trade = self.ib.placeOrder(self.contract(order.symbol), self.ib_order(order))
        self._trades[order.client_order_id] = trade
        return str(trade.order.orderId)

    def cancel(self, client_order_id: str) -> None:
        self._require()
        t = self._trades.get(client_order_id)
        if t is None:
            self._events.append(b.BrokerEvent(b.CANCEL_REJECT, client_order_id, reason="unknown to IB"))
            return
        self.ib.cancelOrder(t.order)

    def replace(self, client_order_id: str, qty: Decimal, limit: Decimal | None) -> None:
        self._require()
        t = self._trades.get(client_order_id)
        if t is None:
            self._events.append(b.BrokerEvent(b.REPLACE_REJECT, client_order_id, reason="unknown to IB"))
            return
        t.order.totalQuantity = float(qty)
        if limit is not None:
            t.order.lmtPrice = float(limit)
        self.ib.placeOrder(t.contract, t.order)
        self._events.append(b.BrokerEvent(b.REPLACED, client_order_id, str(t.order.orderId), qty=qty, limit=limit,
                                          ts=dt.datetime.now(UTC)))

    # -- events ---------------------------------------------------------------------------------
    def _on_status(self, trade) -> None:
        coid = getattr(trade.order, "orderRef", "") or ""
        if not coid:
            return
        self._trades.setdefault(coid, trade)
        st = trade.orderStatus.status
        boid = str(trade.order.orderId)
        now = dt.datetime.now(UTC)
        if st in ("PreSubmitted", "Submitted") and coid not in self._acked:
            self._acked.add(coid)
            self._events.append(b.BrokerEvent(b.ACK, coid, boid, ts=now))
        elif st in ("Cancelled", "ApiCancelled"):
            self._events.append(b.BrokerEvent(b.CANCELED, coid, boid, ts=now, reason=self._errors.get(trade.order.orderId)))
        elif st == "Inactive":
            self._events.append(b.BrokerEvent(b.REJECT, coid, boid, ts=now,
                                              reason=self._errors.get(trade.order.orderId, "IB: order inactive")))

    def _on_commission(self, trade, fill, report) -> None:
        coid = getattr(trade.order, "orderRef", "") or ""
        if coid:
            self._events.append(self._fill_event(coid, fill, report))

    def _fill_event(self, coid: str, fill, report=None) -> b.BrokerEvent:
        ex = fill.execution
        rep = report if report is not None else getattr(fill, "commissionReport", None)
        fee = Decimal(str(rep.commission)) if rep is not None and _num(rep.commission) is not None else Decimal(0)
        ts = getattr(fill, "time", None) or dt.datetime.now(UTC)
        return b.BrokerEvent(b.FILL, coid, str(ex.orderId), exec_id=ex.execId, qty=Decimal(str(ex.shares)),
                             px=Decimal(str(ex.price)), fee=fee, ts=ts)

    def _on_error(self, req_id, code, msg, contract=None) -> None:
        if code == 100:
            self._rate_limited = True
        if req_id and req_id > 0:
            self._errors[req_id] = f"IB {code}: {msg}"

    def poll(self) -> list[b.BrokerEvent]:
        if not self.is_connected():
            raise b.Disconnected("IB not connected")
        self.ib.sleep(0)  # let ib_async process incoming messages
        out, self._events = self._events, []
        return out

    # -- queries for reconciliation --------------------------------------------------------------
    def order_status(self, client_order_id: str) -> b.OrderStatus | None:
        self._require()
        t = self._trades.get(client_order_id)
        if t is None:
            for cand in list(self.ib.trades()) + list(self.ib.reqCompletedOrders(True)):
                if getattr(cand.order, "orderRef", "") == client_order_id:
                    t = self._trades[client_order_id] = cand
                    break
        if t is None:
            return None
        st = t.orderStatus.status
        status = {"Filled": "filled", "Cancelled": "canceled", "ApiCancelled": "canceled",
                  "Inactive": "rejected"}.get(st, "open")
        return b.OrderStatus(client_order_id, str(t.order.orderId), status, Decimal(str(t.order.totalQuantity)),
                             Decimal(str(t.orderStatus.filled or 0)))

    def executions(self, since: dt.datetime | None) -> list[b.Execution]:
        self._require()
        flt = self.api.ExecutionFilter()
        if since is not None:
            flt.time = since.astimezone(UTC).strftime("%Y%m%d-%H:%M:%S")
        out = []
        for f in self.ib.reqExecutions(flt):
            ref = getattr(f.execution, "orderRef", "") or ""
            if not ref:
                continue
            ev = self._fill_event(ref, f)
            side = "BUY" if f.execution.side in ("BOT", "BUY") else "SELL"
            out.append(b.Execution(ev.exec_id, ref, self._symbol(f.contract), side, ev.qty, ev.px, ev.fee, ev.ts))
        return out

    def _symbol(self, contract) -> str:
        for sym, c in self.contracts_cfg.items():
            if c.get("symbol", sym) == contract.symbol:
                return sym
        return contract.symbol

    def account(self) -> b.Account:
        self._require()
        positions = {}
        for p in self.ib.positions(self.account_id):
            q = Decimal(str(p.position))
            if q != 0:
                positions[self._symbol(p.contract)] = q
        cash = nav = None
        ccy = self.universe.currency
        for v in self.ib.accountSummary(self.account_id):
            if v.tag == "TotalCashValue":
                cash, ccy = Decimal(str(v.value)), v.currency or ccy
            elif v.tag == "NetLiquidation":
                nav = Decimal(str(v.value))
        if cash is None:
            raise b.BrokerError("IB account summary has no TotalCashValue")
        return b.Account(cash, dict(sorted(positions.items())), ccy, nav)

    def quote(self, symbol: str) -> b.Quote | None:
        if not self.is_connected():
            return None
        t = self._tickers.get(symbol)
        if t is None:
            t = self._tickers[symbol] = self.ib.reqMktData(self.contract(symbol), "", False, False)
            return None
        ts = getattr(t, "time", None)
        if ts is None:
            return None
        bid, ask, last = _num(t.bid), _num(t.ask), _num(t.last)
        if bid is None and ask is None and last is None:
            return None
        return b.Quote(symbol, bid, ask, last, ts)

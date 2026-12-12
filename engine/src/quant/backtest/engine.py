"""Event-driven backtest engine.

Per session d, in strict (ts, priority, seq) order:
  SESSION_OPEN  dividends then splits going ex on d; fill pending market-on-open orders at d's open
  BAR           each instrument's bar for d becomes visible (PointInTimeView) and feeds the strategy
  SESSION_CLOSE fill pending market-on-close orders (next_close mode), accrue borrow/interest,
                mark to market, then decide: forecasts → sizing → buffer → orders for d+1

A signal computed on d's close therefore executes no earlier than the next session.
Nothing here reads the wall clock, the network or an unseeded RNG.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from ..core.clock import SimClock
from ..core.context import Context
from ..core.events import Event, EventQueue, Priority
from ..core.hashing import hash_obj, short_id, uuid_from
from ..core.money import ZERO, dec_str
from ..core.pit import PointInTimeView
from ..data.bars import Bar, MarketData
from ..data.calendars import get_calendar
from ..data.universe import Universe
from ..execution.simbroker import Fill, Order, SimBroker
from ..portfolio.sizing import SizingConfig, average_position, buffer_bounds, buffered_target, gross_scale
from ..strategies.base import Strategy
from .config import RunConfig

ADV_WINDOW = 20


@dataclass
class BacktestResult:
    equity: list[dict] = field(default_factory=list)
    decisions: list[dict] = field(default_factory=list)
    fills: list[Fill] = field(default_factory=list)
    expired_orders: int = 0
    cost_totals: dict[str, Decimal] = field(default_factory=dict)
    data_issues: list[str] = field(default_factory=list)


class BacktestEngine:
    def __init__(self, data: MarketData, universe: Universe, strategy: Strategy, sizing: SizingConfig,
                 broker: SimBroker, run: RunConfig) -> None:
        self.data = data
        self.universe = universe
        self.strategy = strategy
        self.sizing = sizing
        self.broker = broker
        self.run_cfg = run
        self.calendar = get_calendar(data.calendar_name)
        sessions = [s for s in data.sessions() if run.end is None or s <= run.end]
        if not sessions:
            raise ValueError("no sessions to run")
        self.sessions = sessions
        self.clock = SimClock(self.calendar.open_utc(sessions[0]) - dt.timedelta(seconds=1))
        self.view = PointInTimeView(data, self.clock)
        self.last_close: dict[str, Decimal] = {}
        self._prev_session: dt.date | None = None
        self._prev_totals = dict(broker.totals)
        self._day_traded = ZERO
        self.result = BacktestResult(data_issues=list(data.issues))

    # ------------------------------------------------------------------------------------------
    def _build_queue(self) -> EventQueue:
        q = EventQueue()
        for s in self.sessions:
            q.push(Event(self.calendar.open_utc(s), Priority.SESSION_OPEN, "open", s))
            close_ts = self.calendar.close_utc(s)
            for sym in self.data.symbols:
                bar = self.data.by_session[sym].get(s)
                if bar is not None:
                    q.push(Event(bar.ts, Priority.BAR, "bar", s, bar))
            q.push(Event(close_ts, Priority.SESSION_CLOSE, "close", s))
        return q

    def _bars_today(self, s: dt.date) -> dict[str, Bar]:
        out = {}
        for sym in self.data.symbols:
            b = self.data.by_session[sym].get(s)
            if b is not None:
                out[sym] = b
        return out

    def run(self) -> BacktestResult:
        q = self._build_queue()
        last = self.sessions[-1]
        while len(q):
            ev = q.pop()
            self.clock.advance_to(ev.ts)
            if ev.kind == "open":
                self._on_open(ev)
            elif ev.kind == "bar":
                bar: Bar = ev.payload
                self.strategy.on_bar(bar)
                self.last_close[bar.symbol] = bar.close
            elif ev.kind == "close":
                self._on_close(ev, is_last=ev.session == last)
        self.result.fills = list(self.broker.fills)
        self.result.expired_orders = len(self.broker.expired)
        self.result.cost_totals = dict(self.broker.totals)
        return self.result

    # ------------------------------------------------------------------------------------------
    def _on_open(self, ev: Event) -> None:
        today = self._bars_today(ev.session)
        if self.broker.tds_receivable:
            self.broker.refund_tds(ev.session)
        for sym, bar in today.items():
            if bar.dividend:
                self.broker.apply_dividend(sym, bar.dividend)  # per pre-split share, so before the split
            if bar.split != 1:
                self.broker.apply_split(sym, bar.split)
        if self.run_cfg.fill == "next_open":
            fills = self.broker.fill_pending("MARKET_ON_OPEN", ev.session, today, ev.ts)
            self._day_traded += sum((f.qty * f.px for f in fills), ZERO)

    def _on_close(self, ev: Event, is_last: bool) -> None:
        s = ev.session
        if self.run_cfg.fill == "next_close":
            fills = self.broker.fill_pending("MARKET_ON_CLOSE", s, self._bars_today(s), ev.ts)
            self._day_traded += sum((f.qty * f.px for f in fills), ZERO)
        days = (s - self._prev_session).days if self._prev_session else 0
        self._prev_session = s
        if self.broker.positions or self.broker.cash < 0:
            self.broker.accrue(self.last_close, days)
        nav = self.broker.nav(self.last_close)

        if s >= self.run_cfg.start:
            self._record_equity(s, nav)
            if nav <= 0:
                raise RuntimeError(f"NAV non-positive on {s}: the account is wiped out")
            if not is_last:
                self._decide(ev, nav)
        self._day_traded = ZERO
        self._prev_totals = dict(self.broker.totals)

    def _record_equity(self, s: dt.date, nav: Decimal) -> None:
        net = sum((q * self.last_close[sym] for sym, q in self.broker.positions.items()), ZERO)
        day_costs = {k: self.broker.totals[k] - self._prev_totals.get(k, ZERO) for k in self.broker.totals}
        bench = None
        if self.run_cfg.benchmark:
            b = self.view.latest(self.run_cfg.benchmark)
            bench = b.tr if b is not None else None
        self.result.equity.append({
            "session": s.isoformat(),
            "nav": nav,
            "cash": self.broker.cash,
            "gross": self.broker.gross_exposure(self.last_close),
            "net": net,
            "traded": self._day_traded,
            "trade_costs": day_costs["commission"] + day_costs["spread"] + day_costs["impact"] + day_costs["reg_fee"],
            "holding_costs": day_costs["borrow"] + day_costs["interest"],
            "dividends": day_costs["dividends"],
            "positions": len(self.broker.positions),
            "bench_tr": bench,
        })

    def _decide(self, ev: Event, nav: Decimal) -> None:
        s = ev.session
        ctx = Context("backtest", self.view, s, nav, dict(self.broker.positions))
        forecasts = self.strategy.forecasts(ctx)
        sid = self.strategy.strategy_id

        latest = []
        for sym in self.data.symbols:
            b = self.view.latest(sym)
            if b is not None:
                latest.append((sym, b.ts, dec_str(b.close)))
        inputs_digest = hash_obj(latest)
        decision_id = uuid_from(sid, ev.ts.isoformat(), inputs_digest)

        cfg = self.sizing
        # Size on deployable capital: a tax receivable (Indian crypto TDS) is equity but not tradeable.
        navf = float(nav - self.broker.receivable) if self.broker.tds_receivable else float(nav)
        n_active = len(forecasts)
        weight = 1.0 / n_active if n_active else 0.0
        idm = min(cfg.idm, cfg.idm_cap)

        sized = {}
        for sym in sorted(forecasts):
            fc = forecasts[sym]
            inst = self.universe.get(sym)
            price = float(self.last_close[sym])
            mult = float(inst.multiplier)
            sigma = max(fc.sigma_ann, cfg.vol_floor_ann)
            avg = average_position(navf, cfg.vol_target, weight, idm, sigma, price, mult)
            f = fc.value if cfg.allow_short else max(fc.value, 0.0)
            sized[sym] = (fc, price * mult, sigma, avg, (f / 10.0) * avg)

        scale = gross_scale([abs(v[4]) * v[1] for v in sized.values()], navf, cfg.max_gross_leverage)

        record = {"decision_id": decision_id, "ts": ev.ts, "session": s, "mode": "backtest", "strategy_id": sid,
                  "inputs_digest": inputs_digest, "nav": nav, "gross_scale": scale, "instruments": {}}
        seq = 0
        quote_volume = self.universe.volume_unit == "quote"
        for sym, (fc, unit_value, sigma, avg, ideal) in sized.items():
            avg *= scale
            ideal *= scale
            inst = self.universe.get(sym)
            lot = inst.lot_size
            lotf = float(lot)
            held_dec = self.broker.positions.get(sym, ZERO)
            held_lots = int((held_dec / lot).to_integral_value())
            fresh = self.data.by_session[sym].get(s) is not None  # only trade on fresh data
            # buffer and rounding work in lots, so fractional crypto sizes and whole ETF shares share one code path
            lo, hi = buffer_bounds(ideal / lotf, avg / lotf, cfg.buffer_frac)
            target = Decimal(buffered_target(held_lots, ideal / lotf, avg / lotf, cfg.buffer_frac)) * lot if fresh else held_dec
            qty = target - held_dec
            record["instruments"][sym] = {
                "forecast": fc.value, "sigma_ann": sigma, "features": dict(fc.features), "avg_position": avg,
                "ideal": ideal, "buffer_lo": lo, "buffer_hi": hi, "held": held_dec, "target": target,
                "order_qty": qty, "fresh": fresh,
            }
            if qty != 0:
                hist = self.view.history(sym, ADV_WINDOW)
                adv = 0.0
                if hist:
                    tot = 0.0
                    for b in hist:
                        # Yahoo crypto volume is in quote currency: convert to units traded
                        tot += float(b.volume) / float(b.close) if quote_volume else float(b.volume)
                    adv = tot / len(hist)
                order_type = "MARKET_ON_OPEN" if self.run_cfg.fill == "next_open" else "MARKET_ON_CLOSE"
                self.broker.submit(Order(
                    client_order_id=short_id(sid, decision_id, sym, str(seq)), decision_id=decision_id, strategy_id=sid,
                    symbol=sym, side="BUY" if qty > 0 else "SELL", qty=abs(qty), order_type=order_type,
                    sigma_daily=fc.sigma_daily, adv=adv, half_spread_bps=inst.half_spread_bps,
                    created_ts=ev.ts, fees=inst.fees,
                ))
                seq += 1
        self.result.decisions.append(record)

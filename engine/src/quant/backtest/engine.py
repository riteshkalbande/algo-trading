"""Event-driven backtest engine.

Per session d, in strict (ts, priority, seq) order:
  SESSION_OPEN  dividends then splits going ex on d; fill pending market-on-open orders at d's open
  BAR           each instrument's bar for d becomes visible (PointInTimeView) and feeds the strategy
  SESSION_CLOSE fill pending market-on-close orders (next_close mode), accrue borrow/interest,
                mark to market, evaluate circuit breakers, then decide:
                forecasts → sizing → portfolio vol control → buffer → risk constraints → pre-trade gate → orders for d+1

A signal computed on d's close therefore executes no earlier than the next session.
Nothing here reads the wall clock, the network or an unseeded RNG.

With `risk.enabled = false` the M2 steps (breakers, vol control, constraints, gate) are skipped and
the run is byte-identical to Milestone 1 (tests/golden/synthetic_trend_m1.sha256).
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
from ..portfolio.allocator import PortfolioConfig, allocate, vol_control_scale
from ..portfolio.covariance import CorrelationModel, portfolio_vol, stressed_correlation
from ..portfolio.sizing import SizingConfig, average_position, buffer_bounds, buffered_target, gross_scale
from ..risk.breakers import BreakerStatus, CircuitBreakers
from ..risk.constrain import TargetInput, constrain_targets
from ..risk.gate import AccountState, MarketSnapshot, OrderRequest, PreTradeGate, is_risk_reducing
from ..risk.limits import RiskLimits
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
    risk: dict | None = None  # M2 risk summary (None when the risk engine is disabled)


class BacktestEngine:
    def __init__(self, data: MarketData, universe: Universe, strategy: Strategy, sizing: SizingConfig,
                 broker: SimBroker, run: RunConfig, risk: RiskLimits | None = None,
                 portfolio: PortfolioConfig | None = None) -> None:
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
        self.risk = risk if risk is not None and risk.enabled else None
        self.portfolio = portfolio or PortfolioConfig()
        self.breaker_status: BreakerStatus | None = None
        if self.risk is not None:
            pc = self.portfolio
            self.breakers = CircuitBreakers(self.risk)
            self.corr = CorrelationModel(pc.corr_window, pc.corr_min_obs, pc.corr_refresh)
            self.gate = PreTradeGate(self.risk, universe.symbols, {i.symbol: i.sector for i in universe.instruments},
                                     {i.symbol: i.lot_size for i in universe.instruments})
            self.risk_stats = {"vol_scaled_sessions": 0, "min_vol_scale": 1.0, "constraint_binds": {}, "gate_rejections": 0,
                               "kelly_capped": False}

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
                if self.risk is not None:
                    self.corr.on_bar(bar)
            elif ev.kind == "close":
                self._on_close(ev, is_last=ev.session == last)
        self.result.fills = list(self.broker.fills)
        self.result.expired_orders = len(self.broker.expired)
        self.result.cost_totals = dict(self.broker.totals)
        if self.risk is not None:
            st = self.risk_stats
            self.result.risk = {
                "breakers": self.breakers.summary(),
                "gate": dict(sorted(self.gate.counts.items())),
                "gate_rejections": st["gate_rejections"],
                "constraint_binds": dict(sorted(st["constraint_binds"].items())),
                "vol_scaled_sessions": st["vol_scaled_sessions"],
                "min_vol_scale": st["min_vol_scale"],
                "kelly_capped": st["kelly_capped"],
            }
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
        if self.risk is not None:
            self.corr.end_session(s)

        if s >= self.run_cfg.start:
            if self.risk is not None:
                self.breaker_status = self.breakers.on_close(s, float(nav))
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
        if self.risk is not None:
            self.result.equity[-1]["breaker"] = self.breaker_status.state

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
        tau = cfg.vol_target
        if self.risk is not None:
            alloc = allocate(self.portfolio, cfg.vol_target, [sid])[sid]
            tau = alloc.vol_target
            if alloc.binding == "kelly":
                self.risk_stats["kelly_capped"] = True

        sized = {}
        for sym in sorted(forecasts):
            fc = forecasts[sym]
            inst = self.universe.get(sym)
            price = float(self.last_close[sym])
            mult = float(inst.multiplier)
            sigma = max(fc.sigma_ann, cfg.vol_floor_ann)
            avg = average_position(navf, tau, weight, idm, sigma, price, mult)
            f = fc.value if cfg.allow_short else max(fc.value, 0.0)
            sized[sym] = (fc, price * mult, sigma, avg, (f / 10.0) * avg)

        scale = gross_scale([abs(v[4]) * v[1] for v in sized.values()], navf, cfg.max_gross_leverage)
        if self.risk is not None:
            self._decide_with_risk(ev, nav, navf, decision_id, inputs_digest, sized, scale)
            return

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

    # -- M2: risk-engine path -------------------------------------------------------------------
    def _adv(self, sym: str) -> float:
        hist = self.view.history(sym, ADV_WINDOW)
        if not hist:
            return 0.0
        quote_volume = self.universe.volume_unit == "quote"
        tot = 0.0
        for b in hist:
            tot += float(b.volume) / float(b.close) if quote_volume else float(b.volume)
        return tot / len(hist)

    def _decide_with_risk(self, ev: Event, nav: Decimal, navf: float, decision_id: str, inputs_digest: str,
                          sized: dict, scale: float) -> None:
        s = ev.session
        cfg = self.sizing
        lim = self.risk
        pc = self.portfolio
        sid = self.strategy.strategy_id
        status = self.breaker_status
        syms = sorted(sized)

        # Layer 3: portfolio vol control on the (gross-scaled) ideal book
        tau = cfg.vol_target
        vol_scale, sigma_p, sigma_stress, lw = 1.0, None, None, None
        if pc.vol_control and syms and navf > 0:
            est = self.corr.estimate(syms)
            if est is not None:
                w = [sized[x][4] * scale * sized[x][1] / navf for x in syms]
                sig = [sized[x][2] for x in syms]
                sigma_p = portfolio_vol(w, sig, est.matrix)
                sigma_stress = portfolio_vol(w, sig, stressed_correlation(est.matrix, w, pc.stress_blend))
                vol_scale = vol_control_scale(sigma_p, sigma_stress, tau, pc)
                lw = {"delta": est.delta, "rbar": est.rbar, "n_obs": est.n_obs}
        if vol_scale < 1.0:
            self.risk_stats["vol_scaled_sessions"] += 1
            self.risk_stats["min_vol_scale"] = min(self.risk_stats["min_vol_scale"], vol_scale)
        scale *= vol_scale

        record = {"decision_id": decision_id, "ts": ev.ts, "session": s, "mode": "backtest", "strategy_id": sid,
                  "inputs_digest": inputs_digest, "nav": nav, "gross_scale": scale, "instruments": {},
                  "risk": {"breaker": status.to_dict(), "vol_scale": vol_scale, "sigma_p": sigma_p,
                           "sigma_p_stress": sigma_stress, "correlation": lw}}

        items: list[TargetInput] = []
        snaps: dict[str, MarketSnapshot] = {}
        rows = {}
        for sym in syms:
            fc, unit_value, sigma, avg, ideal = sized[sym]
            avg *= scale
            ideal *= scale
            inst = self.universe.get(sym)
            lot = inst.lot_size
            lotf = float(lot)
            held_dec = self.broker.positions.get(sym, ZERO)
            held_lots = int((held_dec / lot).to_integral_value())
            bar = self.data.by_session[sym].get(s)
            fresh = bar is not None
            lo, hi = buffer_bounds(ideal / lotf, avg / lotf, cfg.buffer_frac)
            proposed = Decimal(buffered_target(held_lots, ideal / lotf, avg / lotf, cfg.buffer_frac)) * lot if fresh else held_dec
            adv = self._adv(sym)
            price = float(self.last_close[sym])
            items.append(TargetInput(sym, held_dec, proposed, lot, price, fc.sigma_daily, abs(avg), adv, inst.sector, fresh))
            latest = self.view.latest(sym)
            snaps[sym] = MarketSnapshot(as_of=latest.ts, price=self.last_close[sym], sigma_daily=fc.sigma_daily, adv=adv,
                                        avg_position=abs(avg))
            rows[sym] = {"forecast": fc.value, "sigma_ann": sigma, "features": dict(fc.features), "avg_position": avg,
                         "ideal": ideal, "buffer_lo": lo, "buffer_hi": hi, "held": held_dec, "proposed": proposed,
                         "fresh": fresh}
        # positions without a forecast today can only be held or reduced
        for sym in sorted(self.broker.positions):
            if sym in sized:
                continue
            held_dec = self.broker.positions[sym]
            inst = self.universe.get(sym)
            price = float(self.last_close[sym])
            items.append(TargetInput(sym, held_dec, held_dec, inst.lot_size, price, 0.0, 0.0, 0.0, inst.sector, False))
            latest = self.view.latest(sym)
            snaps[sym] = MarketSnapshot(as_of=latest.ts, price=self.last_close[sym], sigma_daily=0.0, adv=0.0, avg_position=0.0)
            rows[sym] = {"forecast": None, "held": held_dec, "proposed": held_dec, "fresh": False}

        con = constrain_targets(items, navf, lim, status.state)
        binds = self.risk_stats["constraint_binds"]
        for sym, why in con.bound.items():
            for wy in why:
                binds[wy] = binds.get(wy, 0) + 1

        # orders: risk-reducing first, then by symbol; paced at the gate's per-minute rate like an OMS would
        order_type = "MARKET_ON_OPEN" if self.run_cfg.fill == "next_open" else "MARKET_ON_CLOSE"
        planned = []
        for it in items:
            qty = con.targets[it.symbol] - it.held
            rows[it.symbol].update({"target": con.targets[it.symbol], "order_qty": qty,
                                    "constraints": con.bound.get(it.symbol, [])})
            if qty != 0:
                planned.append((0 if is_risk_reducing(it.held, con.targets[it.symbol]) else 1, it.symbol, qty))
        planned.sort()
        requests = []
        for k, (_, sym, qty) in enumerate(planned):
            ts = ev.ts + dt.timedelta(seconds=60 * (k // lim.max_orders_per_min))
            requests.append(OrderRequest(short_id(sid, decision_id, sym, str(k)), sid, sym, "BUY" if qty > 0 else "SELL", abs(qty), ts))
        # After the close, a fresh bar is the newest market data there is until the next session, so its data is
        # current when the paced order reaches the gate; a symbol with no bar today keeps its old timestamp (stale).
        sent_at = {r.symbol: r.ts for r in requests}
        gate_snaps = {}
        for sym, sn in snaps.items():
            if rows[sym]["fresh"]:
                sn = MarketSnapshot(sent_at.get(sym, ev.ts), sn.price, sn.sigma_daily, sn.adv, sn.avg_position)
            gate_snaps[sym] = sn
        verdicts = self.gate.check_batch(requests, AccountState(nav - self.broker.receivable, dict(self.broker.positions), status.state),
                                         gate_snaps)
        rejected = []
        for req, v in zip(requests, verdicts):
            if not v.accepted:
                rejected.append({"symbol": req.symbol, "action": v.action, "reasons": list(v.reasons)})
                self.risk_stats["gate_rejections"] += 1
                rows[req.symbol]["order_qty"] = ZERO
                rows[req.symbol]["target"] = rows[req.symbol]["held"]
                continue
            fc = sized.get(req.symbol)
            inst = self.universe.get(req.symbol)
            self.broker.submit(Order(
                client_order_id=req.client_order_id, decision_id=decision_id, strategy_id=sid, symbol=req.symbol,
                side=req.side, qty=req.qty, order_type=order_type, sigma_daily=fc[0].sigma_daily if fc else 0.0,
                adv=snaps[req.symbol].adv, half_spread_bps=inst.half_spread_bps, created_ts=ev.ts, fees=inst.fees,
            ))
        record["risk"]["gate_rejected"] = rejected
        record["instruments"] = rows
        self.result.decisions.append(record)

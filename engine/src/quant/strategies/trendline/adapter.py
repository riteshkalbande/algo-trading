"""Connects TrendlineBreakRetestStrategy to the backtest engine (and so to the paper runner, which replays it).

* Geometry runs on dividend-adjusted OHLC built from the causal total-return index (signals use `tr`), scaled so the
  first bar equals its raw price: without dividends or splits it *is* the raw series. Stops and targets are converted
  back to raw prices with the current bar's factor for sizing.
* Entries are sized by the pre-trade sizer `quant.risk.stop_sizing.size_by_stop` (1.5 % of NAV at risk to the stop,
  2 % ceiling) and handed to the engine as exact quantities (`Forecast.target_qty`, the weight-mode path).
* The engine fills market-on-open / market-on-close only. A stop, target or trailing-line close seen at a bar's close
  is therefore exited at the next fill; `ExitEvent.fill_hint` records where a resting order would have filled.
"""

from __future__ import annotations

from decimal import Decimal

from ...core.context import Context
from ...data.bars import Bar
from ...data.universe import Universe
from ...risk.stop_sizing import size_by_stop
from ..base import Forecast, Strategy
from .bars import OHLC
from .strategy import ExitEvent, SignalEvent, SkipEvent, TrendlineBreakRetestStrategy, TrendlineConfig


class TrendlineEngineStrategy(Strategy):
    strategy_id = "T_trendline"

    def __init__(self, cfg: TrendlineConfig, universe: Universe, allow_short: bool, fill: str) -> None:
        self.cfg, self.universe = cfg, universe
        fill_at = "open" if fill == "next_open" else "close"
        self._s = {i.symbol: TrendlineBreakRetestStrategy(cfg, i.symbol, float(i.tick_size), allow_short, fill_at)
                   for i in universe.instruments}
        self._base: dict[str, float] = {}  # raw close / tr at the first bar
        self._raw_per_adj: dict[str, float] = {}
        self._events: dict[str, list] = {}
        self._session: dict = {}
        self.log: list = []  # every event, for reports and tests

    def on_bar(self, bar: Bar) -> None:
        st = self._s.get(bar.symbol)
        if st is None:
            return
        close = float(bar.close)
        if bar.symbol not in self._base:
            self._base[bar.symbol] = close / bar.tr
        f = bar.tr * self._base[bar.symbol] / close  # adjusted / raw
        ohlc = OHLC(bar.ts, float(bar.open) * f, float(bar.high) * f, float(bar.low) * f, close * f,
                    float(bar.volume), bar.session)
        self._raw_per_adj[bar.symbol] = 1.0 / f
        evs = st.on_bar(ohlc)
        self._events[bar.symbol] = evs
        self._session[bar.symbol] = bar.session
        self.log += evs

    def forecasts(self, ctx: Context) -> dict[str, Forecast]:
        out: dict[str, Forecast] = {}
        listed = set(ctx.view.symbols)
        for sym in sorted(self._s):
            if sym not in listed or ctx.view.latest(sym) is None:  # no data yet (e.g. a later listing in a short run)
                continue
            st = self._s[sym]
            held = float(ctx.positions.get(sym, 0))
            fresh = self._session.get(sym) == ctx.session
            feats: dict[str, float] = {"tl.lines": float(len(st.registry))}
            hold = Forecast(sym, 0.0, 0.0, 0.0, feats, target_weight=0.0, hold=True, target_qty=held)
            if not fresh:
                out[sym] = hold
                continue
            if st.position is not None and held == 0 and st.position.entry_index < st.i:
                st.force_flat()  # the entry never filled (e.g. an expired order): the strategy is flat too
                feats["tl.force_flat"] = 1.0
            k = self._raw_per_adj[sym]
            target, act = held, False
            for e in self._events.get(sym, []):
                if isinstance(e, ExitEvent):
                    target, act = 0.0, True
                    feats["tl.exit"] = {"STOP": 1.0, "TAKE_PROFIT": 2.0, "TRAIL_CLOSE": 3.0}.get(e.reason, 4.0)
            sig = st.pending
            if isinstance(sig, SignalEvent) and sig.index == st.i:
                inst = self.universe.get(sym)
                size = size_by_stop(ctx.nav, Decimal(str(sig.entry_ref * k)), Decimal(str(sig.stop * k)),
                                    self.cfg.risk_pct, inst.multiplier, inst.lot_size, self.cfg.max_risk_pct,
                                    max_notional_frac=self.cfg.max_notional_frac)
                feats.update({"tl.side": float(sig.side), "tl.entry_ref": sig.entry_ref * k, "tl.stop": sig.stop * k})
                if sig.take_profit is not None:
                    feats["tl.take_profit"] = sig.take_profit * k
                    feats["tl.reward_risk"] = float(sig.reward_risk)
                if size.accepted:
                    target, act = sig.side * float(size.qty), True
                    feats["tl.risk_pct"] = float(size.risk_pct)
                else:
                    st.cancel_pending()
                    feats["tl.rejected"] = 1.0
                    self.log.append(SkipEvent(sym, st.i, sig.ts, sig.line_id, size.reason or "sizing rejected"))
            if not act:
                out[sym] = hold
                continue
            value = 10.0 if target > 0 else -10.0 if target < 0 else 0.0
            out[sym] = Forecast(sym, value, 0.0, 0.0, feats, target_weight=0.0, hold=False, target_qty=target)
        return out

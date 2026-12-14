"""TrendlineBreakRetestStrategy: multi-timeframe trendlines + break/retest entries (research/hypotheses/
T_trendline_break_retest.md, written before any backtest).

Pure and deterministic: it sees one symbol's bars, one at a time at their close, and returns events. It never sizes in
cash, touches a broker or reads a clock; `adapter.py` connects it to the backtest engine and the paper runner.

Per execution bar, in this order:
  1. a pending entry fills (at this bar's open, or its close for next-close markets);
  2. an open position checks its stop, take-profit or trailing-line close (the stop wins if both are hit in one bar);
  3. every tracked line's state machine advances on this bar's close;
  4. a CONFIRMED retest becomes an entry signal (one position per symbol) with its stop and, for SR_TARGET, its
     take-profit; the signal fills at the next bar;
  5. new pivots and lines are detected, top-down (1M -> 1W -> 1D -> 4H -> execution timeframe), from closed bars only.
A line created on this bar starts being tracked on the next one.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from .bars import ATR, OHLC, MultiTimeframe, rank
from .exits import EXIT_MODES, SR_TARGET, TRENDLINE_TRAIL, TrendlineTrail, initial_stop, select_target, sr_levels
from .geometry import DOWN, UP, DetectorConfig, FineBars, PivotFinder, TimeframeSeries, Trendline, TrendlineDetector
from .state import BROKEN, CONFIRMED, IDLE, INVALID, BreakRetestStateMachine, StateConfig, Transition


@dataclass(frozen=True)
class TrendlineConfig:
    exec_tf: str = "1D"
    higher_tfs: tuple[str, ...] = ("1W", "1M")
    atr_n: int = 14
    pivot_k: int = 3
    max_pivots: int = 8
    min_separation: int = 5
    touch_tol_atr: float = 0.1
    max_lines_per_side: int = 3
    max_lines_per_tf: int = 12  # broken lines kept per timeframe (secondary retests, opposing lines)
    broken_ttl_bars: int = 60  # execution bars a broken line is kept after its break
    max_retest_bars: int = 15
    retest_tol_atr: float = 0.25
    break_tol_atr: float = 0.0
    max_entries: int = 1
    atr_stop_buffer: float = 0.25
    risk_pct: float = 0.015
    max_risk_pct: float = 0.02
    max_notional_frac: float = 1.0
    exit_mode: str = SR_TARGET
    min_rr: float = 1.5
    sr_tol_atr: float = 0.25
    sr_min_touches: int = 2
    sr_lookback_pivots: int = 40
    tp_tick_buffer: int = 2
    trail_wick_atr: float = 0.1

    _INTS = ("atr_n", "pivot_k", "max_pivots", "min_separation", "max_lines_per_side", "max_lines_per_tf",
             "broken_ttl_bars", "max_retest_bars", "max_entries", "sr_min_touches", "sr_lookback_pivots",
             "tp_tick_buffer")

    @classmethod
    def from_dict(cls, d: dict) -> "TrendlineConfig":
        unknown = set(d) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"unknown trendline config keys: {sorted(unknown)}")
        kw = {}
        for k, v in d.items():
            if k == "higher_tfs":
                kw[k] = tuple(str(x) for x in v)
            elif k in ("exec_tf", "exit_mode"):
                kw[k] = str(v)
            elif k in cls._INTS:
                kw[k] = int(v)
            else:
                kw[k] = float(v)
        cfg = cls(**kw)
        cfg.validate()
        return cfg

    def validate(self) -> None:
        if self.exit_mode not in EXIT_MODES:
            raise ValueError(f"trendline.exit_mode must be one of {EXIT_MODES}")
        rank(self.exec_tf)
        for tf in self.higher_tfs:
            if rank(tf) <= rank(self.exec_tf):
                raise ValueError(f"trendline.higher_tfs: {tf} is not coarser than exec_tf {self.exec_tf}")
        if not 0.01 <= self.risk_pct <= self.max_risk_pct <= 0.02:
            raise ValueError("trendline.risk_pct must be in [0.01, max_risk_pct] and max_risk_pct <= 0.02")
        if self.min_rr <= 0 or self.max_retest_bars < 1 or self.atr_n < 2 or self.pivot_k < 1:
            raise ValueError("trendline: min_rr > 0, max_retest_bars >= 1, atr_n >= 2 and pivot_k >= 1 are required")

    def to_dict(self) -> dict:
        d = {k: getattr(self, k) for k in sorted(self.__dataclass_fields__)}
        d["higher_tfs"] = list(self.higher_tfs)
        return d


# -- events ------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class SignalEvent:
    """Enter at the next bar's fill. Prices are in the strategy's price units (the bars it was given)."""

    symbol: str
    index: int
    ts: dt.datetime
    side: int  # +1 long, -1 short
    line_id: str
    line_tf: str
    entry_ref: float  # the confirmation close: the entry estimate used for sizing
    stop: float
    take_profit: float | None
    exit_mode: str
    stop_rule: str  # opposing_line | counter_line | retest_extreme
    reward_risk: float | None = None


@dataclass(frozen=True)
class ExitEvent:
    symbol: str
    index: int
    ts: dt.datetime
    side: int
    reason: str  # STOP | TAKE_PROFIT | TRAIL_CLOSE | FORCED
    level: float | None  # the stop / target that was hit
    fill_hint: float | None  # where a resting order would have filled (the level, or the open on a gap); None = next fill


@dataclass(frozen=True)
class SkipEvent:
    symbol: str
    index: int
    ts: dt.datetime
    line_id: str
    reason: str


@dataclass
class Position:
    side: int
    signal: SignalEvent
    entry_price: float
    entry_index: int
    stop: float
    take_profit: float | None
    trail: TrendlineTrail | None = None


@dataclass
class Tracked:
    line: Trendline
    machine: BreakRetestStateMachine


class TrendlineBreakRetestStrategy:
    def __init__(self, cfg: TrendlineConfig, symbol: str, tick_size: float = 0.01, allow_short: bool = True,
                 fill_at: str = "open") -> None:
        if fill_at not in ("open", "close"):
            raise ValueError("fill_at must be 'open' or 'close'")
        cfg.validate()
        self.cfg, self.symbol, self.tick, self.allow_short, self.fill_at = cfg, symbol, tick_size, allow_short, fill_at
        dcfg = DetectorConfig(cfg.pivot_k, cfg.max_pivots, cfg.min_separation, cfg.touch_tol_atr, cfg.max_lines_per_side)
        self.scfg = StateConfig(cfg.max_retest_bars, cfg.retest_tol_atr, cfg.break_tol_atr, cfg.max_entries)
        self.series = {tf: TimeframeSeries(tf, PivotFinder(cfg.pivot_k), ATR(cfg.atr_n))
                       for tf in (cfg.exec_tf, *cfg.higher_tfs)}
        self.detectors = {tf: TrendlineDetector(s, dcfg) for tf, s in self.series.items()}
        self.exec = self.series[cfg.exec_tf]
        self.mtf = MultiTimeframe(cfg.exec_tf, cfg.higher_tfs) if cfg.higher_tfs else None
        self.fine = FineBars()
        self.registry: dict[str, Tracked] = {}
        self.position: Position | None = None
        self.pending: SignalEvent | None = None
        self._pending_line: Trendline | None = None  # the stop's line, for the trailing stop once the entry fills
        self.i = -1

    # -- public -------------------------------------------------------------------------------------------
    def on_bar(self, bar: OHLC) -> list:
        self.i += 1
        i, events = self.i, []
        self.fine.add(bar)
        atr = self.exec.atr.update(bar)
        new_exec = self.exec.pivots.update(bar)

        entered_at_close = self._fill_pending(bar)
        if self.position is not None and not entered_at_close:
            events += self._check_exit(bar)
        if self.position is not None and self.position.trail is not None:
            self.position.trail.update(bar, new_exec, self.fine, self.cfg.trail_wick_atr * (atr or 0.0))
            self.position.stop = self.position.trail.stop

        confirmed = self._advance_lines(bar, atr, events) if atr is not None else []
        if confirmed and self.position is None and self.pending is None:
            events += self._enter(bar, atr, confirmed)

        self._detect(bar, new_exec)
        return events

    def cancel_pending(self) -> None:
        """The sizer rejected the signal: there is no entry."""
        self.pending = self._pending_line = None

    def force_flat(self) -> None:
        """The account is flat although the strategy thought otherwise (e.g. the entry order expired)."""
        self.position = None
        self.pending = self._pending_line = None

    def lines(self) -> list[Trendline]:
        return [t.line for t in self.registry.values()]

    # -- steps --------------------------------------------------------------------------------------------
    def _fill_pending(self, bar: OHLC) -> bool:
        sig = self.pending
        if sig is None:
            return False
        line, self.pending, self._pending_line = self._pending_line, None, None
        px = bar.open if self.fill_at == "open" else bar.close
        trail = None
        if sig.exit_mode == TRENDLINE_TRAIL:
            trail = TrendlineTrail(sig.side, sig.stop, line, self.cfg.trail_wick_atr * (self.exec.atr.value or 0.0))
        self.position = Position(sig.side, sig, px, self.i, sig.stop, sig.take_profit, trail)
        return self.fill_at == "close"

    def _check_exit(self, bar: OHLC) -> list:
        p, s = self.position, self.position.side
        adverse = bar.low if s > 0 else bar.high
        favour = bar.high if s > 0 else bar.low
        ev = None
        if s * (adverse - p.stop) <= 0:
            hint = bar.open if s * (bar.open - p.stop) <= 0 else p.stop  # gapped through: the open
            ev = ExitEvent(self.symbol, self.i, bar.ts, s, "STOP", p.stop, hint)
        elif p.take_profit is not None and s * (favour - p.take_profit) >= 0:
            hint = bar.open if s * (bar.open - p.take_profit) >= 0 else p.take_profit
            ev = ExitEvent(self.symbol, self.i, bar.ts, s, "TAKE_PROFIT", p.take_profit, hint)
        elif p.trail is not None and p.trail.closed_across(bar):
            ev = ExitEvent(self.symbol, self.i, bar.ts, s, "TRAIL_CLOSE", p.trail.line.value(bar.x), None)
        if ev is None:
            return []
        self.position = None
        return [ev]

    def _advance_lines(self, bar: OHLC, atr: float, events: list) -> list[Tracked]:
        confirmed = []
        for lid in sorted(self.registry):
            t = self.registry[lid]
            m = t.machine
            trans: list[Transition] = m.on_close(self.i, bar.high, bar.low, bar.close, t.line.value(bar.x), atr)
            events += trans
            for tr in trans:
                if tr.to == BROKEN and tr.frm == IDLE:
                    self.detectors[t.line.tf].drop(lid)  # no longer pristine: free its slot for new lines
                if tr.to == CONFIRMED:
                    confirmed.append(t)
            if m.state == INVALID:
                self.detectors[t.line.tf].drop(lid)
                del self.registry[lid]
        # history housekeeping: broken lines expire after their TTL; at most max_lines_per_tf per timeframe
        by_tf: dict[str, list[tuple[int, str]]] = {}
        for lid in sorted(self.registry):
            m = self.registry[lid].machine
            if not m.broken_before:
                continue
            if m.state != BROKEN and self.i - m.break_index > self.cfg.broken_ttl_bars:
                del self.registry[lid]
                continue
            by_tf.setdefault(self.registry[lid].line.tf, []).append((m.break_index, lid))
        for items in by_tf.values():
            items.sort()
            for _, lid in items[: max(0, len(items) - self.cfg.max_lines_per_tf)]:
                del self.registry[lid]
        return confirmed

    def _enter(self, bar: OHLC, atr: float, confirmed: list[Tracked]) -> list:
        # strongest first: higher timeframe, more touches, then id (deterministic)
        confirmed.sort(key=lambda t: (-rank(t.line.tf), -t.line.touches, t.line.id))
        events = []
        for t in confirmed:
            sig, why, line = self._signal(bar, atr, t)
            if sig is None:
                events.append(SkipEvent(self.symbol, self.i, bar.ts, t.line.id, why))
                continue
            self.pending, self._pending_line = sig, line
            events.append(sig)
            break
        return events

    def _signal(self, bar: OHLC, atr: float, t: Tracked):
        c, s, ln = self.cfg, t.line.side, t.line
        if s < 0 and not self.allow_short:
            return None, "short entries are off for this market", None
        entry = bar.close
        opposing = [x.line for x in self.registry.values()
                    if x.machine.state == IDLE and not x.machine.broken_before and x.line.id != ln.id]
        pool = self.exec.pivots.lows if s > 0 else self.exec.pivots.highs
        before = [p for p in pool if p.index <= t.machine.break_index]
        last_pivot = before[-1] if before else None
        stop, sline, rule = initial_stop(s, bar.x, bar, opposing, last_pivot, c.atr_stop_buffer * atr, entry)
        if s * (entry - stop) <= 0:
            return None, f"stop {stop:.6g} is not beyond the entry {entry:.6g}", None
        tp = rr = None
        if c.exit_mode == SR_TARGET:
            piv = sorted(self.exec.pivots.highs + self.exec.pivots.lows, key=lambda p: (p.x, p.kind))
            levels = sr_levels(piv[-c.sr_lookback_pivots:], c.sr_tol_atr * atr, c.sr_min_touches)
            got = select_target(s, entry, stop, levels, c.min_rr, c.tp_tick_buffer * self.tick)
            if got is None:
                return None, f"no S/R level with reward/risk >= {c.min_rr:g}", None
            tp, _, rr = got
        sig = SignalEvent(self.symbol, self.i, bar.ts, s, ln.id, ln.tf, entry, stop, tp, c.exit_mode, rule, rr)
        return sig, None, sline

    def _detect(self, bar: OHLC, new_exec) -> None:
        added: list[Trendline] = []
        if self.mtf is not None:
            closed = self.mtf.update(bar)
            for tf in self.mtf.higher:  # top-down
                s, d = self.series[tf], self.detectors[tf]
                for hb in closed[tf]:
                    s.atr.update(hb)
                    new = s.pivots.update(hb)
                    d.on_bar(hb)
                    added += d.on_pivots(new, self.fine, bar.x)
        d = self.detectors[self.cfg.exec_tf]
        d.on_bar(bar)
        added += d.on_pivots(new_exec, self.fine, bar.x)
        for ln in added:
            if ln.id not in self.registry:
                self.registry[ln.id] = Tracked(ln, BreakRetestStateMachine(ln.id, ln.side, self.scfg))
        # pristine lines that were out-ranked leave the registry; broken ones stay as history
        held = {x.id for s in self.series.values() for kind in (DOWN, UP) for x in s.lines[kind]}
        for lid in sorted(self.registry):
            m = self.registry[lid].machine
            if not m.broken_before and m.state == IDLE and lid not in held:
                del self.registry[lid]

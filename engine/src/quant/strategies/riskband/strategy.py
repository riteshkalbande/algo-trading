"""Strategy M: macro risk-band DCA (research/hypotheses/M_riskband_dca.md, written before any backtest).

A 0-1 risk score from price only, computed with expanding windows (nothing fitted on the future):
    0.50 x percentile rank of the residual of log10(close) on log10(days since genesis), refit weekly by OLS
    0.25 x percentile rank of SMA50 / SMA350
    0.25 x percentile rank of close / SMA200 (Mayer multiple)
Weekly decisions: buy k x base below 0.5 (k = 5 at < 0.1 down to 1 at 0.4-0.5); sell j/15 of the cycle's reference
stack the first time each band 0.5-0.6 (j = 1) ... 0.9-1.0 (j = 5) is reached; re-arm below 0.4. A FIFO tax guard
only sells lots whose cost x 1.05 is below the price. Modes `plain_dca` and `lump_sum` are the benchmarks, run through
the same engine and costs.
"""

from __future__ import annotations

import bisect
import datetime as dt
import math
from collections import deque
from dataclasses import dataclass

from ...core import detmath
from ...core.context import Context
from ...data.bars import Bar
from ..base import Forecast, Strategy

MODES = ("riskband", "plain_dca", "lump_sum")
LN10 = detmath.log(10.0)


def log10(x: float) -> float:
    return detmath.log(x) / LN10


@dataclass(frozen=True)
class RiskBandConfig:
    mode: str = "riskband"
    genesis: str = "2009-01-03"  # BTC's genesis block; ETH: 2015-07-30
    base_frac: float = 0.01  # weekly base buy as a share of the starting account
    decide_weekday: int = 6  # Sunday (date.weekday())
    min_rank_history: int = 365
    cash_reserve: float = 0.02  # share of NAV never spent (fees)
    guard_margin: float = 1.05  # sell a lot only if price > cost x this
    w_reg: float = 0.50
    w_ma: float = 0.25
    w_mayer: float = 0.25
    # Owner's assumption (2026-12-14, post-hoc): all cash is invested by the time the score crosses up through 0.5.
    # "first" = in the first cycle only, "every" = in every cycle, "none" = the pre-registered rules.
    deploy_by_half: str = "none"
    # v2 (research/hypotheses/M_riskband_v2.md): score from the Coin Metrics feed (USD price from 2010 + on-chain),
    # one-day lag; trading still uses the venue's bars. onchain_file is relative to the data root (data_dir's parent).
    source: str = "bars"  # bars | coinmetrics
    onchain_file: str = ""
    w_mvrv: float = 0.0
    w_puell: float = 0.0
    base_ref: str = "start"  # weekly base = base_frac x the starting account ("start") or the current one ("nav")

    @classmethod
    def from_dict(cls, d: dict) -> "RiskBandConfig":
        unknown = set(d) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"unknown riskband config keys: {sorted(unknown)}")
        kw = {k: (str(v) if k in ("mode", "genesis", "deploy_by_half", "source", "onchain_file", "base_ref") else int(v) if k in ("decide_weekday", "min_rank_history")
                  else float(v)) for k, v in d.items()}
        cfg = cls(**kw)
        if cfg.mode not in MODES:
            raise ValueError(f"riskband.mode must be one of {MODES}")
        if cfg.deploy_by_half not in ("none", "first", "every"):
            raise ValueError("riskband.deploy_by_half must be none, first or every")
        if cfg.base_ref not in ("start", "nav"):
            raise ValueError("riskband.base_ref must be start or nav")
        if cfg.source not in ("bars", "coinmetrics"):
            raise ValueError("riskband.source must be bars or coinmetrics")
        if cfg.source == "coinmetrics" and not cfg.onchain_file:
            raise ValueError("riskband.source = coinmetrics needs riskband.onchain_file")
        if cfg.source == "bars" and (cfg.w_mvrv or cfg.w_puell):
            raise ValueError("on-chain components (w_mvrv, w_puell) need riskband.source = coinmetrics")
        dt.date.fromisoformat(cfg.genesis)
        if not 0 < cfg.base_frac <= 1 or not 0 <= cfg.decide_weekday <= 6:
            raise ValueError("riskband.base_frac must be in (0, 1] and decide_weekday in 0..6")
        return cfg

    def to_dict(self) -> dict:
        d = {k: getattr(self, k) for k in sorted(self.__dataclass_fields__)}
        for k, default in (("deploy_by_half", "none"), ("source", "bars"), ("onchain_file", ""), ("w_mvrv", 0.0),
                           ("w_puell", 0.0), ("base_ref", "start")):
            if d[k] == default:  # v1 configs keep their identity
                del d[k]
        return d


def buy_multiple(score: float) -> int:
    """5 below 0.1, 4 in 0.1-0.2, ... 1 in 0.4-0.5, 0 from 0.5 up."""
    if score >= 0.5:
        return 0
    return 5 - min(4, int(score * 10.0 + 1e-9))


def sell_band(score: float) -> int:
    """0 below 0.5; 1 for 0.5-0.6 ... 5 for 0.9 and above."""
    if score < 0.5:
        return 0
    return min(5, int((score - 0.5) * 10.0 + 1e-9) + 1)


def fifo_sellable(lots: list[list[float]], qty: float, price: float, margin: float) -> float:
    """How much of `qty` can be sold in FIFO order without selling a lot whose cost x margin >= price."""
    out = 0.0
    for lot_qty, cost in lots:
        if out >= qty or cost * margin >= price:
            break
        out += min(lot_qty, qty - out)
    return out


class _Ranker:
    """Empirical percentile of a value against all earlier values (needs `min_n` of them)."""

    def __init__(self, min_n: int) -> None:
        self.vals: list[float] = []
        self.min_n = min_n

    def rank_then_add(self, x: float) -> float | None:
        r = bisect.bisect_right(self.vals, x) / len(self.vals) if len(self.vals) >= self.min_n else None
        bisect.insort(self.vals, x)
        return r


class _Sma:
    def __init__(self, n: int) -> None:
        self.n = n
        self.buf: deque[float] = deque()
        self.total = 0.0

    def update(self, x: float) -> float | None:
        self.buf.append(x)
        self.total += x
        if len(self.buf) > self.n:
            self.total -= self.buf.popleft()
        return self.total / self.n if len(self.buf) == self.n else None


class _State:
    def __init__(self, cfg: RiskBandConfig) -> None:
        self.genesis = dt.date.fromisoformat(cfg.genesis)
        self.xs: list[float] = []  # log10(days since genesis)
        self.ys: list[float] = []  # log10(close)
        self.sx = self.sy = self.sxx = self.sxy = 0.0
        self.fit: tuple[float, float] | None = None
        self.resid_sorted: list[float] = []
        self.sma50, self.sma200, self.sma350 = _Sma(50), _Sma(200), _Sma(350)
        self.rank_ma = _Ranker(cfg.min_rank_history)
        self.rank_mayer = _Ranker(cfg.min_rank_history)
        self.comp: dict[str, float | None] = {"reg": None, "ma": None, "mayer": None, "mvrv": None, "puell": None}
        self.rank_mvrv = _Ranker(cfg.min_rank_history)
        self.rank_puell = _Ranker(cfg.min_rank_history)
        self.mc_n = 0
        self.mc_mean = 0.0
        self.mc_m2 = 0.0  # Welford sums for the expanding std of market cap
        self.sma_iss = _Sma(365)
        self.cm_next = 0  # index of the next Coin Metrics row to ingest
        self.close = 0.0
        self.session: dt.date | None = None
        # trading state
        self.lots: list[list[float]] = []  # FIFO [qty, cost per unit]
        self.last_held = 0.0
        self.await_fill = False
        self.fill_px: float | None = None
        self.sold_bands: set[int] = set()
        self.ref_stack: float | None = None
        self.started = False
        self.cycle = 0  # increments when the scale-out re-arms after selling
        self.deployed = False


class RiskBandStrategy(Strategy):
    strategy_id = "M_riskband"

    def __init__(self, cfg: RiskBandConfig, onchain: dict[dt.date, dict[str, float]] | None = None) -> None:
        self.cfg = cfg
        self._st: dict[str, _State] = {}
        self._base: float | None = None
        self._cm_dates: list[dt.date] = []
        self._cm = onchain or {}
        if cfg.source == "coinmetrics":
            if not onchain:
                raise ValueError("riskband.source = coinmetrics but no on-chain data was loaded")
            self._cm_dates = sorted(d for d, r in onchain.items() if r.get("PriceUSD", 0.0) > 0)
        self._weights = [(k, w) for k, w in (("reg", cfg.w_reg), ("ma", cfg.w_ma), ("mayer", cfg.w_mayer),
                                              ("mvrv", cfg.w_mvrv), ("puell", cfg.w_puell)) if w > 0]

    # -- risk score -----------------------------------------------------------------------------
    def on_bar(self, bar: Bar) -> None:
        cfg = self.cfg
        st = self._st.get(bar.symbol)
        if st is None:
            st = self._st[bar.symbol] = _State(cfg)
        if st.await_fill:  # the first bar after a decision: its open is the fill price
            st.fill_px = float(bar.open)
            st.await_fill = False
        close = float(bar.close)
        st.close = close
        st.session = bar.session
        refit = bar.session.weekday() == cfg.decide_weekday
        if cfg.source == "bars":
            self._ingest(st, bar.session, close, None, refit)
            return
        if len(self._st) > 1:
            raise ValueError("riskband.source = coinmetrics scores one asset: use a single-instrument universe")
        # Coin Metrics rows dated before this session only (one-day lag), each ingested once
        lag_end = bar.session - dt.timedelta(days=1)
        dates = self._cm_dates
        j = st.cm_next
        while j < len(dates) and dates[j] <= lag_end:
            j += 1
        for i in range(st.cm_next, j):
            d = dates[i]
            row = self._cm[d]
            self._ingest(st, d, row["PriceUSD"], row, refit and i == j - 1)
        st.cm_next = j

    def _ingest(self, st: _State, day: dt.date, price: float, row: dict | None, refit: bool) -> None:
        cfg = self.cfg
        close = price
        days = (day - st.genesis).days
        if close <= 0 or days <= 0:
            return
        x, y = log10(float(days)), log10(close)
        st.xs.append(x)
        st.ys.append(y)
        st.sx += x
        st.sy += y
        st.sxx += x * x
        st.sxy += x * y
        n = len(st.xs)
        if refit and n >= 2:  # weekly refit on everything seen so far
            den = n * st.sxx - st.sx * st.sx
            if den > 0:
                b = (n * st.sxy - st.sx * st.sy) / den
                a = (st.sy - b * st.sx) / n
                st.fit = (a, b)
                st.resid_sorted = sorted(yy - (a + b * xx) for xx, yy in zip(st.xs[:-1], st.ys[:-1]))
        reg = None
        if st.fit is not None:
            a, b = st.fit
            r = y - (a + b * x)
            if len(st.resid_sorted) >= cfg.min_rank_history:
                reg = bisect.bisect_right(st.resid_sorted, r) / len(st.resid_sorted)
            bisect.insort(st.resid_sorted, r)
        s50, s200, s350 = st.sma50.update(close), st.sma200.update(close), st.sma350.update(close)
        ma = st.rank_ma.rank_then_add(s50 / s350) if s350 else None
        mayer = st.rank_mayer.rank_then_add(close / s200) if s200 else None
        mvrv = puell = None
        if row is not None:
            mc, ratio = row.get("CapMrktCurUSD"), row.get("CapMVRVCur")
            if mc and ratio:
                st.mc_n += 1  # expanding std of market cap (Welford), including today
                dlt = mc - st.mc_mean
                st.mc_mean += dlt / st.mc_n
                st.mc_m2 += dlt * (mc - st.mc_mean)
                if st.mc_n >= 2 and st.mc_m2 > 0:
                    z = (mc - mc / ratio) / math.sqrt(st.mc_m2 / (st.mc_n - 1))
                    mvrv = st.rank_mvrv.rank_then_add(z)
            iss = row.get("IssTotUSD")
            if iss is not None:
                avg = st.sma_iss.update(iss)
                if avg:
                    puell = st.rank_puell.rank_then_add(iss / avg)
        st.comp = {"reg": reg, "ma": ma, "mayer": mayer, "mvrv": mvrv, "puell": puell}

    def score(self, symbol: str) -> float | None:
        st = self._st.get(symbol)
        if st is None or any(st.comp[k] is None for k, _ in self._weights):
            return None
        num = den = 0.0
        for k, w in self._weights:
            num += w * st.comp[k]
            den += w
        return num / den

    # -- decisions ------------------------------------------------------------------------------
    def _sync_lots(self, st: _State, held: float) -> None:
        delta = held - st.last_held
        if delta > 1e-12:
            st.lots.append([delta, st.fill_px if st.fill_px is not None else st.close])
        elif delta < -1e-12:
            left = -delta
            while left > 1e-12 and st.lots:
                take = min(left, st.lots[0][0])
                st.lots[0][0] -= take
                left -= take
                if st.lots[0][0] <= 1e-12:
                    st.lots.pop(0)
        st.last_held = held
        st.fill_px = None

    def forecasts(self, ctx: Context) -> dict[str, Forecast]:
        cfg = self.cfg
        nav = float(ctx.nav)
        if self._base is None or cfg.base_ref == "nav":
            self._base = cfg.base_frac * nav
        out: dict[str, Forecast] = {}
        cash = nav - sum(float(q) * self._st[s].close for s, q in ctx.positions.items() if s in self._st)
        for sym in sorted(self._st):
            st = self._st[sym]
            held = float(ctx.positions.get(sym, 0))
            if ctx.view.latest(sym) is None or st.close <= 0:
                continue
            if st.session != ctx.session:  # no fresh bar today: keep what is held
                out[sym] = Forecast(sym, 0.0, 0.0, 0.0, {"rm.action": 0.0}, target_weight=0.0, hold=True, target_qty=held)
                continue
            self._sync_lots(st, held)
            score = self.score(sym)
            feats: dict[str, float] = {"rm.action": 0.0}
            if score is not None:
                feats["rm.score"] = score
                for k, _ in self._weights:
                    feats[f"rm.c_{k}"] = st.comp[k]
            hold = Forecast(sym, 0.0, 0.0, 0.0, feats, target_weight=0.0, hold=True, target_qty=held)
            if ctx.session.weekday() != cfg.decide_weekday or (cfg.mode == "riskband" and score is None):
                out[sym] = hold
                continue
            buy_amt = sell_qty = 0.0
            if cfg.mode == "lump_sum":
                if not st.started:
                    buy_amt = cash - cfg.cash_reserve * nav
            elif cfg.mode == "plain_dca":
                buy_amt = self._base
            else:
                k = buy_multiple(score)
                buy_amt = k * self._base
                if score < 0.4:  # re-arm the scale-out for the next cycle
                    if st.sold_bands:
                        st.cycle += 1
                        st.deployed = False
                    st.sold_bands.clear()
                    st.ref_stack = None
                j = sell_band(score)
                deploy = cfg.deploy_by_half == "every" or (cfg.deploy_by_half == "first" and st.cycle == 0)
                if j and deploy and not st.deployed:
                    # Everything was in by the time the score reached 0.5, and the tranches for the bands it has
                    # passed since were sold: hold (1 - (1 + ... + j)/15) of the full stack, then scale out as usual.
                    st.deployed = True
                    full = held + max(0.0, cash - cfg.cash_reserve * nav) / st.close
                    target = full * (1.0 - j * (j + 1) / 30.0)
                    st.sold_bands.update(range(1, j + 1))
                    st.ref_stack = full
                    feats["rm.deploy_all"] = 1.0
                    feats["rm.deploy_share"] = 1.0 - j * (j + 1) / 30.0
                    if target > held:
                        buy_amt = (target - held) * st.close
                    else:
                        buy_amt = 0.0
                        sell_qty = fifo_sellable(st.lots, held - target, st.close, cfg.guard_margin)
                    j = 0
                if j:
                    if st.ref_stack is None:
                        st.ref_stack = held
                    new = [b for b in range(1, j + 1) if b not in st.sold_bands]
                    if new:
                        want = min(held, st.ref_stack * sum(new) / 15.0)
                        sell_qty = fifo_sellable(st.lots, want, st.close, cfg.guard_margin)
                        feats["rm.sell_bands"] = float(sum(new))
                        feats["rm.blocked"] = 1.0 if sell_qty + 1e-12 < want else 0.0
                        st.sold_bands.update(new)
            st.started = True
            buy_amt = min(buy_amt, cash - cfg.cash_reserve * nav)
            if buy_amt > 0 and sell_qty <= 0:
                cash -= buy_amt
            if sell_qty > 0:
                feats["rm.action"] = -1.0
                qty = held - sell_qty
            elif buy_amt > 0:
                feats["rm.action"] = 1.0
                feats["rm.buy_amt"] = buy_amt
                qty = held + buy_amt / st.close
            else:
                out[sym] = hold
                continue
            st.await_fill = True
            out[sym] = Forecast(sym, 0.0, 0.0, 0.0, feats, target_weight=0.0, hold=False, target_qty=max(0.0, qty))
        return out

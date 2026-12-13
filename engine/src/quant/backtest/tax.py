"""After-tax view of a backtest (Indian resident, today's rules applied to every year; 4 % cess included).

  crypto_in   every sale's gain taxed at 31.2 %; losses are ignored (no set-off, no carry-forward)
  equity_in   held <= 12 months: STCG 20.8 %; longer: LTCG 13 % above an exemption (₹1.25 lakh a financial year).
              ST losses offset ST then LT gains; LT losses offset LT gains only; unused losses carry forward
  foreign_in  US ETFs for an Indian resident: held <= 24 months taxed at slab (assumed 31.2 %); longer 13 %, no
              exemption; same set-off rules. Currency effects are ignored.

Lots are matched FIFO; the cost basis includes buy costs and proceeds are net of sell costs. Each financial year's tax
(April-March) is taken out of the account on the first session of the next year, so the after-tax account is the
pre-tax one scaled down by a running factor (an approximation: it assumes positions shrink pro rata). "Liquidated"
values sell everything at the last close and settle the final tax. Pre-tax backtest results are unchanged by this.
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass

RULES = {
    "crypto_in": {"st": 0.312, "set_off": False},
    "equity_in": {"st": 0.208, "lt": 0.13, "lt_days": 365, "exempt": True, "set_off": True},
    "foreign_in": {"st": 0.312, "lt": 0.13, "lt_days": 730, "exempt": False, "set_off": True},
}


@dataclass(frozen=True)
class TaxConfig:
    regime: str = "none"
    ltcg_exemption: float = 125000.0  # equity_in only, per financial year, in account currency

    @classmethod
    def from_dict(cls, d: dict) -> "TaxConfig":
        unknown = set(d) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"unknown tax config keys: {sorted(unknown)}")
        cfg = cls(regime=str(d.get("regime", "none")), ltcg_exemption=float(d.get("ltcg_exemption", 125000.0)))
        if cfg.regime != "none" and cfg.regime not in RULES:
            raise ValueError(f"tax.regime must be one of none, {', '.join(sorted(RULES))}")
        return cfg

    def to_dict(self) -> dict:
        return {"regime": self.regime, "ltcg_exemption": self.ltcg_exemption}


def fy(d: dt.date) -> int:
    """Financial year by its starting calendar year (FY 2024 = 2024-04-01 .. 2025-03-31)."""
    return d.year if d.month >= 4 else d.year - 1


def realised(trades: list[tuple[dt.date, str, str, float, float, float]]) -> list[tuple[dt.date, int, float, int]]:
    """FIFO matching. trades: (session, symbol, side, qty, px, cost). Returns (sale date, sale id, gain, days held)
    per matched lot."""
    lots: dict[str, list[list]] = {}
    out = []
    for sale_id, (d, sym, side, qty, px, cost) in enumerate(trades):
        if qty <= 0:
            continue
        if side == "BUY":
            lots.setdefault(sym, []).append([d, qty, (qty * px + cost) / qty])
            continue
        left = qty
        proceeds_unit = (qty * px - cost) / qty
        q = lots.get(sym, [])
        while left > 1e-12 and q:
            lot = q[0]
            take = min(left, lot[1])
            out.append((d, sale_id, take * (proceeds_unit - lot[2]), (d - lot[0]).days))
            lot[1] -= take
            left -= take
            if lot[1] <= 1e-12:
                q.pop(0)
    return out


def year_tax(records: list[tuple[dt.date, int, float, int]], regime: str, carry: dict, exemption: float) -> float:
    """Tax for one financial year's matched sales. Updates `carry` (ST / LT losses brought forward) in place."""
    r = RULES[regime]
    if not r["set_off"]:
        by_sale: dict[int, float] = {}
        for _, sid, g, _ in records:
            by_sale[sid] = by_sale.get(sid, 0.0) + g
        return r["st"] * sum(g for g in by_sale.values() if g > 0)
    st = sum(g for _, _, g, days in records if days <= r["lt_days"])
    lt = sum(g for _, _, g, days in records if days > r["lt_days"])
    if lt < 0:  # LT losses: only against LT gains, so carry forward
        carry["lt"] = carry.get("lt", 0.0) - lt
        lt = 0.0
    if st < 0:  # ST losses offset LT gains this year, rest carried forward
        use = min(-st, lt)
        lt -= use
        carry["st"] = carry.get("st", 0.0) + (-st - use)
        st = 0.0
    for key, targets in (("st", ("st", "lt")), ("lt", ("lt",))):  # brought-forward losses
        for t in targets:
            avail = carry.get(key, 0.0)
            gain = st if t == "st" else lt
            use = min(avail, gain)
            carry[key] = avail - use
            if t == "st":
                st -= use
            else:
                lt -= use
    if r["exempt"]:
        lt = max(0.0, lt - exemption)
    return r["st"] * st + r["lt"] * lt


def _max_dd(xs: list[float]) -> float:
    peak, dd = xs[0], 0.0
    for x in xs:
        peak = max(peak, x)
        dd = min(dd, x / peak - 1.0)
    return dd


def after_tax(equity: list[dict], fills, final_prices: dict[str, float], tax: TaxConfig,
              periods_per_year: int) -> dict:
    """After-tax summary of a backtest's equity curve and fills (see module docstring)."""
    trades = [(f.session, f.symbol, f.side, float(f.qty), float(f.px), float(f.cost.total)) for f in fills]
    recs = realised(trades)
    by_year: dict[int, list] = {}
    for rec in recs:
        by_year.setdefault(fy(rec[0]), []).append(rec)
    sessions = [dt.date.fromisoformat(e["session"]) if isinstance(e["session"], str) else e["session"] for e in equity]
    navs = [float(e["nav"]) for e in equity]
    carry: dict = {}
    factor, paid = 1.0, 0.0
    settled = set()
    values = []
    for d, nav in zip(sessions, navs):
        for y in sorted(by_year):
            if y < fy(d) and y not in settled:  # first session of a later financial year settles year y
                t = year_tax(by_year[y], tax.regime, carry, tax.ltcg_exemption)
                paid += t * factor
                factor *= max(0.0, 1.0 - t / nav) if nav > 0 else 1.0
                settled.add(y)
        values.append(nav * factor)
    # liquidation on the last day: open lots sold at the last close, no costs
    open_trades = trades + [(sessions[-1], s, "SELL", q, px, 0.0) for s, (q, px) in _open_positions(trades, final_prices).items()]
    liq_recs = [r for r in realised(open_trades) if r[1] >= len(trades)]  # only the liquidation sales
    unsettled = [r for y, rs in by_year.items() if y not in settled for r in rs]
    liq_tax = year_tax(unsettled + liq_recs, tax.regime, dict(carry), tax.ltcg_exemption)
    final_liq = (navs[-1] - liq_tax) * factor
    years = len(navs) / periods_per_year
    cagr = (final_liq / navs[0]) ** (1.0 / years) - 1.0 if years > 0 and final_liq > 0 else -1.0
    return {
        "regime": tax.regime,
        "start_value": round(navs[0], 2),
        "final_pre_tax": round(navs[-1], 2),
        "final_after_tax_held": round(values[-1], 2),
        "final_after_tax_liquidated": round(final_liq, 2),
        "tax_paid": round(paid, 2),
        "tax_on_liquidation": round(liq_tax * factor, 2),
        "cagr_after_tax_liquidated": round(cagr, 6),
        "max_drawdown_after_tax": round(_max_dd(values), 6),
        "years": round(years, 3),
    }


def _open_positions(trades, final_prices: dict[str, float]) -> dict[str, tuple[float, float]]:
    pos: dict[str, float] = {}
    for _, sym, side, qty, _, _ in trades:
        pos[sym] = pos.get(sym, 0.0) + (qty if side == "BUY" else -qty)
    return {s: (q, final_prices[s]) for s, q in sorted(pos.items()) if q > 1e-12 and s in final_prices}


def buy_and_hold(data, weights: dict[str, float], start: dt.date, end: dt.date | None, capital: float,
                 tax: TaxConfig, periods_per_year: int) -> dict:
    """Buy each instrument's weight at its first close on or after `start`. An instrument that only lists later keeps
    its share in cash until its first bar, then buys (so the strategy gets no head start from new listings). Hold to the
    end on the total-return index, then sell everything and pay tax once."""
    tot_w = sum(w for w in weights.values() if w > 0)
    if tot_w <= 0:
        return {}
    first: dict = {}
    series: dict[str, dict[dt.date, float]] = {}
    for s, w in sorted(weights.items()):
        bars = [b for b in data.bars.get(s, []) if b.session >= start and (end is None or b.session <= end)]
        if not bars or w <= 0:
            continue
        first[s] = bars[0]
        series[s] = {b.session: b.tr for b in bars}
    if not first:
        return {}
    alloc = {s: capital * weights[s] / tot_w for s in weights if weights[s] > 0}
    idle = capital - sum(alloc[s] for s in first)  # weights of instruments with no data at all stay in cash
    dates = sorted({d for ser in series.values() for d in ser})
    lastv: dict[str, float] = {}
    values = []
    for d in dates:
        v = idle
        for s in first:
            if s not in lastv and d in series[s]:
                lastv[s] = series[s][d]
            if s in lastv:
                lastv[s] = series[s].get(d, lastv[s])
                v += alloc[s] * lastv[s] / first[s].tr
            else:
                v += alloc[s]  # not listed yet: cash
        values.append(v)
    gains = {s: alloc[s] * (lastv[s] / first[s].tr - 1.0) for s in first if s in lastv}
    tax_total = 0.0
    if tax.regime in RULES:
        r = RULES[tax.regime]
        if not r["set_off"]:
            tax_total = r["st"] * sum(max(0.0, g) for g in gains.values())
        else:
            st = sum(g for s, g in gains.items() if (dates[-1] - first[s].session).days <= r["lt_days"])
            lt = sum(g for s, g in gains.items() if (dates[-1] - first[s].session).days > r["lt_days"])
            if st < 0:
                lt += st
                st = 0.0
            if r["exempt"]:
                lt -= tax.ltcg_exemption
            tax_total = r["st"] * st + r["lt"] * max(0.0, lt)
    years = len(values) / periods_per_year
    liq = values[-1] - tax_total
    return {
        "instruments": sorted(first),
        "late_listings": sorted(s for s in first if first[s].session > start + dt.timedelta(days=7)),
        "final_pre_tax": round(values[-1], 2),
        "final_after_tax_liquidated": round(liq, 2),
        "cagr_pre_tax": round((values[-1] / capital) ** (1.0 / years) - 1.0, 6) if years > 0 else None,
        "cagr_after_tax_liquidated": round((liq / capital) ** (1.0 / years) - 1.0, 6) if years > 0 and liq > 0 else None,
        "max_drawdown": round(_max_dd(values), 6),
        "sharpe": _sharpe(values, periods_per_year),
    }


def _sharpe(values: list[float], ppy: int) -> float | None:
    rets = [values[i] / values[i - 1] - 1.0 for i in range(1, len(values))]
    if len(rets) < 2:
        return None
    m = sum(rets) / len(rets)
    sd = math.sqrt(sum((x - m) ** 2 for x in rets) / (len(rets) - 1))
    return round(m / sd * math.sqrt(ppy), 4) if sd > 0 else None

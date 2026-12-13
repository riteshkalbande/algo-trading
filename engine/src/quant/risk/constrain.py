"""Risk engine target shaping (blueprint §2.1 layer 4 plus breaker actions).

Takes the buffered targets the sizing step proposes and returns targets whose orders the
pre-trade gate will accept: every resulting order is either risk-reducing, or the post-trade book
is inside every limit. Steps, in order:

  1. breaker FLATTEN_HALT -> every target 0
  2. per-symbol cap: min(symbol gross, position risk at a k·σ stop), in whole lots
  3. sector, gross and net caps: scale the tradeable targets down proportionally
  4. breaker NO_NEW_RISK / HALT, stale data or a wide spread: only risk-reducing moves
  5. order-size cap on risk-increasing moves: fat finger (x avg position), notional, % of ADV
  6. final check of the end state; if a portfolio limit still breaks, revert every risk-increasing move

Quantities are floored toward zero in lots, then checked with the gate's own predicates
(`quant.risk.gate`), so float rounding can never leave a position a hair over a limit.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from ..core.money import ZERO
from .breakers import ARMED, FLATTEN_HALT
from .gate import is_risk_reducing, order_breaches, portfolio_breaches, position_breaches
from .limits import RiskLimits, cluster_key

SCALE_MARGIN = 1.0 - 1e-12  # proportional scaling aims a hair inside the cap; step 6 is the exact check


@dataclass(frozen=True)
class TargetInput:
    symbol: str
    held: Decimal
    proposed: Decimal  # lot multiple
    lot: Decimal
    price: float
    sigma_daily: float
    avg_position: float  # |average (forecast 10) position| in units
    adv: float  # units
    sector: str
    fresh: bool = True  # today's bar exists
    spread_bps: float | None = None  # full spread if a live quote exists


@dataclass
class ConstrainResult:
    targets: dict[str, Decimal]
    bound: dict[str, list[str]] = field(default_factory=dict)

    def note(self, sym: str, why: str) -> None:
        lst = self.bound.setdefault(sym, [])
        if why not in lst:
            lst.append(why)


def floor_lots(units: float, lot: Decimal) -> Decimal:
    """Whole lots, toward zero."""
    q = Decimal(int(abs(units) / float(lot))) * lot
    return -q if units < 0 else q


def _sign(x: Decimal) -> int:
    return (x > 0) - (x < 0)


def reducing_only(held: Decimal, target: Decimal) -> Decimal:
    """Closest target to `target` that does not add risk: toward zero, never past it."""
    if held == 0:
        return ZERO
    if target == 0 or _sign(target) != _sign(held):
        return ZERO
    return target if abs(target) <= abs(held) else held


def _shrink_until(q: Decimal, lot: Decimal, ok) -> Decimal:
    """Step |q| down one lot at a time until ok(q); float rounding at a boundary costs at most a lot or two."""
    while q != 0 and not ok(q):
        q = q - lot if q > 0 else q + lot
    return q


def constrain_targets(items: list[TargetInput], nav: float, limits: RiskLimits, breaker_state: str = ARMED) -> ConstrainResult:
    lim = limits
    by = {it.symbol: it for it in sorted(items, key=lambda x: x.symbol)}
    res = ConstrainResult({s: it.proposed for s, it in by.items()})
    t = res.targets

    if breaker_state == FLATTEN_HALT:
        for s in by:
            t[s] = ZERO
            if by[s].held != 0:
                res.note(s, "breaker")
        return res

    # can this symbol take new risk today? (otherwise it may only reduce)
    can_add = {}
    for s, it in by.items():
        ok = it.fresh and it.price > 0
        if it.spread_bps is not None and it.spread_bps > lim.max_spread_bps:
            ok = False
            res.note(s, "spread")
        if not it.fresh:
            res.note(s, "stale")
        can_add[s] = ok

    # 2. per-symbol caps
    for s, it in by.items():
        if not can_add[s] or t[s] == 0:
            continue
        breaches = position_breaches(t[s], it.price, it.sigma_daily, nav, lim, s)
        if not breaches:
            continue
        cap = lim.symbol_cap(s) * nav / it.price
        if it.sigma_daily > 0:
            cap = min(cap, lim.max_position_risk * nav / (it.price * it.sigma_daily * lim.stop_k))
        q = floor_lots(cap * _sign(t[s]), it.lot)
        t[s] = _shrink_until(q, it.lot, lambda x, it=it, s=s: not position_breaches(x, it.price, it.sigma_daily, nav, lim, s))
        res.note(s, "position_risk" if "SYMBOL_LIMIT" not in breaches else "symbol_cap")

    # 3. sector, gross and net caps by proportional scaling of the tradeable targets
    clusters = {s: cluster_key(s, it.sector) for s, it in by.items()}
    for key in sorted(set(clusters.values())):
        members = [s for s in by if clusters[s] == key]
        _scale_group(res, by, can_add, members, lim.max_sector_gross * nav, "sector")
    _scale_group(res, by, can_add, list(by), lim.max_gross * nav, "gross")
    for side in (1, -1):
        _cap_net(res, by, can_add, lim.max_net * nav, side)

    # 4. breaker / data restrictions: only risk-reducing moves
    for s, it in by.items():
        if breaker_state != ARMED or not can_add[s]:
            new = reducing_only(it.held, t[s])
            if new != t[s]:
                t[s] = new
                res.note(s, "breaker" if breaker_state != ARMED else "no_new_risk")

    # 5. order-size cap on risk-increasing moves
    for s, it in by.items():
        if t[s] == it.held or is_risk_reducing(it.held, t[s]):
            continue
        move = t[s] - it.held
        if not order_breaches(abs(move), it.price, it.avg_position, it.adv, nav, lim):
            continue
        step = min(lim.fat_finger_mult * it.avg_position, lim.max_order_notional * nav / it.price, lim.max_adv_frac * it.adv)
        q = _shrink_until(floor_lots(step * _sign(move), it.lot), it.lot,
                          lambda x, it=it: not order_breaches(abs(x), it.price, it.avg_position, it.adv, nav, lim))
        t[s] = it.held + q
        res.note(s, "order_size")

    # 6. end-state check (the gate's own predicate); revert risk-increasing moves if a portfolio limit breaks
    exposures = [(clusters[s], float(t[s]) * by[s].price) for s in by if t[s] != 0]
    if portfolio_breaches(exposures, nav, lim):
        for s, it in by.items():
            if t[s] != it.held and not is_risk_reducing(it.held, t[s]):
                t[s] = reducing_only(it.held, t[s])
                res.note(s, "revert")
    return res


def _scale_group(res: ConstrainResult, by: dict, can_add: dict, members: list[str], cap: float, why: str) -> None:
    t = res.targets
    fixed = flex = 0.0
    for s in members:
        if can_add[s]:
            flex += abs(float(t[s])) * by[s].price
        else:
            fixed += abs(float(by[s].held)) * by[s].price  # these can only shrink toward their held size
    if fixed + flex <= cap or flex == 0.0:
        return
    f = max(0.0, (cap - fixed) / flex) * SCALE_MARGIN
    for s in members:
        if can_add[s] and t[s] != 0:
            new = floor_lots(float(t[s]) * f, by[s].lot)
            if new != t[s]:
                t[s] = new
                res.note(s, why)


def _cap_net(res: ConstrainResult, by: dict, can_add: dict, cap: float, side: int) -> None:
    """Scale down the tradeable positions on `side` (1 long, -1 short) until net exposure on that side fits."""
    t = res.targets
    net = flex = 0.0
    for s in by:
        v = float(t[s] if can_add[s] else by[s].held) * by[s].price
        net += v
        if can_add[s] and _sign(t[s]) == side:
            flex += abs(v)
    excess = net * side - cap
    if excess <= 0.0 or flex == 0.0:
        return
    f = max(0.0, (flex - excess) / flex) * SCALE_MARGIN
    for s in by:
        if can_add[s] and _sign(t[s]) == side:
            new = floor_lots(float(t[s]) * f, by[s].lot)
            if new != t[s]:
                t[s] = new
                res.note(s, "net")

"""Hard risk limits (blueprint §2.1 layer 4 and §2.2), read from a config's `[risk]` table.

All exposure limits are fractions of NAV. The same values are meant to be enforced twice: by the
Python risk engine when it shapes targets, and by an independent pre-trade gate on every order
(Python `quant.risk.gate` now, the Node gateway from M3). `contracts/schemas/risk_limits.json`
is the shared shape.

Defaults are the owner's paper-trading thresholds (given 2026-12-12), using the value noted
where a range was given.
"""

from __future__ import annotations

from dataclasses import dataclass, field


UNKNOWN_SECTOR = "unknown"


def cluster_key(symbol: str, sector: str | None) -> str:
    """Sector bucket for the sector limit. An instrument with no sector is its own bucket, so a universe
    without sector tags is not silently capped at max_sector_gross in total."""
    if not sector or sector == UNKNOWN_SECTOR:
        return "symbol:" + symbol
    return sector


@dataclass(frozen=True)
class RiskLimits:
    enabled: bool = True  # False reproduces Milestone 1 behaviour exactly (no risk engine, no gate)

    # -- concentration (fractions of NAV) ---------------------------------------------------
    max_gross: float = 1.5  # owner: 100% cash accounts, 150-200% margin -> 1.5 (cash markets set 1.0)
    max_net: float = 1.0  # blueprint default
    max_symbol_gross: float = 0.15  # owner: 10-15%
    # Per-symbol overrides of max_symbol_gross, e.g. {"BTC": 0.40} (owner, 2026-12-13: BTC is the core crypto holding).
    symbol_caps: dict = field(default_factory=dict)
    max_sector_gross: float = 0.35  # blueprint default (owner gave no sector limit)
    # Risk of one position at a stop k daily sigmas away: |qty| * px * sigma_daily * stop_k <= this * NAV.
    max_position_risk: float = 0.01  # owner: 0.5-1.0% "risk per trade"
    stop_k: float = 2.0

    # -- order size (fat finger) --------------------------------------------------------------
    fat_finger_mult: float = 2.0  # owner: order qty <= 2x the normal vol-targeted (average) position
    max_order_notional: float = 0.30  # hard notional cap: a full reversal of a max-size symbol position
    max_adv_frac: float = 0.01  # blueprint: order qty <= 1% of 20-day ADV

    # -- order flow ---------------------------------------------------------------------------
    max_orders_per_min: int = 10  # owner: 5-10 per strategy
    duplicate_window_s: float = 5.0  # owner: identical orders within 5 s are blocked
    throttle_halt_mult: float = 3.0  # attempts > this x the rate in one minute => halt the strategy (runaway loop)

    # -- market data --------------------------------------------------------------------------
    max_data_age_s: float = 10.0  # owner: 5-10 s since the last tick (in backtests: since the decision's bar close)
    max_spread_bps: float = 50.0  # owner: full bid-ask spread > 0.5% => reject

    # -- circuit breakers (fractions of NAV) --------------------------------------------------
    daily_soft_loss: float = 0.02  # blueprint: no new risk for the rest of the session
    daily_hard_loss: float = 0.03  # owner: 2-3% hard halt -> flatten all and halt
    weekly_loss: float = 0.06  # blueprint default (owner gave none)
    max_drawdown: float = 0.10  # owner: 8-10% from the high-water mark -> halt for review
    # Backtests have no operator: a latched halt is re-armed after this many sessions, as if
    # reviewed. Re-arming rebases the high-water mark to the NAV at that point.
    simulated_rearm_sessions: int = 5

    @classmethod
    def from_dict(cls, d: dict) -> "RiskLimits":
        unknown = set(d) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"unknown risk config keys: {sorted(unknown)}")
        kw = {}
        for k, v in d.items():
            if k == "symbol_caps":
                kw[k] = {str(s): float(c) for s, c in sorted(v.items())}
                continue
            ftype = cls.__dataclass_fields__[k].type
            kw[k] = bool(v) if ftype == "bool" else int(v) if ftype == "int" else float(v)
        lim = cls(**kw)
        lim.validate()
        return lim

    def validate(self) -> None:
        for name in ("max_gross", "max_net", "max_symbol_gross", "max_sector_gross", "max_position_risk", "stop_k",
                     "fat_finger_mult", "max_order_notional", "max_adv_frac", "duplicate_window_s", "throttle_halt_mult",
                     "max_data_age_s", "max_spread_bps", "daily_soft_loss", "daily_hard_loss", "weekly_loss", "max_drawdown"):
            if getattr(self, name) <= 0:
                raise ValueError(f"risk.{name} must be positive")
        if self.max_orders_per_min < 1 or self.simulated_rearm_sessions < 1:
            raise ValueError("risk.max_orders_per_min and risk.simulated_rearm_sessions must be >= 1")
        if self.daily_soft_loss > self.daily_hard_loss:
            raise ValueError("risk.daily_soft_loss must not exceed risk.daily_hard_loss")
        if self.max_symbol_gross > self.max_gross:
            raise ValueError("risk.max_symbol_gross must not exceed risk.max_gross")
        for s, c in self.symbol_caps.items():
            if not 0 < c <= self.max_gross:
                raise ValueError(f"risk.symbol_caps.{s} must be in (0, max_gross]")

    def symbol_cap(self, symbol: str | None) -> float:
        return self.symbol_caps.get(symbol, self.max_symbol_gross) if symbol is not None else self.max_symbol_gross

    def to_dict(self) -> dict:
        d = {k: getattr(self, k) for k in self.__dataclass_fields__ if k != "symbol_caps"}
        if self.symbol_caps:  # only when set, so existing configs keep their hashes
            d["symbol_caps"] = dict(sorted(self.symbol_caps.items()))
        return d

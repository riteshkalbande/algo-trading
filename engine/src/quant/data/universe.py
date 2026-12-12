"""Instrument universe, read from TOML."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path


@dataclass(frozen=True)
class Instrument:
    symbol: str
    asset_class: str = "etf"
    sector: str = "unknown"
    currency: str = "USD"
    multiplier: Decimal = Decimal(1)
    lot_size: Decimal = Decimal(1)
    tick_size: Decimal = Decimal("0.01")
    half_spread_bps: Decimal | None = None  # None -> cost model default
    description: str = ""
    data_symbol: str | None = None  # vendor ticker when it differs (e.g. NIFTYBEES.NS, BTC-INR)
    fees: tuple[tuple[str, Decimal], ...] = ()  # per-instrument cost-model overrides, e.g. STT rates

    @property
    def fee_overrides(self) -> dict[str, Decimal]:
        return dict(self.fees)


@dataclass(frozen=True)
class Universe:
    name: str
    calendar: str
    currency: str
    instruments: tuple[Instrument, ...]
    volume_unit: str = "base"  # "base": volume in units traded; "quote": in currency (Yahoo crypto)
    holidays: frozenset = frozenset()

    @property
    def symbols(self) -> list[str]:
        return sorted(i.symbol for i in self.instruments)

    def get(self, symbol: str) -> Instrument:
        for i in self.instruments:
            if i.symbol == symbol:
                return i
        raise KeyError(symbol)

    def to_dict(self) -> dict:
        d = {
            "name": self.name,
            "calendar": self.calendar,
            "currency": self.currency,
            "volume_unit": self.volume_unit,
            "holidays": sorted(self.holidays),
            "instruments": [],
        }
        for i in sorted(self.instruments, key=lambda x: x.symbol):
            item = {
                "symbol": i.symbol, "asset_class": i.asset_class, "sector": i.sector, "currency": i.currency,
                "multiplier": i.multiplier, "lot_size": i.lot_size, "tick_size": i.tick_size,
                "half_spread_bps": i.half_spread_bps, "data_symbol": i.data_symbol,
            }
            if i.fees:
                item["fees"] = dict(i.fees)
            d["instruments"].append(item)
        return d


def _dec(v) -> Decimal | None:
    if v is None:
        return None
    return Decimal(str(v))


def load_universe(path: Path) -> Universe:
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    u = raw["universe"]
    instruments = []
    for item in raw.get("instrument", []):
        instruments.append(
            Instrument(
                symbol=item["symbol"],
                asset_class=item.get("asset_class", "etf"),
                sector=item.get("sector", "unknown"),
                currency=item.get("currency", u.get("currency", "USD")),
                multiplier=_dec(item.get("multiplier", 1)),
                lot_size=_dec(item.get("lot_size", 1)),
                tick_size=_dec(item.get("tick_size", "0.01")),
                half_spread_bps=_dec(item.get("half_spread_bps")),
                description=item.get("description", ""),
                data_symbol=item.get("data_symbol"),
                fees=tuple(sorted((str(k), _dec(v)) for k, v in item.get("fees", {}).items())),
            )
        )
    if len({i.symbol for i in instruments}) != len(instruments):
        raise ValueError(f"duplicate symbols in {path}")
    volume_unit = u.get("volume_unit", "base")
    if volume_unit not in ("base", "quote"):
        raise ValueError("universe.volume_unit must be 'base' or 'quote'")
    holidays = frozenset()
    if u.get("holidays_file"):
        from .calendars import read_holidays

        holidays = read_holidays(Path(path).parent / u["holidays_file"])
    return Universe(u["name"], u.get("calendar", "XNYS"), u.get("currency", "USD"), tuple(instruments), volume_unit, holidays)

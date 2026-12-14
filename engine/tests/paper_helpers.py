"""A day-by-day paper-trading loop on synthetic data: engine + gateway + simulated venue in one process,
on a manual clock. The data directory grows one session per day, as a vendor refresh would."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from quant.data.calendars import get_calendar
from quant.runtime.bus import ChaosBus, SqliteBus
from quant.runtime.paper import PaperConfig, PaperRunner, build_gateway, init_paper
from quant.runtime.scenarios import ManualClock

from .helpers import ENGINE, synth_dataset

UNIVERSE = ENGINE / "config" / "universe_synthetic.toml"
SYMBOLS = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]

STRATEGY = """
[run]
name = "A_trend_synthetic_paper"
universe = "{universe}"
data_dir = "{data}"
start = "2001-03-01"
initial_capital = "100000"
fill = "next_open"
seed = 7

[sizing]
vol_target = 0.15

[costs]
borrow_rate_annual = "0"
margin_rate_annual = "0"

[risk]
enabled = true
max_gross = 1.5
max_symbol_gross = 0.15
max_orders_per_min = 10

[portfolio]
vol_control = true
"""

PAPER = """
[paper]
strategy_config = "{strategy}"
state_dir = "{state}"
broker = "sim"
initial_capital = "100000"
ack_wait_s = 5
snapshot_wait_s = 5

[gateway]
watchdog_timeout_s = 5
reconcile_interval_s = 30
"""


class PaperLoop:
    def __init__(self, root: Path, sessions: int = 700, seed: int = 7, chaos_bus: bool = False,
                 strategy_toml: str = STRATEGY, paper_extra: str = "") -> None:
        self.root = root
        self.full = synth_dataset(root, seed=seed, sessions=sessions, with_actions=False)
        self.live = root / "live"
        self.live.mkdir()
        self.rows = {s: (self.full / f"{s}.csv").read_text(encoding="utf-8").splitlines() for s in SYMBOLS}
        self.cal = get_calendar("XNYS")
        strat = root / "strategy.toml"
        strat.write_text(strategy_toml.format(universe=UNIVERSE.as_posix(), data=self.live.as_posix()), encoding="utf-8")
        paper = root / "paper.toml"
        paper.write_text(PAPER.format(strategy=strat.as_posix(), state=(root / "state").as_posix()) + paper_extra,
                         encoding="utf-8")
        self.pcfg = PaperConfig.load(paper)
        self.sessions = sorted(dt.date.fromisoformat(r[:10]) for r in self.rows[SYMBOLS[0]][1:])
        self.clock = ManualClock(dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc))
        self.bus = SqliteBus(root / "bus.sqlite", now=self.clock.epoch)
        if chaos_bus:
            self.bus = ChaosBus(self.bus)
        self.publish_until(self.sessions[-40])
        init_paper(self.pcfg, self.clock())
        self.start_gateway()
        self.runner = PaperRunner(self.pcfg, self.bus, self.clock, wait=self.wait)
        self.results = []

    def start_gateway(self, broker=None) -> None:
        """(Re)start the gateway: its OMS comes back from the ledger; the venue (if given) survives."""
        self.gw = build_gateway(self.pcfg, self.bus, self.clock, broker=broker)
        self.gw.start(self.clock())

    def publish_until(self, day: dt.date) -> None:
        """The vendor refresh: bars up to `day` (inclusive) appear in the live directory."""
        for s, lines in self.rows.items():
            keep = [lines[0]] + [ln for ln in lines[1:] if ln[:10] <= day.isoformat()]
            (self.live / f"{s}.csv").write_text("\n".join(keep) + "\n", encoding="utf-8", newline="\n")
        self.clock.t = max(self.clock.t, self.cal.close_utc(day) + dt.timedelta(hours=2))

    def wait(self, seconds: float) -> None:
        self.clock.advance(seconds)
        self.gw.step(self.clock())

    def day(self, day: dt.date, **kw):
        self.publish_until(day)
        for _ in range(3):
            self.wait(1)
        res = self.runner.decide(**kw)
        for _ in range(3):
            self.wait(1)
        self.results.append(res)
        return res

    def paper_days(self, n: int) -> list[dt.date]:
        i = self.sessions.index(self.sessions[-40])
        return self.sessions[i:i + n]

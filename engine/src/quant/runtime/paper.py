"""Paper trading runtime (Milestone 3): the unchanged strategy code, fed by the real paper account.

Daily cycle, after a session's close and a data refresh (`quant paper decide`):

  1. ask the gateway for a reconciled account snapshot (cash + positions); refuse to decide on anything else
  2. copy the bars into a content-addressed snapshot (`<state>/snapshots/<hash>/`), so the decision can be
     replayed byte-for-byte later (the nightly parity job does exactly that)
  3. replay the backtest engine from the paper start to the last complete session with a ReplayBroker:
     at every paper session's close it loads the account's actual cash and positions, so breakers, sizing,
     buffering and risk constraints see what the paper account really held. The strategy, sizing, risk and
     gate code are the backtest's own (unchanged); only the broker is swapped.
  4. the final session's orders become OrderCommands on cmd.orders (deterministic client_order_ids: a re-run
     of the same decision cannot double an order); the decision, its full record and the account row it used
     go to the hash-chained ledger
  5. publish them under an engine lease, beating `hb:engine` from the wait loop (the gateway's watchdog cancels
     working orders if the engine dies while its orders are in flight); wait for the verdicts; release.

The engine process never holds broker credentials; it only talks to the bus.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shutil
import time
import tomllib
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Callable

from ..backtest.config import BacktestConfig, load_config
from ..backtest.engine import BacktestEngine, BacktestResult
from ..core.hashing import hash_obj, short_id, uuid_from
from ..core.money import ZERO, dec_str
from ..core.schema import validate
from ..data.bars import MarketData
from ..data.calendars import get_calendar
from ..data.loader import load_market_data
from ..data.snapshot import snapshot_hash
from ..execution.costs import trade_cost
from ..execution.simbroker import SimBroker
from ..oms.ledger import Ledger
from ..oms.oms import OrderManager, iso
from ..oms import states as S
from ..risk.gate import PreTradeGate
from ..risk.limits import RiskLimits
from ..strategies.riskband import RiskBandStrategy
from ..strategies.trendline.adapter import TrendlineEngineStrategy
from ..strategies.statarb import StatArbStrategy
from ..strategies.trend import TrendStrategy
from .bus import CMD_ORDERS, CTL_SYSTEM, EVT_ACCOUNT, EVT_ORDERS, EVT_RISK, Bus, SqliteBus
from .feed import BarFeed
from .gateway import HB_ENGINE, LEASE_KEY, Gateway, GatewayConfig

UTC = dt.timezone.utc
ENGINE_GROUP = "engine"


class PaperError(RuntimeError):
    pass


# -- configuration ---------------------------------------------------------------------------------
@dataclass(frozen=True)
class PaperConfig:
    path: Path
    strategy_config: Path
    state_dir: Path
    broker: str = "sim"  # sim | ib
    initial_capital: Decimal = Decimal("100000")  # sim venue only; IB uses the paper account's own cash
    preset: str | None = None
    data_dir: Path | None = None
    gateway: GatewayConfig = GatewayConfig()
    ib: dict = field(default_factory=dict)
    limits: dict = field(default_factory=dict)  # gateway gate overrides of the strategy config's [risk] values
    ack_wait_s: float = 60.0
    snapshot_wait_s: float = 60.0
    redis_url: str | None = None  # optional Redis Streams bus; default: <state_dir>/bus.sqlite

    @classmethod
    def load(cls, path: Path, allow_onedrive: bool = False) -> "PaperConfig":
        path = Path(path).resolve()
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        p = raw.get("paper", {})
        base = path.parent
        state_dir = Path(p["state_dir"])
        if not state_dir.is_absolute():
            state_dir = (base / state_dir).resolve()
        if not allow_onedrive and "onedrive" in str(state_dir).lower():
            raise PaperError(f"state_dir {state_dir} is inside OneDrive: run the paper system from a local folder "
                             "(file locks and sync break the ledger and the bus; blueprint section 5.6)")
        if p.get("broker", "sim") not in ("sim", "ib"):
            raise PaperError("paper.broker must be 'sim' or 'ib'")
        data_dir = p.get("data_dir")
        return cls(
            path=path, strategy_config=(base / p["strategy_config"]).resolve(), state_dir=state_dir,
            broker=p.get("broker", "sim"), initial_capital=Decimal(str(p.get("initial_capital", "100000"))),
            preset=p.get("preset"), data_dir=(base / data_dir).resolve() if data_dir else None,
            gateway=GatewayConfig.from_dict(raw.get("gateway", {})), ib=dict(raw.get("ib", {})),
            limits=dict(raw.get("limits", {})), ack_wait_s=float(p.get("ack_wait_s", 60)),
            snapshot_wait_s=float(p.get("snapshot_wait_s", 60)), redis_url=p.get("redis_url"),
        )

    def strategy(self, end: dt.date | None = None, start: dt.date | None = None,
                 data_dir: Path | None = None) -> BacktestConfig:
        ov: dict = {}
        if self.preset:
            ov["preset"] = self.preset
        dd = data_dir or self.data_dir
        if dd is not None:
            ov["data_dir"] = str(dd)
        if end is not None:
            ov["end"] = end.isoformat()
        if start is not None:
            ov["start"] = start.isoformat()
        return load_config(self.strategy_config, ov)

    def gate_limits(self, cfg: BacktestConfig) -> RiskLimits:
        d = {k: v for k, v in cfg.risk.to_dict().items()}
        d.update(self.limits)
        d["enabled"] = True
        return RiskLimits.from_dict(d)


def strategy_identity(pcfg: PaperConfig) -> str:
    """Hash of what decides: the strategy config (resolved, minus run dates) and the preset."""
    cfg = pcfg.strategy()
    r = cfg.resolved()
    r["run"] = {k: v for k, v in r["run"].items() if k not in ("start", "end", "initial_capital")}
    return hash_obj({"resolved": r, "preset": pcfg.preset})


# -- paper state ------------------------------------------------------------------------------------
class PaperState:
    def __init__(self, state_dir: Path) -> None:
        self.dir = Path(state_dir)
        self.file = self.dir / "paper.json"

    def exists(self) -> bool:
        return self.file.exists()

    def load(self) -> dict:
        if not self.file.exists():
            raise PaperError(f"no paper state in {self.dir}: run `quant paper init` first")
        return json.loads(self.file.read_text(encoding="utf-8"))

    def save(self, d: dict) -> None:
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1, sort_keys=True), encoding="utf-8", newline="\n")
        os.replace(tmp, self.file)

    @property
    def ledger(self) -> Ledger:
        return Ledger(self.dir / "ledger")

    @property
    def bus_path(self) -> Path:
        return self.dir / "bus.sqlite"

    @property
    def baseline_file(self) -> Path:
        return self.dir / "baseline.json"


def init_paper(pcfg: PaperConfig, now: dt.datetime | None = None) -> dict:
    st = PaperState(pcfg.state_dir)
    if st.exists():
        raise PaperError(f"{pcfg.state_dir} already holds a paper run; use a new state_dir for a new run")
    pcfg.state_dir.mkdir(parents=True, exist_ok=True)
    cfg = pcfg.strategy()
    d = {"strategy_config": str(pcfg.strategy_config), "strategy_identity": strategy_identity(pcfg),
         "preset": pcfg.preset, "broker": pcfg.broker, "currency": cfg.universe.currency, "start": None,
         "created": iso(now or dt.datetime.now(UTC)), "strategy_name": cfg.run.name}
    st.save(d)
    if pcfg.broker == "sim":
        st.baseline_file.write_text("{}", encoding="utf-8")
    return d


# -- account history and the replay broker -----------------------------------------------------------
@dataclass(frozen=True)
class AccountRow:
    session: dt.date
    cash: Decimal
    positions: dict


class AccountHistory:
    """Cash and positions at each paper session's close. Sessions without a recorded snapshot (the PC was
    off) are derived from the previous snapshot plus the fills booked since, and flagged."""

    def __init__(self, rows: list[AccountRow], fills: list[dict]) -> None:
        self.rows = {}
        for r in rows:  # the last row recorded for a session wins (a re-run of that session's decision)
            self.rows[r.session] = r
        self.fills = sorted(fills, key=lambda f: (f["session"] or "", f["exec_id"]))
        self.derived: set[dt.date] = set()

    @classmethod
    def from_ledger(cls, ledger: Ledger, until_row: str | None = None) -> "AccountHistory":
        rows = []
        for r in ledger.rows("accounts"):
            rows.append(AccountRow(dt.date.fromisoformat(r["session"]), Decimal(r["cash"]),
                                   {k: Decimal(v) for k, v in r["positions"].items()}))
            if until_row is not None and r["row_hash"] == until_row:
                break
        return cls(rows, list(ledger.rows("fills")))

    def state_at(self, session: dt.date) -> AccountRow:
        if session in self.rows:
            return self.rows[session]
        prior = [s for s in self.rows if s < session]
        if not prior:
            raise PaperError(f"no account snapshot at or before {session}")
        base = self.rows[max(prior)]
        cash, pos = base.cash, dict(base.positions)
        for f in self.fills:
            fs = dt.date.fromisoformat(f["session"]) if f.get("session") else None
            if fs is None or not (base.session < fs <= session):
                continue
            q, px, fee = Decimal(f["qty"]), Decimal(f["px"]), Decimal(f["fee"])
            signed = q if f["side"] == "BUY" else -q
            pos[f["symbol"]] = pos.get(f["symbol"], ZERO) + signed
            cash -= signed * px + fee
        self.derived.add(session)
        return AccountRow(session, cash, {k: v for k, v in pos.items() if v != 0})


class ReplayBroker(SimBroker):
    """SimBroker before the paper start (nothing trades then: run.start is the paper start); from the paper
    start on, every session close loads the paper account's actual state, and orders are never simulated:
    the real ones went to the venue."""

    def __init__(self, cash: Decimal, costs, history: AccountHistory, start: dt.date) -> None:
        super().__init__(cash, costs)
        self.history = history
        self.start = start
        self._paper = False

    def begin_close(self, session: dt.date) -> None:
        self._paper = session >= self.start
        if self._paper:
            st = self.history.state_at(session)
            self.cash = st.cash
            self.positions = {k: v for k, v in sorted(st.positions.items()) if v != 0}
            self.tds_receivable = {}

    def fill_pending(self, order_type, session, bars, ts):
        if session >= self.start:
            self.pending = [o for o in self.pending if o.order_type != order_type]
            return []
        return super().fill_pending(order_type, session, bars, ts)

    def accrue(self, closes, days):
        if self._paper:
            return ZERO, ZERO
        return super().accrue(closes, days)


def build_strategies(cfg: BacktestConfig, data: MarketData):
    """The same construction as quant.backtest.runner.run_backtest (Strategies A, B, M, T; H is research-only)."""
    ppy = get_calendar(data.calendar_name).periods_per_year
    if cfg.horizon is not None:
        raise PaperError("Strategy H failed its pre-registered test and is not paper-traded")
    strategy = TrendStrategy(cfg.trend, periods_per_year=ppy) if "A_trend" in cfg.run.sleeves else None
    if cfg.riskband is not None:
        onchain = None
        if cfg.riskband.source == "coinmetrics":
            from ..data.coinmetrics import load as load_onchain

            path = cfg.data_dir.parent / cfg.riskband.onchain_file
            onchain = load_onchain(path)
            if cfg.run.end is not None:
                onchain = {d: r for d, r in onchain.items() if d <= cfg.run.end}
            cfg = replace(cfg, calibration={"onchain_file": cfg.riskband.onchain_file,
                                            "onchain_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
        strategy = RiskBandStrategy(cfg.riskband, onchain)
    if cfg.trendline is not None:
        strategy = TrendlineEngineStrategy(cfg.trendline, cfg.universe, cfg.sizing.allow_short, cfg.run.fill)
    statarb = StatArbStrategy(cfg.statarb, periods_per_year=ppy) if cfg.statarb is not None else None
    return cfg, strategy, statarb


def replay(cfg: BacktestConfig, history: AccountHistory, start: dt.date, end: dt.date) -> tuple[BacktestEngine, BacktestResult]:
    data = load_market_data(cfg.data_dir, cfg.universe, end=end)
    cfg, strategy, statarb = build_strategies(cfg, data)
    st0 = history.state_at(start)
    broker = ReplayBroker(st0.cash, cfg.costs, history, start)
    run = replace(cfg.run, start=start, end=end)
    ppy = get_calendar(data.calendar_name).periods_per_year
    regime_key = hash_obj({"data": snapshot_hash(data), "regime": cfg.regime.to_dict(), "benchmark": cfg.run.benchmark,
                           "ppy": ppy, "end": end})
    eng = BacktestEngine(data, cfg.universe, strategy, cfg.sizing, broker, run, cfg.risk, cfg.portfolio, statarb=statarb,
                         regime=cfg.regime, regime_key=regime_key, trend_symbols=list(cfg.trend.symbols) or None,
                         decide_on_last=True)
    return eng, eng.run()


# -- data snapshots -----------------------------------------------------------------------------------
def snapshot_data(cfg: BacktestConfig, root: Path) -> tuple[str, Path]:
    """Copy the files a decision reads into `<root>/<sha256>/`; returns (hash, data_dir inside it)."""
    files: list[tuple[str, Path]] = []
    for sym in cfg.universe.symbols:
        for name in (f"{sym}.csv", f"{sym}.actions.csv"):
            p = cfg.data_dir / name
            if p.exists():
                files.append((f"{cfg.data_dir.name}/{name}", p))
    if cfg.riskband is not None and cfg.riskband.source == "coinmetrics":
        files.append((cfg.riskband.onchain_file, cfg.data_dir.parent / cfg.riskband.onchain_file))
    h = hashlib.sha256()
    for rel, p in sorted(files):
        h.update(rel.encode() + b"\0" + p.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    digest = h.hexdigest()
    dest = Path(root) / digest
    if not dest.exists():
        tmp = Path(root) / (digest + ".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        for rel, p in files:
            out = tmp / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, out)
        os.replace(tmp, dest)
    return digest, dest / cfg.data_dir.name


def last_complete_session(data: MarketData, now: dt.datetime, holidays=None) -> dt.date:
    cal = get_calendar(data.calendar_name, holidays)
    done = [s for s in data.sessions() if cal.close_utc(s) <= now]
    if not done:
        raise PaperError("no complete session in the data")
    return done[-1]


# -- heartbeat ------------------------------------------------------------------------------------------
class Heartbeat:
    """Writes hb:engine (TTL = the watchdog timeout). Beaten from the engine's own wait loop, not a side thread,
    so a stuck main loop stops the heartbeat and the watchdog sees it."""

    def __init__(self, bus: Bus, ttl_s: float, clock: Callable[[], dt.datetime] | None = None) -> None:
        self.bus, self.ttl = bus, ttl_s
        self.clock = clock or (lambda: dt.datetime.now(UTC))

    def beat(self) -> None:
        self.bus.set(HB_ENGINE, {"schema_version": 1, "service": "engine", "ts": iso(self.clock()), "pid": os.getpid()},
                     ttl_s=self.ttl)

    def start(self) -> None:
        self.beat()

    def stop(self) -> None:
        pass


# -- the decision ----------------------------------------------------------------------------------------
@dataclass
class DecideResult:
    session: dt.date
    decision_id: str
    commands: list[dict]
    verdicts: dict[str, str]
    record: dict
    account: dict
    data_snapshot: str
    breaker: str | None
    skipped: str | None = None


class PaperRunner:
    def __init__(self, pcfg: PaperConfig, bus: Bus, clock: Callable[[], dt.datetime] | None = None,
                 wait: Callable[[float], None] | None = None) -> None:
        """`wait(seconds)` is how the runner idles while it waits for the gateway: time.sleep in production;
        tests pass a function that steps an in-process gateway."""
        self.pcfg = pcfg
        self.bus = bus
        self.clock = clock or (lambda: dt.datetime.now(UTC))
        self.wait = wait or time.sleep
        self.state = PaperState(pcfg.state_dir)
        self.ledger = self.state.ledger
        for stream in (EVT_ACCOUNT, EVT_ORDERS):
            bus.ensure_group(stream, ENGINE_GROUP, "$")

    # ---------------------------------------------------------------------------------------------
    def decide(self, retry: str = "", heartbeat: Heartbeat | None = None) -> DecideResult:
        st = self.state.load()
        if st["strategy_identity"] != strategy_identity(self.pcfg):
            raise PaperError("the strategy config changed since `paper init`: paper results would mix two strategies. "
                             "Start a new paper run (new state_dir) for the new config.")
        now = self.clock()
        cfg = self.pcfg.strategy()
        live = load_market_data(cfg.data_dir, cfg.universe)
        session = last_complete_session(live, now, cfg.universe.holidays or None)
        start = dt.date.fromisoformat(st["start"]) if st["start"] else session
        if session < start:
            raise PaperError(f"latest complete session {session} is before the paper start {start}")

        self._hb = heartbeat or Heartbeat(self.bus, self.pcfg.gateway.watchdog_timeout_s, clock=self.clock)
        return self._decide(st, cfg, session, start, retry, now)

    def _decide(self, st: dict, cfg: BacktestConfig, session: dt.date, start: dt.date, retry: str,
                now: dt.datetime) -> DecideResult:
        acct = self.request_snapshot()
        if not acct["reconciled"]:
            raise PaperError(f"account not reconciled ({acct['mismatches']}); no decision until it is")
        if acct.get("currency") and acct["currency"] != cfg.universe.currency:
            raise PaperError(f"account currency {acct['currency']} differs from the universe's {cfg.universe.currency}")
        foreign = sorted(set(acct["positions"]) - set(cfg.universe.symbols))
        if foreign:
            raise PaperError(f"the account holds symbols outside the strategy's universe: {foreign}")

        digest, snap_dir = snapshot_data(cfg, self.pcfg.state_dir / "snapshots")
        acct_row = {"session": session.isoformat(), "cash": acct["cash"], "positions": acct["positions"]}
        history = AccountHistory.from_ledger(self.ledger)
        history.rows[session] = AccountRow(session, Decimal(acct["cash"]),
                                           {k: Decimal(v) for k, v in acct["positions"].items()})
        cfg_snap = self.pcfg.strategy(end=session, start=start, data_dir=snap_dir)
        eng, res = replay(cfg_snap, history, start, session)
        if not res.decisions or res.decisions[-1]["session"] != session:
            raise PaperError(f"the engine took no decision on {session} (no fresh data?)")
        record = res.decisions[-1]
        weight_mode = cfg.riskband is not None or cfg.trendline is not None
        commands = []
        for o in sorted(eng.broker.pending, key=lambda x: x.client_order_id):
            coid = o.client_order_id if not retry else short_id(o.client_order_id, "retry", retry)
            inst = record["instruments"].get(o.symbol, {})
            latest = eng.view.latest(o.symbol)
            avg = inst.get("avg_position")
            cmd = {"schema_version": 1, "cmd_id": uuid_from("cmd", coid), "client_order_id": coid, "type": "NEW",
                   "symbol": o.symbol, "side": o.side, "qty": dec_str(o.qty), "order_type": o.order_type, "limit": None,
                   "tif": "OPG" if o.order_type == "MARKET_ON_OPEN" else "CLS", "strategy_id": o.strategy_id,
                   "decision_id": o.decision_id, "reduce_only": False, "session": session.isoformat(),
                   "risk_ref": {"price": dec_str(latest.close), "as_of": iso(latest.ts), "sigma_daily": o.sigma_daily,
                                "adv": o.adv, "avg_position": None if (weight_mode or avg is None) else abs(float(avg))}}
            validate(cmd, "order_command.json")
            commands.append(cmd)
        # Orders still working from an earlier decision would be doubled by this one. Working orders from this
        # very decision (a re-run) are fine: their ids are the same, so the gateway treats them as one order.
        stray = sorted(set(acct.get("working_ids") or []) - {c["client_order_id"] for c in commands})
        if stray or (acct["working_orders"] and "working_ids" not in acct):
            raise PaperError(f"{len(stray) or acct['working_orders']} orders from an earlier decision are still "
                             "working at the venue: wait for them to fill or expire (or cancel them) first.")

        # Nothing is written before every check has passed.
        if st["start"] is None:
            st["start"] = start.isoformat()
            self.state.save(st)
        last = [r for r in self.ledger.rows("accounts") if r["session"] == acct_row["session"]]
        if last and {k: last[-1][k] for k in acct_row} == acct_row:
            row = last[-1]  # the same account state as the last run of this session
        else:
            row = self.ledger.append("accounts", {**acct_row, "snapshot_id": acct["snapshot_id"], "ts": iso(now)})

        breaker = (record.get("risk") or {}).get("breaker") or {}
        if breaker.get("trip") and breaker.get("state") in ("HALT", "FLATTEN_HALT"):
            msg = {"schema_version": 1, "event_id": uuid_from("breaker", record["decision_id"]), "kind": "BREAKER_TRIP",
                   "severity": "P1", "symbol": None, "ts": iso(now), "detail": {"source": "engine", **breaker}}
            validate(msg, "risk_event.json")
            self.bus.publish(EVT_RISK, msg)

        already = {r["decision_id"]: r for r in self.ledger.rows("decisions")}
        rec_hash = hash_obj(record)
        prev = already.get(record["decision_id"])
        if prev is None or prev["record_hash"] != rec_hash or retry:
            self.ledger.append("decisions", {
                "decision_id": record["decision_id"], "session": session.isoformat(), "ts": iso(now), "mode": "paper",
                "strategy_id": record["strategy_id"], "strategy_identity": st["strategy_identity"],
                "start": start.isoformat(), "data_snapshot": digest, "account_row": row["row_hash"],
                "record_hash": rec_hash, "record": record,
                "commands": [c["client_order_id"] for c in commands], "retry": retry or None})
        # Orders in flight: hold the engine lease and beat. If this process dies before releasing it, the
        # gateway's watchdog halts new risk and cancels what is working.
        self.bus.set(LEASE_KEY, {"ts": iso(self.clock()), "decision_id": record["decision_id"],
                                 "session": session.isoformat()})
        self._hb.start()
        try:
            for cmd in commands:
                self.bus.publish(CMD_ORDERS, cmd)
            verdicts = self.await_verdicts([c["client_order_id"] for c in commands])
        finally:
            self._hb.stop()
            self.bus.delete(LEASE_KEY)
        return DecideResult(session, record["decision_id"], commands, verdicts, record, acct, digest,
                            breaker.get("state"))

    # ---------------------------------------------------------------------------------------------
    def request_snapshot(self) -> dict:
        rid = uuid_from("snapreq", iso(self.clock()), str(time.monotonic_ns()))
        msg = {"schema_version": 1, "cmd_id": rid, "action": "SNAPSHOT_REQUEST", "actor": "engine", "reason": None,
               "strategy_id": None, "ts": iso(self.clock())}
        self.bus.publish(CTL_SYSTEM, msg)
        waited = 0.0
        while waited <= self.pcfg.snapshot_wait_s:
            for mid, m in self.bus.read(EVT_ACCOUNT, ENGINE_GROUP, "engine"):
                self.bus.ack(EVT_ACCOUNT, ENGINE_GROUP, [mid])
                if m.get("request_id") == rid:
                    validate(m, "account_snapshot.json")
                    return m
            self.wait(0.5)
            waited += 0.5
        raise PaperError("no account snapshot from the gateway: is `quant paper gateway` running?")

    def await_verdicts(self, coids: list[str]) -> dict[str, str]:
        want = set(coids)
        out: dict[str, str] = {}
        settled = {S.ACKED, S.PARTIALLY_FILLED, S.FILLED, S.REJECTED, S.CANCELED, S.EXPIRED}
        waited = 0.0
        while want - {c for c, s in out.items() if s in settled} and waited <= self.pcfg.ack_wait_s:
            for mid, m in self.bus.read(EVT_ORDERS, ENGINE_GROUP, "engine"):
                self.bus.ack(EVT_ORDERS, ENGINE_GROUP, [mid])
                if m["client_order_id"] in want:
                    out[m["client_order_id"]] = m["state"] if not m.get("reason") or m["state"] != S.REJECTED \
                        else f"REJECTED: {m['reason']}"
            if want - {c for c, s in out.items() if s.split(":")[0] in settled}:
                self._hb.beat()
                self.wait(0.5)
                waited += 0.5
            else:
                break
        for c in coids:
            out.setdefault(c, "NO_VERDICT")
        return out


# -- gateway factory ------------------------------------------------------------------------------------
def build_gateway(pcfg: PaperConfig, bus: Bus, clock: Callable[[], dt.datetime] | None = None,
                  broker=None) -> Gateway:
    st = PaperState(pcfg.state_dir)
    st.load()
    cfg = pcfg.strategy()
    uni = cfg.universe
    ledger = st.ledger
    feed = BarFeed(cfg.data_dir, uni, now=clock)
    if broker is None:
        broker = make_broker(pcfg, cfg, clock)
    baseline = {}
    if st.baseline_file.exists():
        baseline = {k: Decimal(v) for k, v in json.loads(st.baseline_file.read_text(encoding="utf-8")).items()}
    oms = OrderManager.restore(ledger, baseline)
    gate = PreTradeGate(pcfg.gate_limits(cfg), uni.symbols, {i.symbol: i.sector for i in uni.instruments},
                        {i.symbol: i.lot_size for i in uni.instruments})
    settle = (lambda: broker.settle(feed.next_bar)) if pcfg.broker == "sim" else None
    gw = Gateway(bus, broker, oms, gate, get_calendar(uni.calendar, uni.holidays or None), ledger, pcfg.gateway,
                 settle=settle, price_fn=feed.last_close)
    return gw


def capture_baseline(pcfg: PaperConfig, gw: Gateway) -> None:
    """First gateway start on a real paper account: whatever it already holds is the baseline (positions the
    OMS did not create). Written once; later starts reuse it."""
    st = PaperState(pcfg.state_dir)
    if st.baseline_file.exists() or gw.account is None:
        return
    base = {k: dec_str(Decimal(v)) for k, v in sorted(gw.account.positions.items())}
    st.baseline_file.write_text(json.dumps(base, sort_keys=True), encoding="utf-8")
    gw.oms.baseline = {k: Decimal(v) for k, v in base.items()}
    gw.reconcile_due = True


def make_broker(pcfg: PaperConfig, cfg: BacktestConfig, clock=None):
    if pcfg.broker == "sim":
        from ..brokers.sim import SimExchange

        uni, costs = cfg.universe, cfg.costs

        def fee(symbol, qty, px, is_sell, sigma, adv, session):
            inst = uni.get(symbol)
            return trade_cost(costs, qty, px, is_sell, inst.half_spread_bps, sigma, adv, inst.fee_overrides or None,
                              costs.tds_applies(session)).total

        kw = {"clock": clock} if clock is not None else {}
        return SimExchange(cash=pcfg.initial_capital, currency=uni.currency, fee_model=fee,
                           state_path=pcfg.state_dir / "sim_exchange.json", **kw)
    from ..brokers.ib import IBAdapter

    return IBAdapter.from_config(pcfg.ib, cfg.universe)


def open_bus(pcfg: PaperConfig, now: Callable[[], float] | None = None):
    if pcfg.redis_url:
        from .bus import RedisBus

        return RedisBus(pcfg.redis_url)
    pcfg.state_dir.mkdir(parents=True, exist_ok=True)
    return SqliteBus(PaperState(pcfg.state_dir).bus_path, **({"now": now} if now else {}))

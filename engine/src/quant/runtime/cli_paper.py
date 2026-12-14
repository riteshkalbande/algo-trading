"""`quant paper ...`: the Milestone 3 paper-trading commands.

  init           create the state folder for a paper run (one strategy config per state folder)
  gateway        run the gateway service (broker connection, OMS, gate, watchdog, reconciler); keep it running
  decide         after the close and a data refresh: today's decision -> orders (exits when the gateway answered)
  status         halts, heartbeats, account, working orders, last decisions
  forecast       the latest decision's trend forecast per symbol (--symbol to pick one)
  halt / resume  operator controls (resume needs --reason)
  parity         nightly parity: replay every new decision and require byte-identical results
  verify-ledger  check every hash chain
  conformance    run the OMS conformance scenarios (contracts/scenarios) against the simulated venue
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import time

UTC = dt.timezone.utc


def add_parser(sub) -> None:
    p = sub.add_parser("paper", help="paper trading (Milestone 3): init, gateway, decide, status, halt, resume, parity")
    ps = p.add_subparsers(dest="paper_cmd", required=True)

    def cfg(x, required=True):
        x.add_argument("--config", required=required, help="paper config TOML (keep your real one outside the repo)")
        x.add_argument("--allow-onedrive", action="store_true", help=argparse_hidden())
        return x

    cfg(ps.add_parser("init")).set_defaults(fn=cmd_init)
    g = cfg(ps.add_parser("gateway"))
    g.add_argument("--poll", type=float, default=0.5)
    g.set_defaults(fn=cmd_gateway)
    d = cfg(ps.add_parser("decide"))
    d.add_argument("--retry", default="", help="resend today's decision under new order ids (after a watchdog cancel)")
    d.add_argument("--symbol", action="append", help="show only this symbol's forecast (repeatable)")
    d.set_defaults(fn=cmd_decide)
    f = cfg(ps.add_parser("forecast"))
    f.add_argument("--symbol", action="append", help="show only this symbol (repeatable)")
    f.set_defaults(fn=cmd_forecast)
    cfg(ps.add_parser("status")).set_defaults(fn=cmd_status)
    h = cfg(ps.add_parser("halt"))
    h.add_argument("--all", action="store_true", help="also cancel every working order")
    h.add_argument("--reason", default="operator halt")
    h.set_defaults(fn=cmd_halt)
    r = cfg(ps.add_parser("resume"))
    r.add_argument("--reason", required=True)
    r.set_defaults(fn=cmd_resume)
    pa = cfg(ps.add_parser("parity"))
    pa.add_argument("--full", action="store_true", help="re-verify every decision, not only new ones")
    pa.add_argument("--revisions", action="store_true", help="also replay on today's data to list vendor revisions")
    pa.set_defaults(fn=cmd_parity)
    cfg(ps.add_parser("verify-ledger")).set_defaults(fn=cmd_verify)
    ps.add_parser("conformance").set_defaults(fn=cmd_conformance)


def argparse_hidden():
    import argparse

    return argparse.SUPPRESS


def _load(a):
    from .paper import PaperConfig

    return PaperConfig.load(a.config, allow_onedrive=getattr(a, "allow_onedrive", False))


def cmd_init(a) -> int:
    from .paper import init_paper

    pcfg = _load(a)
    d = init_paper(pcfg)
    print(f"paper run initialised in {pcfg.state_dir}: strategy {d['strategy_name']} ({d['strategy_identity'][:12]}), "
          f"broker {d['broker']}")
    print("next: start `quant paper gateway --config ...` and keep it running; run `quant paper decide` after each close")
    return 0


def cmd_gateway(a) -> int:
    from ..brokers.base import NotPaperAccount
    from .paper import build_gateway, capture_baseline, open_bus

    pcfg = _load(a)
    bus = open_bus(pcfg)
    gw = build_gateway(pcfg, bus)
    now = lambda: dt.datetime.now(UTC)  # noqa: E731
    try:
        gw.start(now())
        capture_baseline(pcfg, gw)
        print(f"gateway up: broker {pcfg.broker}, connected={gw.connected}, halts={sorted(gw.halts) or 'none'}", flush=True)
        last = None
        while True:
            gw.step(now())
            state = (gw.connected, tuple(sorted(gw.halts)), len(gw.oms.working()))
            if state != last:
                print(f"{now():%Y-%m-%d %H:%M:%S}Z connected={state[0]} halts={list(state[1]) or 'none'} "
                      f"working={state[2]}", flush=True)
                last = state
            time.sleep(a.poll)
    except NotPaperAccount as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("gateway stopped (working orders stay at the broker; the next start reconciles them)")
        return 0
    finally:
        try:
            gw.broker.close()
        finally:
            bus.close()


def _trend_word(fc: float) -> str:
    if fc >= 10:
        return "strong uptrend"
    if fc >= 2:
        return "uptrend"
    if fc > -2:
        return "no clear trend"
    if fc > -10:
        return "downtrend"
    return "strong downtrend"


def print_forecasts(record: dict, symbols: list[str] | None = None) -> int:
    """The decision's per-symbol view: trend forecast (-20..+20, 10 = an average-strength trend), annualised vol,
    position held at the close and the target the orders move it to. Returns how many symbols were printed."""
    inst = record.get("instruments", {})
    wanted = {s.upper() for s in symbols} if symbols else None
    missing = sorted(wanted - set(inst)) if wanted else []
    print(f"forecasts at the {record['session']} close (-20 strong downtrend .. +20 strong uptrend; a trend signal, "
          "not a price target):")
    n = 0
    for sym in sorted(inst):
        if wanted and sym not in wanted:
            continue
        i, n = inst[sym], n + 1
        fc, sig = i.get("forecast"), i.get("sigma_ann")
        head = f"{fc:+6.1f}  {_trend_word(fc):16}" if fc is not None else f"{'n/a':>6}  {'(no forecast)':16}"
        vol = f"vol {sig * 100:4.0f} %/yr" if sig else "vol   n/a    "
        print(f"  {sym:12} {head} {vol}  held {i.get('held', '0'):>10} -> target {i.get('target', i.get('held', '0')):>10}")
    for sym in missing:
        print(f"  {sym:12} not in this strategy's universe")
    return n


def cmd_forecast(a) -> int:
    from .paper import PaperState

    pcfg = _load(a)
    rows = list(PaperState(pcfg.state_dir).ledger.rows("decisions"))
    if not rows:
        print("no decision yet: run `quant paper decide` first")
        return 1
    return 0 if print_forecasts(rows[-1]["record"], a.symbol) else 1


def cmd_decide(a) -> int:
    from .paper import PaperRunner, open_bus

    pcfg = _load(a)
    bus = open_bus(pcfg)
    try:
        res = PaperRunner(pcfg, bus).decide(retry=a.retry)
    finally:
        bus.close()
    print(f"decision {res.decision_id} for session {res.session} (data {res.data_snapshot[:12]}, breaker {res.breaker or 'n/a'})")
    print(f"account cash {res.account['cash']}, positions {res.account['positions'] or 'none'}")
    print_forecasts(res.record, a.symbol)
    if not res.commands:
        print("no orders")
    bad = 0
    for c in res.commands:
        v = res.verdicts.get(c["client_order_id"], "?")
        bad += not (v.startswith("ACKED") or v in ("FILLED", "PARTIALLY_FILLED"))
        print(f"  {c['side']:4} {c['qty']:>12} {c['symbol']:8} {c['order_type']:16} -> {v}")
    return 1 if bad else 0


def cmd_status(a) -> int:
    from ..oms.oms import OrderManager
    from .bus import EVT_ACCOUNT
    from .gateway import HALTS_KEY, HB_ENGINE, HB_GATEWAY, LEASE_KEY
    from .paper import PaperState, open_bus

    pcfg = _load(a)
    st = PaperState(pcfg.state_dir)
    info = st.load()
    bus = open_bus(pcfg)
    try:
        print(f"strategy {info['strategy_name']} | broker {info['broker']} | paper start {info['start'] or 'not yet'}")
        print(f"gateway heartbeat: {'alive' if bus.get(HB_GATEWAY) else 'MISSING'} | engine: "
              f"{'deciding' if bus.get(LEASE_KEY) else 'idle'} (hb {'alive' if bus.get(HB_ENGINE) else 'none'})")
        print(f"halts: {(bus.get(HALTS_KEY) or {}).get('halts') or 'none'}")
        snaps = bus.tail(EVT_ACCOUNT, 1)
        if snaps:
            s = snaps[-1][1]
            print(f"last account snapshot {s['ts']}: cash {s['cash']} positions {s['positions'] or 'none'} "
                  f"reconciled={s['reconciled']} working={s['working_orders']}")
    finally:
        bus.close()
    oms = OrderManager.restore(st.ledger)
    for r in oms.working():
        print(f"  working {r.client_order_id} {r.side} {r.qty} {r.symbol} {r.state} filled {r.filled_qty}")
    decisions = list(st.ledger.rows("decisions"))[-5:]
    for d in decisions:
        print(f"  decision {d['session']} {d['decision_id'][:8]} orders {len(d['commands'])}")
    return 0


def _control(a, action: str, reason: str | None) -> int:
    from ..core.hashing import uuid_from
    from ..oms.oms import iso
    from .bus import CTL_SYSTEM
    from .paper import open_bus

    pcfg = _load(a)
    bus = open_bus(pcfg)
    now = dt.datetime.now(UTC)
    msg = {"schema_version": 1, "cmd_id": uuid_from("ctl", action, iso(now)), "action": action, "actor": "operator-cli",
           "reason": reason, "strategy_id": None, "ts": iso(now)}
    bus.publish(CTL_SYSTEM, msg)
    bus.close()
    print(f"{action} sent (the gateway applies it on its next step; check with `quant paper status`)")
    return 0


def cmd_halt(a) -> int:
    return _control(a, "HALT_ALL" if a.all else "HALT_NEW", a.reason)


def cmd_resume(a) -> int:
    if not a.reason.strip():
        print("resume needs a written reason", file=sys.stderr)
        return 2
    return _control(a, "RESUME", a.reason)


def cmd_parity(a) -> int:
    from .parity import run_parity

    pcfg = _load(a)
    rep = run_parity(pcfg, full=a.full, revisions=a.revisions)
    print(f"parity: {rep['identical']}/{rep['checked']} new decisions identical ({rep['parity_pct']:.1f} %), "
          f"{rep['decisions']} decisions in total, {rep['skipped']} verified earlier")
    for m in rep["mismatches"]:
        print(f"  MISMATCH {m['session']}: " + "; ".join(m["diff"][:5]))
    for r in rep["revisions"]:
        print(f"  data revision would change {r['session']}: " + "; ".join(r["diff"][:3]))
    return 1 if rep["mismatches"] else 0


def cmd_verify(a) -> int:
    from .paper import PaperState

    pcfg = _load(a)
    counts = PaperState(pcfg.state_dir).ledger.verify_all()
    print(json.dumps(counts, indent=1, sort_keys=True))
    print("all hash chains intact")
    return 0


def cmd_conformance(a) -> int:
    from .scenarios import load_scenarios, run_scenario

    bad = 0
    for spec in load_scenarios():
        try:
            run_scenario(spec)
            print(f"PASS {spec['name']}")
        except AssertionError as e:
            bad += 1
            print(f"FAIL {spec['name']}: {e}")
    return 1 if bad else 0

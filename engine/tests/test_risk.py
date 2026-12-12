"""Milestone 2 risk engine: hand-computed fixtures, the property test from the M2 exit criteria
("no combination of signals can produce an order violating any limit"), and end-to-end checks."""

import dataclasses
import datetime as dt
import hashlib
import math
import random
import unittest
from decimal import Decimal
from pathlib import Path

from quant.backtest.runner import run_backtest
from quant.portfolio.allocator import PairCorrelationGuard, PortfolioConfig, SleeveConfig, allocate, kelly_vol_cap, vol_control_scale
from quant.portfolio.covariance import ledoit_wolf_cc, portfolio_vol, standardise, stressed_correlation
from quant.risk.breakers import ARMED, FLATTEN_HALT, HALT, NO_NEW_RISK, CircuitBreakers
from quant.risk.constrain import TargetInput, constrain_targets, floor_lots
from quant.risk.gate import ACCEPT, DUPLICATE, REJECT, THROTTLE, AccountState, MarketSnapshot, OrderRequest, PreTradeGate, is_risk_reducing
from quant.risk.limits import RiskLimits, cluster_key

from .helpers import TempDir, synth_config, synth_dataset

D = Decimal
T0 = dt.datetime(2024, 1, 2, 21, 0, tzinfo=dt.timezone.utc)
LIM = RiskLimits()


def lw_reference(rows):
    """Ledoit & Wolf (2003) constant-correlation intensity written straight from the paper, on raw covariances."""
    t, n = len(rows), len(rows[0])
    m = [sum(r[j] for r in rows) / t for j in range(n)]
    x = [[r[j] - m[j] for j in range(n)] for r in rows]
    s = [[sum(x[k][i] * x[k][j] for k in range(t)) / t for j in range(n)] for i in range(n)]
    r = [[s[i][j] / math.sqrt(s[i][i] * s[j][j]) for j in range(n)] for i in range(n)]
    rbar = sum(r[i][j] for i in range(n) for j in range(n) if i != j) / (n * (n - 1))
    f = [[s[i][i] if i == j else rbar * math.sqrt(s[i][i] * s[j][j]) for j in range(n)] for i in range(n)]
    pi = [[sum((x[k][i] * x[k][j] - s[i][j]) ** 2 for k in range(t)) / t for j in range(n)] for i in range(n)]
    pi_hat = sum(map(sum, pi))

    def theta(a, i, j):
        return sum((x[k][a] ** 2 - s[a][a]) * (x[k][i] * x[k][j] - s[i][j]) for k in range(t)) / t

    rho_hat = sum(pi[i][i] for i in range(n))
    for i in range(n):
        for j in range(n):
            if i != j:
                rho_hat += rbar / 2 * (math.sqrt(s[j][j] / s[i][i]) * theta(i, i, j) + math.sqrt(s[i][i] / s[j][j]) * theta(j, i, j))
    gamma = sum((f[i][j] - s[i][j]) ** 2 for i in range(n) for j in range(n))
    return max(0.0, min(1.0, (pi_hat - rho_hat) / gamma / t)), rbar


def correlated_rows(rng, t, n, common=0.6):
    rows = []
    for _ in range(t):
        z = rng.gauss(0, 1)
        rows.append([common * z + rng.gauss(0, 1) * (0.5 + 0.2 * j) + (rng.gauss(0, 3) if rng.random() < 0.03 else 0.0)
                     for j in range(n)])
    return rows


class CovarianceTest(unittest.TestCase):
    def test_ledoit_wolf_matches_paper_formula(self):
        rng = random.Random(3)
        for t, n in ((40, 3), (120, 5), (300, 4)):
            rows = correlated_rows(rng, t, n)
            est = ledoit_wolf_cc(rows)
            # standardising first is the same as the paper's formula applied to the correlation-scaled data
            ref_delta, ref_rbar = lw_reference(standardise(rows))
            self.assertAlmostEqual(est.delta, ref_delta, places=9)
            self.assertAlmostEqual(est.rbar, ref_rbar, places=12)
            self.assertTrue(0.0 <= est.delta <= 1.0)
            for i in range(n):
                self.assertEqual(est.matrix[i][i], 1.0)
                for j in range(n):
                    self.assertAlmostEqual(est.matrix[i][j], est.delta * (est.rbar if i != j else 1.0)
                                           + (1 - est.delta) * (est.sample[i][j] if i != j else 1.0), places=12)

    def test_more_data_means_less_shrinkage(self):
        rng = random.Random(5)
        rows = correlated_rows(rng, 2000, 6)
        self.assertLess(ledoit_wolf_cc(rows).delta, ledoit_wolf_cc(rows[:60]).delta)

    def test_degenerate_inputs(self):
        self.assertIsNone(ledoit_wolf_cc([[1.0, 2.0]] * 2))  # too few rows
        self.assertIsNone(ledoit_wolf_cc([[1.0, 0.1 * k] for k in range(10)]))  # constant column
        two = ledoit_wolf_cc([[float(k % 3), float(k % 5)] for k in range(30)])
        self.assertEqual(two.delta, 1.0)  # with 2 assets the target equals the sample

    def test_portfolio_vol_hand_values(self):
        self.assertAlmostEqual(portfolio_vol([0.5, 0.5], [0.2, 0.2], [[1, 0], [0, 1]]), math.sqrt(0.02), places=15)
        self.assertAlmostEqual(portfolio_vol([0.5, 0.5], [0.2, 0.2], [[1, 1], [1, 1]]), 0.2, places=15)
        self.assertAlmostEqual(portfolio_vol([0.5, -0.5], [0.2, 0.2], [[1, 1], [1, 1]]), 0.0, places=15)

    def test_stress_never_lowers_risk(self):
        rng = random.Random(9)
        for _ in range(300):
            n = rng.randint(2, 6)
            est = ledoit_wolf_cc(correlated_rows(rng, 80, n, common=rng.uniform(-0.5, 1.0)))
            w = [rng.uniform(-0.3, 0.3) for _ in range(n)]
            sig = [rng.uniform(0.05, 0.6) for _ in range(n)]
            base = portfolio_vol(w, sig, est.matrix)
            stressed = portfolio_vol(w, sig, stressed_correlation(est.matrix, w, 0.5))
            self.assertGreaterEqual(stressed, base - 1e-12)
        # a long/short hedge is assumed to work half as well: ρ = 0.8 -> 0.8 + 0.5·(−1 − 0.8) = −0.1
        self.assertAlmostEqual(stressed_correlation([[1, 0.8], [0.8, 1]], [0.5, -0.5], 0.5)[0][1], -0.1, places=15)


class AllocatorTest(unittest.TestCase):
    def test_kelly_cap_blueprint_example(self):
        self.assertAlmostEqual(kelly_vol_cap(1.0, 0.25, 0.5), 0.125, places=15)  # SR 1.0 -> 12.5 % vol cap
        self.assertEqual(kelly_vol_cap(-0.2, 0.25, 0.5), 0.0)
        self.assertIsNone(kelly_vol_cap(None, 0.25, 0.5))

    def test_single_sleeve_gets_the_portfolio_target(self):
        a = allocate(PortfolioConfig(), 0.15, ["A_trend"])["A_trend"]
        self.assertEqual((a.budget_share, a.vol_target, a.binding), (1.0, 0.15, "budget"))
        capped = PortfolioConfig(sleeves={"A_trend": SleeveConfig(0.4, 0.31)})
        a = allocate(capped, 0.15, ["A_trend"])["A_trend"]
        self.assertAlmostEqual(a.vol_target, 0.25 * 0.5 * 0.31, places=15)  # 3.9 %: Kelly binds
        self.assertEqual(a.binding, "kelly")

    def test_budgets_and_pair_cut(self):
        cfg = PortfolioConfig()
        out = allocate(cfg, 0.10, ["A_trend", "B_statarb"])
        self.assertAlmostEqual(out["A_trend"].budget_share, 0.40 / 0.65, places=15)
        self.assertAlmostEqual(out["B_statarb"].vol_target, 0.10 * 0.25 / 0.65, places=15)
        cut = allocate(cfg, 0.10, ["A_trend", "B_statarb"], cut_pairs={("A_trend", "B_statarb")})
        self.assertAlmostEqual(cut["A_trend"].budget_share, 0.7 * 0.40 / 0.65, places=15)

    def test_pair_guard_hysteresis(self):
        g = PairCorrelationGuard(0.6, 0.5)
        p = ("A_trend", "B_statarb")
        self.assertEqual(g.update({p: 0.55}), set())
        self.assertEqual(g.update({p: 0.61}), {p})
        self.assertEqual(g.update({p: 0.55}), {p})  # stays cut between the thresholds
        self.assertEqual(g.update({p: 0.49}), set())

    def test_vol_control(self):
        cfg = PortfolioConfig()
        self.assertEqual(vol_control_scale(0.17, 0.20, 0.15, cfg), 1.0)  # inside both triggers
        self.assertAlmostEqual(vol_control_scale(0.20, 0.20, 0.15, cfg), 0.75, places=15)  # σ_p > 1.2τ
        self.assertAlmostEqual(vol_control_scale(0.10, 0.25, 0.15, cfg), 0.15 / 0.2, places=15)  # stress > 1.5τ, /1.25


class BreakerTest(unittest.TestCase):
    def run_navs(self, navs, limits=LIM, start=dt.date(2024, 1, 1)):
        b = CircuitBreakers(limits)
        out = []
        for k, nav in enumerate(navs):
            out.append(b.on_close(start + dt.timedelta(days=k), nav))
        return b, out

    def test_daily_soft_rearms_next_session(self):
        _, st = self.run_navs([100.0, 97.9, 97.9])
        self.assertEqual([s.state for s in st], [ARMED, NO_NEW_RISK, ARMED])
        self.assertEqual(st[1].trip, "daily_soft")

    def test_daily_hard_flattens_then_latches_until_rearm(self):
        lim = RiskLimits(simulated_rearm_sessions=3)
        b, st = self.run_navs([100.0, 96.9, 97.0, 97.5, 98.0, 98.5], lim)
        self.assertEqual([s.state for s in st], [ARMED, FLATTEN_HALT, HALT, HALT, ARMED, ARMED])
        self.assertTrue(st[4].rearmed)
        self.assertEqual(b.trips["daily_hard"], 1)
        self.assertEqual(b.hwm, 98.5)  # rebased at re-arm (98.0), then a new high

    def test_max_drawdown_and_weekly(self):
        # 2.1 % a day: soft trips on day 1, the weekly breaker (−6 %) on day 3 (Wed)
        navs = [100.0 * 0.979 ** k for k in range(6)]
        _, st = self.run_navs(navs, start=dt.date(2024, 1, 1))  # Monday
        self.assertEqual(st[1].trip, "daily_soft")
        self.assertEqual(st[3].trip, "weekly")
        self.assertEqual(st[3].state, HALT)
        # a slow bleed over weeks trips the high-water-mark breaker, not the daily ones
        slow = [100.0 * (1 - 0.004) ** k for k in range(40)]
        b, st = self.run_navs(slow, RiskLimits(weekly_loss=0.5))
        trip_day = next(k for k, s in enumerate(st) if s.trip == "max_drawdown")
        self.assertLessEqual(slow[trip_day] / 100.0 - 1, -0.10)
        self.assertGreater(slow[trip_day - 1] / 100.0 - 1, -0.10)


def snap(price="100", sigma=0.01, adv=1e6, avg=100.0, as_of=T0, spread=None):
    return MarketSnapshot(as_of, D(price), sigma, adv, avg, spread)


def gate(limits=LIM, syms=("AAA", "BBB", "CCC"), sectors=None):
    sectors = sectors or {s: "equity" if s != "CCC" else "bonds" for s in syms}
    return PreTradeGate(limits, list(syms), sectors, {s: D(1) for s in syms})


def req(cid, sym, side, qty, ts=T0, sid="A_trend"):
    return OrderRequest(cid, sid, sym, side, D(qty), ts)


class GateTest(unittest.TestCase):
    acct = AccountState(D(1000000), {})
    mkt = {"AAA": snap(), "BBB": snap(), "CCC": snap()}

    def test_accepts_a_normal_order(self):
        v = gate().check(req("o1", "AAA", "BUY", 100), self.acct, self.mkt)
        self.assertEqual((v.action, v.reasons), (ACCEPT, ()))

    def test_each_limit_rejects(self):
        cases = {
            "FAT_FINGER_QTY": (req("a", "AAA", "BUY", 201), self.mkt),  # > 2 x avg 100
            "FAT_FINGER_NOTIONAL": (req("b", "AAA", "BUY", 200), {"AAA": snap(price="1600")}),  # 320k > 30 %
            "ADV_LIMIT": (req("c", "AAA", "BUY", 150), {"AAA": snap(adv=10000)}),  # > 1 % of 10k
            "SYMBOL_LIMIT": (req("d", "AAA", "BUY", 200), {"AAA": snap(price="800")}),  # 160k > 15 %
            "POSITION_RISK": (req("e", "AAA", "BUY", 200), {"AAA": snap(price="700", sigma=0.04)}),  # 140k·0.04·2 > 10k
            "STALE_DATA": (req("f", "AAA", "BUY", 10, ts=T0 + dt.timedelta(seconds=11)), self.mkt),
            "WIDE_SPREAD": (req("g", "AAA", "BUY", 10), {"AAA": snap(spread=51.0)}),
            "NOT_WHITELISTED": (req("h", "ZZZ", "BUY", 10), {"ZZZ": snap()}),
            "NO_MARKET_DATA": (req("i", "BBB", "BUY", 10), {}),
        }
        for reason, (o, mkt) in cases.items():
            v = gate().check(o, self.acct, mkt)
            self.assertEqual(v.action, REJECT, reason)
            self.assertIn(reason, v.reasons, reason)
        self.assertEqual(gate().check(req("j", "AAA", "BUY", "0"), self.acct, self.mkt).reasons, ("BAD_QTY",))

    def test_halt_rejects_new_risk_but_lets_reductions_through(self):
        acct = AccountState(D(1000000), {"AAA": D(500), "BBB": D(-50)}, HALT)
        g = gate()
        vs = g.check_batch([req("r1", "AAA", "SELL", 500), req("r2", "BBB", "BUY", 20), req("r3", "CCC", "BUY", 10),
                            req("r4", "BBB", "BUY", 100)], acct, self.mkt)
        self.assertEqual([v.action for v in vs], [ACCEPT, ACCEPT, REJECT, REJECT])
        self.assertTrue(vs[0].risk_reducing)  # 500 > fat finger, but closing is never blocked
        self.assertIn("HALTED", vs[2].reasons)
        self.assertIn("HALTED", vs[3].reasons)  # −30 + 100 flips to +70: new risk on the other side

    def test_idempotent_ids_and_duplicate_window(self):
        g = gate()
        self.assertEqual(g.check(req("x", "AAA", "BUY", 10), self.acct, self.mkt).action, ACCEPT)
        self.assertEqual(g.check(req("x", "AAA", "BUY", 10), self.acct, self.mkt).action, DUPLICATE)
        v = g.check(req("y", "AAA", "BUY", 10, ts=T0 + dt.timedelta(seconds=4)), self.acct,
                    {"AAA": snap(as_of=T0 + dt.timedelta(seconds=4))})
        self.assertIn("DUPLICATE_ORDER", v.reasons)
        v = g.check(req("z", "AAA", "BUY", 10, ts=T0 + dt.timedelta(seconds=6)), self.acct,
                    {"AAA": snap(as_of=T0 + dt.timedelta(seconds=6))})
        self.assertEqual(v.action, ACCEPT)

    def test_rate_limit_throttles_then_halts_a_runaway(self):
        g = gate(syms=tuple(f"S{k:02d}" for k in range(40)))
        vs = [g.check(req(f"o{k}", f"S{k:02d}", "BUY", 1, ts=T0 + dt.timedelta(seconds=k)), self.acct,
                      {f"S{k:02d}": snap(as_of=T0 + dt.timedelta(seconds=k))}) for k in range(40)]
        self.assertEqual([v.action for v in vs[:10]], [ACCEPT] * 10)
        self.assertEqual(vs[10].action, THROTTLE)
        self.assertIn("STRATEGY_HALTED", vs[30].reasons)  # 31st attempt inside a minute (> 3 x 10)
        later = T0 + dt.timedelta(minutes=5)
        v = g.check(req("late", "S00", "BUY", 1, ts=later), self.acct, {"S00": snap(as_of=later)})
        self.assertIn("STRATEGY_HALTED", v.reasons)  # stays halted until re-armed
        g.rearm_strategy("A_trend")
        v = g.check(req("late2", "S00", "BUY", 1, ts=later), self.acct, {"S00": snap(as_of=later)})
        self.assertEqual(v.action, ACCEPT)

    def test_basket_breaking_gross_rejects_only_the_increases(self):
        acct = AccountState(D(1000000), {"AAA": D(1400), "BBB": D(1400)})  # 280k gross, fine
        lim = RiskLimits(max_gross=0.3, max_sector_gross=1.0)
        mkt = {s: snap(avg=1000.0) for s in ("AAA", "BBB", "CCC")}
        vs = gate(lim).check_batch([req("a", "AAA", "SELL", 100), req("b", "CCC", "BUY", 500)], acct, mkt)
        self.assertEqual([v.action for v in vs], [ACCEPT, REJECT])  # 270k + 50k > 300k
        self.assertIn("GROSS_LIMIT", vs[1].reasons)

    def test_sector_and_net_limits(self):
        mkt = {s: snap(avg=1000.0) for s in ("AAA", "BBB", "CCC")}
        vs = gate().check_batch([req("a", "AAA", "BUY", 1000), req("b", "BBB", "BUY", 1000), req("c", "CCC", "BUY", 1000)],
                                self.acct, mkt)
        self.assertTrue(all(v.action == ACCEPT for v in vs))  # equity 200k, bonds 100k
        tight = RiskLimits(max_sector_gross=0.25)
        vs = gate(tight).check_batch([req("a", "AAA", "BUY", 1500), req("b", "BBB", "BUY", 1500), req("c", "CCC", "BUY", 500)],
                                     self.acct, mkt)
        self.assertTrue(all("SECTOR_LIMIT" in v.reasons for v in vs))  # equity 300k > 25 % of 1M
        vs = gate(RiskLimits(max_net=0.2)).check_batch([req("a", "AAA", "BUY", 1500), req("c", "CCC", "BUY", 1000)], self.acct, mkt)
        self.assertTrue(all("NET_LIMIT" in v.reasons for v in vs))  # net 250k > 20 %
        self.assertEqual(cluster_key("AAA", "unknown"), "symbol:AAA")
        self.assertEqual(cluster_key("AAA", "equity"), "equity")


class ConstrainTest(unittest.TestCase):
    def item(self, sym, held, proposed, price=100.0, sigma=0.01, avg=1000.0, adv=1e7, sector="equity", lot="1", fresh=True):
        return TargetInput(sym, D(held), D(proposed), D(lot), price, sigma, avg, adv, sector, fresh)

    def test_symbol_cap_floors_to_lots(self):
        r = constrain_targets([self.item("AAA", 0, 1800, lot="10")], 1_000_000.0, LIM)
        self.assertEqual(r.targets["AAA"], D(1500))  # 15 % of 1M at 100 = 1500 units
        self.assertEqual(r.bound["AAA"], ["symbol_cap"])
        self.assertEqual(floor_lots(-1234.9, D("0.5")), D("-1234.5"))

    def test_position_risk_binds_for_volatile_instruments(self):
        r = constrain_targets([self.item("BTC", 0, 1500, sigma=0.04)], 1_000_000.0, LIM)
        self.assertEqual(r.targets["BTC"], D(1250))  # 1 % NAV / (2 · 4 %) = 125k at 100
        self.assertEqual(r.bound["BTC"], ["position_risk"])

    def test_breakers(self):
        items = [self.item("AAA", 500, 900), self.item("BBB", -300, 200), self.item("CCC", 400, 100, sector="bonds")]
        flat = constrain_targets(items, 1_000_000.0, LIM, FLATTEN_HALT).targets
        self.assertEqual(set(flat.values()), {D(0)})
        halt = constrain_targets(items, 1_000_000.0, LIM, HALT).targets
        self.assertEqual(halt, {"AAA": D(500), "BBB": D(0), "CCC": D(100)})  # no adds, no flips, reductions allowed

    def test_order_size_cap_spreads_a_reversal(self):
        r = constrain_targets([self.item("AAA", 1400, -1400, avg=600.0)], 1_000_000.0, LIM)
        self.assertEqual(r.targets["AAA"], D(200))  # 1400 − 2 x 600
        self.assertEqual(r.bound["AAA"], ["order_size"])

    def test_gross_scaling(self):
        lim = RiskLimits(max_gross=0.3, max_sector_gross=1.0)
        items = [self.item(s, 0, 1200, sector=s) for s in ("AAA", "BBB", "CCC")]
        r = constrain_targets(items, 1_000_000.0, lim)
        self.assertEqual(sum(r.targets.values()), D(2997))  # 3600 scaled to 3000, floored
        self.assertTrue(all(v == ["gross"] for v in r.bound.values()))


class NoOrderViolatesAnyLimitTest(unittest.TestCase):
    """M2 exit criterion: whatever the signals, held book and breaker state, every order the risk engine
    emits passes the independent gate, and the post-trade book is inside every limit unless the only
    orders are reductions of an already-breaching book."""

    def test_property(self):
        rng = random.Random(20261212)
        states = [ARMED, ARMED, ARMED, NO_NEW_RISK, HALT, FLATTEN_HALT]
        increases, binds = 0, set()
        for trial in range(5000):
            n = rng.randint(1, 9)
            syms = [f"S{k}" for k in range(n)]
            lim = RiskLimits(max_gross=rng.choice([1.0, 1.5, 2.0]), max_net=rng.choice([0.5, 1.0]),
                             max_symbol_gross=rng.choice([0.10, 0.15, 0.3]), max_sector_gross=rng.choice([0.2, 0.35, 0.6]),
                             max_position_risk=rng.choice([0.005, 0.01]), max_adv_frac=rng.choice([0.01, 0.05]))
            nav = rng.uniform(1e4, 5e6)
            sectors = {s: rng.choice(["eq", "bd", "cm", "unknown"]) for s in syms}
            items, mkt = [], {}
            for s in syms:
                lot = rng.choice([D(1), D(10), D("0.001"), D("0.5")])
                price = rng.choice([0.05, 3.0, 87.31, 412.9, 61000.0]) * rng.uniform(0.8, 1.2)
                units = nav / price
                held = (D(int(rng.uniform(-0.5, 0.5) * units / float(lot))) * lot) if rng.random() < 0.7 else D(0)
                proposed = D(int(rng.uniform(-0.8, 0.8) * units / float(lot))) * lot
                sigma = rng.choice([0.0, 0.002, 0.01, 0.05])
                avg = abs(rng.gauss(0, 0.1)) * units
                adv = rng.choice([0.0, units * 0.5, units * 50])
                fresh = rng.random() < 0.9
                items.append(TargetInput(s, held, proposed, lot, price, sigma, avg, adv, sectors[s], fresh))
                # Decimal(float) is exact, so the gate sees exactly the price the engine sized with
                mkt[s] = MarketSnapshot(T0 if fresh else T0 - dt.timedelta(days=3), D(price), sigma, adv, avg)
            state = rng.choice(states)
            res = constrain_targets(items, nav, lim, state)
            orders = []
            for k, it in enumerate(sorted(items, key=lambda x: (not is_risk_reducing(x.held, res.targets[x.symbol]), x.symbol))):
                q = res.targets[it.symbol] - it.held
                if q != 0:
                    ts = T0 + dt.timedelta(seconds=60 * (k // lim.max_orders_per_min))
                    orders.append(req(f"t{trial}-{k}", it.symbol, "BUY" if q > 0 else "SELL", abs(q), ts=ts))
            snaps = {s: (MarketSnapshot(next((o.ts for o in orders if o.symbol == s), T0), m.price, m.sigma_daily, m.adv,
                                        m.avg_position) if m.as_of == T0 else m) for s, m in mkt.items()}
            g = PreTradeGate(lim, syms, sectors, {it.symbol: it.lot for it in items})
            acct = AccountState(D(repr(nav)), {it.symbol: it.held for it in items}, state)
            verdicts = g.check_batch(orders, acct, snaps)
            increases += sum(1 for v in verdicts if not v.risk_reducing)
            for why in res.bound.values():
                binds.update(why)
            bad = [(o, v) for o, v in zip(orders, verdicts) if v.action != ACCEPT]
            self.assertEqual(bad, [], f"trial {trial}: state={state}")
            if state == FLATTEN_HALT:
                self.assertTrue(all(v == 0 for v in res.targets.values()))
            if state != ARMED:
                self.assertTrue(all(v.risk_reducing for v in verdicts))
        # the scenarios must actually exercise the limits, not pass by never trading
        self.assertGreater(increases, 1500)
        self.assertTrue({"symbol_cap", "position_risk", "sector", "gross", "net", "order_size", "breaker", "stale"} <= binds, binds)


class EngineRiskTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = TempDir()
        cls.root = cls._tmp.__enter__()
        cls.data = synth_dataset(cls.root)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.__exit__(None, None, None)

    def test_risk_disabled_reproduces_milestone_1_exactly(self):
        out = run_backtest(synth_config(self.data, risk_enabled=False), self.root / "m1")
        h = hashlib.sha256()
        for name in ("equity.csv", "fills.csv", "decisions.jsonl", "metrics.json"):
            h.update(name.encode() + b"\0" + (out.run_dir / name).read_bytes() + b"\0")
        golden = Path(__file__).resolve().parent / "golden" / "synthetic_trend_m1.sha256"
        self.assertEqual(h.hexdigest(), golden.read_text(encoding="utf-8").strip())

    def test_backtest_respects_every_limit(self):
        lim = RiskLimits(daily_soft_loss=0.005, daily_hard_loss=0.012, max_drawdown=0.05, max_gross=1.5)
        cfg = dataclasses.replace(synth_config(self.data), risk=lim)
        out = run_backtest(cfg)
        risk = out.metrics["risk"]
        self.assertEqual(risk["gate_rejections"], 0)
        self.assertGreater(risk["breakers"]["trips"]["daily_hard"], 0)  # tight limits: breakers must fire
        for rec in out.result.decisions:
            state = rec["risk"]["breaker"]["state"]
            nav = float(rec["nav"])
            for sym, it in rec["instruments"].items():
                held, target = it["held"], it["target"]
                if state == FLATTEN_HALT:
                    self.assertEqual(target, 0)
                elif state != ARMED:
                    self.assertTrue(target == held or is_risk_reducing(held, target), (rec["session"], sym))
        for e in out.result.equity:
            self.assertLessEqual(float(e["gross"]) / float(e["nav"]), 1.5 * 1.25)  # targets ≤ 1.5x; prices move overnight

    def test_breaker_column_and_report(self):
        out = run_backtest(synth_config(self.data), self.root / "on")
        self.assertIn("breaker", (out.run_dir / "equity.csv").read_text(encoding="utf-8").splitlines()[0])
        self.assertIn("## Risk engine", (out.run_dir / "report.md").read_text(encoding="utf-8"))

    def test_config_validation(self):
        with self.assertRaises(ValueError):
            RiskLimits.from_dict({"max_gros": 1.0})
        with self.assertRaises(ValueError):
            RiskLimits.from_dict({"daily_soft_loss": 0.05, "daily_hard_loss": 0.03})
        with self.assertRaises(ValueError):
            PortfolioConfig.from_dict({"sleeves": {"A_trend": {"sharpe": 1}}})
        self.assertEqual(PortfolioConfig.from_dict({"sleeves": {"A_trend": {"validated_sharpe": 0.4}}}).sleeves["A_trend"],
                         SleeveConfig(0.40, 0.4))


if __name__ == "__main__":
    unittest.main()

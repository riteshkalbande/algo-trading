"""Strategy M (risk-band DCA): band maps, the FIFO tax guard, causality, and fills that follow the rules."""

import unittest
from pathlib import Path

from quant.backtest.config import load_config
from quant.backtest.runner import run_backtest
from quant.core.hashing import canonical_json
from quant.data.loader import load_market_data
from quant.strategies.riskband import buy_multiple, fifo_sellable, sell_band

from .helpers import SYNTH_CONFIG, TempDir, synth_dataset
from .test_lookahead import perturb_after


class BandMapTest(unittest.TestCase):
    def test_buy_multiples(self):
        self.assertEqual([buy_multiple(s) for s in (0.0, 0.05, 0.1, 0.25, 0.39, 0.45, 0.4999, 0.5, 0.95)],
                         [5, 5, 4, 3, 2, 1, 1, 0, 0])

    def test_sell_bands(self):
        self.assertEqual([sell_band(s) for s in (0.0, 0.49, 0.5, 0.59, 0.6, 0.75, 0.85, 0.9, 1.0)],
                         [0, 0, 1, 1, 2, 3, 4, 5, 5])
        self.assertEqual(sum(range(1, 6)), 15)  # all five tranches sell the whole reference stack

    def test_fifo_guard(self):
        lots = [[1.0, 100.0], [1.0, 300.0], [1.0, 50.0]]
        self.assertEqual(fifo_sellable(lots, 3.0, 200.0, 1.05), 1.0)  # stops at the 300 lot, even though 50 is cheap
        self.assertEqual(fifo_sellable(lots, 0.5, 200.0, 1.05), 0.5)
        self.assertEqual(fifo_sellable(lots, 3.0, 400.0, 1.05), 3.0)
        self.assertEqual(fifo_sellable(lots, 1.0, 104.0, 1.05), 0.0)  # 104 < 100 x 1.05


def _m_config(root: Path, data_dir: Path, mode: str = "riskband") -> Path:
    text = SYNTH_CONFIG.read_text(encoding="utf-8")
    uni = (SYNTH_CONFIG.parent / "universe_synthetic.toml").as_posix()
    text = text.replace('universe = "universe_synthetic.toml"', f'universe = "{uni}"')
    text = text.replace('data_dir = "../../data/synthetic"', f'data_dir = "{data_dir.as_posix()}"')
    text = text.replace('start = "2001-03-01"', 'start = "2003-01-01"\nsleeves = ["M_riskband"]')
    text = text.replace("[sizing]\n", f'[strategy.riskband]\nmode = "{mode}"\ngenesis = "1995-01-01"\n'
                                      'decide_weekday = 4\nbase_frac = 0.02\n\n[tax]\nregime = "crypto_in"\n\n'
                                      '[sizing]\nmax_gross_leverage = 1.0\nallow_short = false\n', 1)
    path = root / f"m_{mode}.toml"
    path.write_text(text.replace("enabled = true", "enabled = false", 1), encoding="utf-8")
    return path


class RiskBandEngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = TempDir()
        root = cls._tmp.__enter__()
        cls.root = root
        cls.data_dir = synth_dataset(root, sessions=1800)
        cls.cfg = load_config(_m_config(root, cls.data_dir))
        cls.data = load_market_data(cls.cfg.data_dir, cls.cfg.universe)
        cls.base = run_backtest(cls.cfg, None, data=cls.data)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.__exit__(None, None, None)

    def _actions(self, result):
        acts = {}
        for d in result.decisions:
            for sym, ins in d["instruments"].items():
                f = ins["features"]
                if f.get("rm.action", 0.0):
                    acts[(d["session"], sym)] = f
        return acts

    def test_fills_follow_the_bands(self):
        res = self.base.result
        acts = self._actions(res)
        self.assertTrue(any(f["rm.action"] > 0 for f in acts.values()))
        self.assertTrue(any(f["rm.action"] < 0 for f in acts.values()))
        for (session, _), f in acts.items():
            self.assertEqual(session.weekday() if hasattr(session, "weekday") else None, 4)
            if f["rm.action"] > 0:
                self.assertLess(f["rm.score"], 0.5)
            else:
                self.assertGreaterEqual(f["rm.score"], 0.5)
        sessions = [d["session"] for d in res.decisions]
        nxt = dict(zip(sessions, sessions[1:]))
        acted = {(nxt[s], sym) for s, sym in acts if s in nxt}
        self.assertTrue({(f.session, f.symbol) for f in res.fills} <= acted)

    def test_no_sale_below_cost_margin(self):
        lots: dict[str, list[list[float]]] = {}
        for f in self.base.result.fills:
            q, px = float(f.qty), float(f.px)
            book = lots.setdefault(f.symbol, [])
            if f.side == "BUY":
                book.append([q, px])
                continue
            left = q
            while left > 1e-9 and book:
                # the guard uses its own estimate of the fill price (the next open), so allow a little slack
                self.assertGreater(px, book[0][1] * 1.03, f"{f.symbol} sold at {px} below lot cost {book[0][1]}")
                take = min(left, book[0][0])
                book[0][0] -= take
                left -= take
                if book[0][0] <= 1e-9:
                    book.pop(0)

    def test_causal(self):
        t = self.data.sessions()[1400]
        alt = run_backtest(self.cfg, None, data=perturb_after(self.data, t, 5)).result
        until = lambda rows: [canonical_json(r) for r in rows if r["session"] <= t]  # noqa: E731
        self.assertEqual(until(self.base.result.decisions), until(alt.decisions))
        self.assertNotEqual(canonical_json(self.base.result.decisions[-1]), canonical_json(alt.decisions[-1]))

    def test_deploy_by_half_first_cycle(self):
        path = _m_config(self.root, self.data_dir)
        path.write_text(path.read_text(encoding="utf-8").replace('mode = "riskband"', 'mode = "riskband"\ndeploy_by_half = "first"'),
                        encoding="utf-8")
        res = run_backtest(load_config(path), None, data=self.data).result
        eq = {str(e["session"]): e for e in res.equity}
        sessions = [d["session"] for d in res.decisions]
        nxt = dict(zip(sessions, sessions[1:]))
        deploys = [(d["session"], sym, i["features"]["rm.deploy_share"]) for d in res.decisions
                   for sym, i in d["instruments"].items() if i["features"].get("rm.deploy_all")]
        self.assertTrue(deploys)
        # each symbol deploys once (first cycle only), keeping the stack not yet scaled out: 1 - (1 + ... + j)/15
        allowed = {round(1.0 - k * (k + 1) / 30.0, 9) for k in range(1, 6)}
        self.assertTrue(all(round(share, 9) in allowed for _, _, share in deploys))
        self.assertEqual(len({sym for _, sym, _ in deploys}), len(deploys))
        for session, sym, share in deploys:
            if share > 0.5:  # a big deployment shows up as invested money after the fill
                e = eq[str(nxt[session])]
                self.assertLess(float(e["cash"]) / float(e["nav"]), 1.0 - share / len(self.data.symbols) * 0.5)

    def test_benchmark_modes(self):
        plain = run_backtest(load_config(_m_config(self.root, self.data_dir, "plain_dca")), None, data=self.data)
        self.assertTrue(all(f.side == "BUY" for f in plain.result.fills))
        self.assertGreater(len({f.session for f in plain.result.fills}), 20)
        lump = run_backtest(load_config(_m_config(self.root, self.data_dir, "lump_sum")), None, data=self.data)
        self.assertEqual(len({f.session for f in lump.result.fills if f.symbol == "AAA"}), 1)
        self.assertTrue(all(f.side == "BUY" for f in lump.result.fills))


if __name__ == "__main__":
    unittest.main()


class OnChainFeedTest(unittest.TestCase):
    """v2 scores from a Coin Metrics-style file with a one-day lag; trading uses the venue's bars."""

    @classmethod
    def setUpClass(cls):
        import csv

        cls._tmp = TempDir()
        root = cls._tmp.__enter__()
        cls.root = root
        cls.data_dir = synth_dataset(root, sessions=1800)
        uni = SYNTH_CONFIG.parent / "universe_synthetic.toml"
        text = uni.read_text(encoding="utf-8")
        head, rest = text.split("[[instrument]]", 1)
        (root / "universe_one.toml").write_text(head + "[[instrument]]" + rest.split("[[instrument]]")[0], encoding="utf-8")
        with (cls.data_dir / "AAA.csv").open(encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        cls.rows = [{"date": r["date"], "PriceUSD": r["close"], "CapMrktCurUSD": repr(float(r["close"]) * 1e6),
                     "CapMVRVCur": repr(1.0 + (i % 97) / 50.0), "IssTotUSD": repr(1000.0 + (i * 37) % 400),
                     "SplyCur": "1000000"} for i, r in enumerate(rows)]
        cls.dates = [r["date"] for r in rows]

    @classmethod
    def tearDownClass(cls):
        cls._tmp.__exit__(None, None, None)

    def _run(self, rows):
        import csv

        (self.root / "onchain").mkdir(exist_ok=True)
        with (self.root / "onchain" / "AAA_cm.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
            w.writeheader()
            w.writerows(rows)
        text = _m_config(self.root, self.data_dir).read_text(encoding="utf-8")
        text = text.replace(f'universe = "{(SYNTH_CONFIG.parent / "universe_synthetic.toml").as_posix()}"',
                            f'universe = "{(self.root / "universe_one.toml").as_posix()}"')
        text = text.replace('genesis = "1995-01-01"', 'genesis = "1995-01-01"\nsource = "coinmetrics"\n'
                            'onchain_file = "onchain/AAA_cm.csv"\nw_reg = 0.2\nw_ma = 0.2\nw_mayer = 0.2\n'
                            'w_mvrv = 0.2\nw_puell = 0.2')
        path = self.root / "m_onchain.toml"
        path.write_text(text, encoding="utf-8")
        cfg = load_config(path)
        self.assertEqual(cfg.data_dir.parent, self.root)
        return run_backtest(cfg, None).result

    def test_scores_and_trades(self):
        res = self._run(self.rows)
        scored = [d for d in res.decisions if "rm.score" in d["instruments"]["AAA"]["features"]]
        self.assertTrue(scored)
        self.assertIn("rm.c_mvrv", scored[-1]["instruments"]["AAA"]["features"])
        self.assertIn("rm.c_puell", scored[-1]["instruments"]["AAA"]["features"])
        self.assertTrue(res.fills)

    def test_one_day_lag_and_truncation(self):
        base = self._run(self.rows)
        decided = [d for d in base.decisions if d["session"].weekday() == 4
                   and "rm.score" in d["instruments"]["AAA"]["features"]]
        t = decided[len(decided) // 2]["session"]
        i = self.dates.index(t.isoformat())
        # 1. the row dated t itself is not visible at t's decision
        bumped = [dict(r) for r in self.rows]
        bumped[i]["PriceUSD"] = repr(float(bumped[i]["PriceUSD"]) * 3.0)
        bumped[i]["CapMVRVCur"] = "9.0"
        alt = self._run(bumped)
        at_t = lambda res: next(canonical_json(d) for d in res.decisions if d["session"] == t)  # noqa: E731
        self.assertEqual(at_t(base), at_t(alt))
        # ... but the row dated t-1 is
        bumped = [dict(r) for r in self.rows]
        bumped[i - 1]["PriceUSD"] = repr(float(bumped[i - 1]["PriceUSD"]) * 3.0)
        bumped[i - 1]["CapMVRVCur"] = "9.0"
        self.assertNotEqual(at_t(base), at_t(self._run(bumped)))
        # 2. cutting the feed after t leaves every decision up to t unchanged
        cut = self._run(self.rows[: i + 1])
        until = lambda res: [canonical_json(d) for d in res.decisions if d["session"] <= t]  # noqa: E731
        self.assertEqual(until(base), until(cut))


class FrozenV3Test(unittest.TestCase):
    """Strategy M v3 was frozen on 2026-12-14 for a forward test (research/hypotheses/M_riskband_v3.md). If this fails,
    something changed v3's rules: put it back, or write v4 with a new freeze date. Never just update the hashes."""

    CONFIG_HASH = "697472d08ce1ea585d77eb31397a220851908c2bd2ca97b087bb7c74e552aaea"
    STRATEGY_SHA256 = "a40d84af89b1ba0bdb1305dcd10d6bc5418ffe6bc449223135dac1a21bb6d4bf"

    def test_frozen(self):
        import hashlib

        root = SYNTH_CONFIG.parent
        self.assertEqual(load_config(root / "riskband_crypto_btc_v3.toml").config_hash(), self.CONFIG_HASH)
        src = (root.parent / "src" / "quant" / "strategies" / "riskband" / "strategy.py").read_bytes()
        self.assertEqual(hashlib.sha256(src.replace(b"\r\n", b"\n")).hexdigest(), self.STRATEGY_SHA256)

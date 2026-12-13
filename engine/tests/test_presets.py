"""Strategy A presets (baseline, v2_fast, v3_breakout), the calibration rule-set guard and `quant compare`."""

import json
import unittest
from pathlib import Path

from quant.backtest.calibrate import calibrate
from quant.backtest.compare import compare, to_markdown, write_compare
from quant.backtest.config import load_config
from quant.strategies.trend import PRESETS, apply_preset

from .helpers import SYNTH_CONFIG, TempDir, synth_config, synth_dataset


def _config_copy(root: Path, data_dir: Path, extra: str = "") -> Path:
    """trend_synthetic.toml with absolute universe/data paths, so it can live in a temp folder."""
    text = SYNTH_CONFIG.read_text(encoding="utf-8")
    uni = (SYNTH_CONFIG.parent / "universe_synthetic.toml").as_posix()
    text = text.replace('universe = "universe_synthetic.toml"', f'universe = "{uni}"')
    text = text.replace('data_dir = "../../data/synthetic"', f'data_dir = "{data_dir.as_posix()}"')
    path = root / "cfg.toml"
    path.write_text(text + extra, encoding="utf-8")
    return path


class PresetTest(unittest.TestCase):
    def test_presets_set_rules(self):
        self.assertEqual(apply_preset({}, "baseline"), {})
        v2 = apply_preset({}, "v2_fast")
        self.assertEqual(v2["speeds"][0], [4, 16])
        self.assertNotIn([64, 256], v2["speeds"])
        self.assertIn("4_16", v2["ewmac_scalars"])  # a default scalar until calibration replaces it
        self.assertEqual(apply_preset({}, "v3_breakout")["breakouts"], [20, 40])
        self.assertEqual(apply_preset({"breakouts": [10]}, "v3_breakout")["breakouts"], [10])  # config keys win
        with self.assertRaises(ValueError):
            apply_preset({}, "v9")

    def test_load_config_with_preset(self):
        with TempDir() as root:
            data = synth_dataset(root)
            base = synth_config(data)
            v2 = synth_config(data, preset="v2_fast")
            v3 = synth_config(data, preset="v3_breakout")
            self.assertEqual(base.trend.breakouts, ())
            self.assertEqual(v2.trend.speeds[0], (4, 16))
            self.assertEqual(v3.trend.breakouts, (20, 40))
            self.assertIn("breakout_40", v3.trend.rule_names)
            self.assertEqual(len({c.trend.to_dict().__repr__() for c in (base, v2, v3)}), 3)

    def test_calibration_must_match_the_rule_set(self):
        with TempDir() as root:
            data = synth_dataset(root)
            cal = calibrate(synth_config(data), synth_config(data).run.start)
            (root / "cal.json").write_text(json.dumps(cal), encoding="utf-8")
            text = _config_copy(root, data).read_text(encoding="utf-8")
            path = root / "cfg_cal.toml"
            path.write_text(text.replace("[run]\n", f'[run]\ncalibration = "{(root / "cal.json").as_posix()}"\n', 1),
                            encoding="utf-8")
            self.assertEqual(load_config(path).trend.fdm, cal["fdm"])  # baseline file + baseline rules: fine
            for preset in ("v2_fast", "v3_breakout"):
                with self.subTest(preset=preset), self.assertRaises(ValueError):
                    load_config(path, {"preset": preset})
            v3cal = calibrate(load_config(path, {"preset": "v3_breakout", "no_calibration": True}),
                              synth_config(data).run.start)
            self.assertEqual(sorted(v3cal["breakout_scalars"]), ["20", "40"])


class CompareTest(unittest.TestCase):
    def test_compare_reports_every_preset(self):
        with TempDir() as root:
            path = _config_copy(root, synth_dataset(root))
            rep = compare(path, tuple(PRESETS), out_root=None, log=lambda *_: None)
            self.assertEqual(list(rep["presets"]), ["baseline", "v2_fast", "v3_breakout"])
            self.assertTrue(rep["scalars"].startswith("fitted on all data"))  # no calibration in the config
            for p, r in rep["presets"].items():
                self.assertEqual(r["decision_session"], rep["last_session"])
                self.assertEqual(len(r["signals"]), 6)
                for g in r["signals"].values():
                    self.assertIn(g["action"], ("buy", "sell", "hold"))
                    self.assertGreaterEqual(g["forecast"], -20.0)
                    self.assertLessEqual(g["forecast"], 20.0)
                self.assertIsNotNone(r["backtest"]["sharpe"])
            self.assertIn("ewmac_4_16", rep["presets"]["v2_fast"]["signals"]["AAA"]["rules"])
            self.assertNotIn("ewmac_64_256", rep["presets"]["v2_fast"]["signals"]["AAA"]["rules"])
            self.assertIn("breakout_20", rep["presets"]["v3_breakout"]["signals"]["AAA"]["rules"])
            md = write_compare(rep, root / "out")
            self.assertTrue(md.exists() and md.with_suffix(".json").exists())
            self.assertIn("V3 + breakout", to_markdown(rep))
            # deterministic: the same inputs give the same report
            self.assertEqual(rep, compare(path, tuple(PRESETS), out_root=None, log=lambda *_: None))


if __name__ == "__main__":
    unittest.main()

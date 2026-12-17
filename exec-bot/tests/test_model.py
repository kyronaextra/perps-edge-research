"""Model parity: exec-bot/model.py must reproduce the model author's model_build.py exactly.
Fixture = 40 random 5m rows computed by model_build.build_rows + lookup on the shipped edge-model.json."""
import json, os, sys, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import model

class Parity(unittest.TestCase):
    def test_parity_with_model_build(self):
        fx = json.load(open(os.path.join(HERE, "model_fixture.json")))
        mdl = model.load_model()
        self.assertEqual(mdl["corr_bps"], fx["corr"]); self.assertEqual(mdl["L"], fx["L"])
        for r in fx["rows"]:
            candles = {int(k): v for k, v in r["candles"].items()}
            out = model.signal(mdl, candles, r["s"], r["m"])
            self.assertIsNone(out.get("err"), out)
            self.assertAlmostEqual(out["z"], r["z"], places=9)
            self.assertAlmostEqual(out["p_up"], r["p"], places=12)
            self.assertEqual(out["n_cell"], r["n"])
    def test_missing_candle_fails_closed(self):
        fx = json.load(open(os.path.join(HERE, "model_fixture.json"))); r = fx["rows"][0]
        candles = {int(k): v for k, v in r["candles"].items()}
        T = r["s"] + 300 - 60 * r["m"]; candles.pop(T - 60, None)
        out = model.signal(model.load_model(), candles, r["s"], r["m"])
        self.assertEqual(out["err"], "candle_T_missing"); self.assertIsNone(out.get("p_up"))
    def test_model_file_pinned(self):
        self.assertTrue(model.model_sha_ok())
    def test_no_future_candles_used(self):
        # signal at T must not change if candles at/after T are added or altered
        fx = json.load(open(os.path.join(HERE, "model_fixture.json"))); r = fx["rows"][3]
        candles = {int(k): v for k, v in r["candles"].items()}
        T = r["s"] + 300 - 60 * r["m"]; mdl = model.load_model()
        a = model.signal(mdl, dict(candles), r["s"], r["m"])
        for k in range(T, T + 600, 60): candles[k] = [1.0, 1e9, 1e9, 1.0]
        b = model.signal(mdl, candles, r["s"], r["m"])
        self.assertEqual((a["z"], a["p_up"]), (b["z"], b["p_up"]))

if __name__ == "__main__":
    unittest.main()

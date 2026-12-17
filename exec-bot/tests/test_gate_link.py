import json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bot, ledger as L

class GateLink(unittest.TestCase):
    def _mk(self, n):
        d = tempfile.mkdtemp(); lp, gp = os.path.join(d, "ledger.jsonl"), os.path.join(d, "gate_rows.jsonl")
        lg = L.Ledger(lp)
        for i in range(n):
            h = lg.append({"type": "resolve", "round": i, "won": i % 2 == 0, "cost_bps": 4600})
            L.append_gate_row(gp, won=i % 2 == 0, cost_bps=4600, ledger_hash=h)
        return lp, gp
    def test_vendor_gate_pinned_and_reads_rows(self):
        lp, gp = self._mk(10); rows, err = L.load_gate_rows(gp, lp); self.assertIsNone(err)
        vg = bot.load_gate()
        out = vg.verdict_rows([r["won"] for r in rows], [r["cost_bps"] for r in rows], bot.GATE_EDGE_BPS)
        self.assertEqual(out["verdict"], "INCOMPLETE")
    def test_preregistered_horizon(self):
        vg = bot.load_gate(); self.assertEqual(vg.n_target_bps(4530, bot.GATE_EDGE_BPS), 1964)
    def test_tampered_gate_row_fails(self):
        lp, gp = self._mk(3); lines = open(gp).read().splitlines()
        g = json.loads(lines[1]); g["won"] = not g["won"]; lines[1] = json.dumps(g)
        open(gp, "w").write("\n".join(lines) + "\n")
        self.assertIsNotNone(L.load_gate_rows(gp, lp)[1])

if __name__ == "__main__":
    unittest.main()

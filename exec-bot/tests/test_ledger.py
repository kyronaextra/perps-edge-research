import json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ledger as L

class Chain(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(); self.p = os.path.join(self.dir, "l.jsonl")
    def _fill(self, n=3):
        lg = L.Ledger(self.p)
        for i in range(n): lg.append({"type": "decision", "round": 100 + i, "x": i})
        return lg
    def test_good_chain_verifies(self):
        self._fill(); ok, n, err = L.verify(self.p)
        self.assertTrue(ok, err); self.assertEqual(n, 3)
    def test_first_prev_is_zero(self):
        self._fill(1); row = json.loads(open(self.p).readline())
        self.assertEqual(row["prev"], "0" * 64)
    def test_edit_detected(self):
        self._fill(); lines = open(self.p).read().splitlines()
        r = json.loads(lines[1]); r["x"] = 99; lines[1] = json.dumps(r, sort_keys=True)
        open(self.p, "w").write("\n".join(lines) + "\n")
        ok, n, err = L.verify(self.p); self.assertFalse(ok); self.assertIn("line 2", err)
    def test_deletion_detected(self):
        self._fill(); lines = open(self.p).read().splitlines(); del lines[1]
        open(self.p, "w").write("\n".join(lines) + "\n")
        self.assertFalse(L.verify(self.p)[0])
    def test_garbage_line_detected(self):
        self._fill(); open(self.p, "a").write("not json\n")
        self.assertFalse(L.verify(self.p)[0])
    def test_reopen_continues_chain(self):
        self._fill(2); L.Ledger(self.p).append({"type": "decision", "round": 9})
        self.assertEqual(L.verify(self.p)[:2], (True, 3))
    def test_refuses_to_append_to_broken_chain(self):
        self._fill(); open(self.p, "a").write('{"bad": 1}\n')
        with self.assertRaises(L.ChainBroken): L.Ledger(self.p)
    def test_empty_file_ok(self):
        open(self.p, "w").close(); self.assertEqual(L.verify(self.p)[:2], (True, 0))
    def test_gate_rows_link_to_ledger(self):
        lg = self._fill(1)
        h = lg.append({"type": "resolve", "round": 100, "won": True, "cost_bps": 5600})
        gp = os.path.join(self.dir, "g.jsonl"); L.append_gate_row(gp, won=True, cost_bps=5600, ledger_hash=h)
        rows, err = L.load_gate_rows(gp, self.p)
        self.assertIsNone(err); self.assertEqual(rows, [{"won": True, "cost_bps": 5600, "hash": h}])
    def test_gate_row_with_unknown_hash_rejected(self):
        self._fill(1); gp = os.path.join(self.dir, "g.jsonl")
        L.append_gate_row(gp, won=True, cost_bps=5600, ledger_hash="f" * 64)
        rows, err = L.load_gate_rows(gp, self.p); self.assertIsNotNone(err)
    def test_gate_row_bad_types_rejected(self):
        with self.assertRaises(ValueError): L.append_gate_row(os.path.join(self.dir, "g.jsonl"), won=1, cost_bps=5600, ledger_hash="a" * 64)
        with self.assertRaises(ValueError): L.append_gate_row(os.path.join(self.dir, "g.jsonl"), won=True, cost_bps=56.0, ledger_hash="a" * 64)

if __name__ == "__main__":
    unittest.main()

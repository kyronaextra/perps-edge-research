import math, os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import guards as G

FEE_5M = {"exponent": 1, "rate": 0.05, "takerOnly": True}

class BookFreshness(unittest.TestCase):
    def test_fresh_book_passes(self):
        self.assertIsNone(G.check_book_fresh(1_000_000, 1_000_000 + 19_999))
    def test_20s_old_book_skips(self):
        self.assertEqual(G.check_book_fresh(1_000_000, 1_000_000 + 20_000), "book_stale")
    def test_missing_ts_skips(self):
        self.assertEqual(G.check_book_fresh(None, 1_000_000), "book_ts_missing")
        self.assertEqual(G.check_book_fresh("abc", 1_000_000), "book_ts_missing")
    def test_future_ts_skips(self):
        self.assertEqual(G.check_book_fresh(1_010_000, 1_000_000), "book_ts_future")

class Fee(unittest.TestCase):
    def test_live_formula(self):
        # docs: fee = C * rate * p * (1-p); 100 sh @0.50 = $1.25 -> 1.25c/share
        self.assertAlmostEqual(G.fee_per_share(0.50, FEE_5M, True), 0.0125)
        self.assertAlmostEqual(G.fee_per_share(0.30, FEE_5M, True) * 100, 1.05)
    def test_unknown_fee_is_none(self):
        self.assertIsNone(G.fee_per_share(0.5, None, True))
        self.assertIsNone(G.fee_per_share(0.5, {"rate": 0.05}, True))     # exponent missing
        self.assertIsNone(G.fee_per_share(0.5, FEE_5M, None))             # feesEnabled unknown
        self.assertIsNone(G.fee_per_share(None, FEE_5M, True))
        self.assertIsNone(G.fee_per_share(0.5, {"rate": "x", "exponent": 1}, True))
    def test_fees_disabled_is_zero(self):
        self.assertEqual(G.fee_per_share(0.5, None, False), 0.0)
    def test_fee_guard(self):
        self.assertEqual(G.check_fee(None), "fee_unknown")
        self.assertEqual(G.check_fee(0.0171), "fee_too_high")
        self.assertIsNone(G.check_fee(0.017))
        self.assertIsNone(G.check_fee(0.0125))

class Size(unittest.TestCase):
    def test_075pct_of_cap(self):
        self.assertEqual(G.size_usd(100), 0.75)
        self.assertEqual(G.size_usd(1000), 7.5)
    def test_bad_cap_rejected(self):
        for bad in (0, -5, None, float("nan"), float("inf"), True, "100"):
            self.assertIsNone(G.size_usd(bad), bad)

class OneOpen(unittest.TestCase):
    def test_one_open(self):
        self.assertIsNone(G.check_one_open(0))
        self.assertEqual(G.check_one_open(1), "position_open")
        self.assertEqual(G.check_one_open(None), "position_state_unknown")

class DailyStop(unittest.TestCase):
    def test_ok(self):
        self.assertIsNone(G.check_daily_stop(day_pnl=-9.0, loss_streak=5, cap=100, pending=[]))
    def test_minus_10pct(self):
        self.assertEqual(G.check_daily_stop(day_pnl=-10.0, loss_streak=0, cap=100, pending=[]), "daily_stop_drawdown")
    def test_six_losses(self):
        self.assertEqual(G.check_daily_stop(day_pnl=-1.0, loss_streak=6, cap=100, pending=[]), "daily_stop_loss_streak")
    def test_pending_worst_case(self):
        # unresolved bet that would trip the stop if lost -> fail closed
        self.assertEqual(G.check_daily_stop(day_pnl=-9.5, loss_streak=0, cap=100, pending=[0.75]), "stop_unknown_pending")
        self.assertEqual(G.check_daily_stop(day_pnl=0, loss_streak=5, cap=100, pending=[0.75]), "stop_unknown_pending")
    def test_missing(self):
        self.assertEqual(G.check_daily_stop(day_pnl=None, loss_streak=0, cap=100, pending=[]), "stop_state_unknown")

class Edge(unittest.TestCase):
    def test_edge_formula(self):
        self.assertAlmostEqual(G.edge(0.60, 0.50, 0.01, 0.0125), 0.0775)
    def test_missing(self):
        self.assertIsNone(G.edge(None, 0.5, 0.01, 0.01))
        self.assertIsNone(G.edge(0.6, None, 0.01, 0.01))
        self.assertIsNone(G.edge(0.6, 0.5, 0.01, None))

def ctx(**kw):
    base = dict(p_up=0.70, n_cell=100, ask_up=0.55, ask_dn=0.47, fee_up=G.fee_per_share(0.55, FEE_5M, True),
                fee_dn=G.fee_per_share(0.47, FEE_5M, True), book_ts_up=1_000_000, book_ts_dn=1_000_000, now_ms=1_005_000,
                cap=100, open_count=0, day_pnl=0.0, loss_streak=0, pending=[], round_taken=False)
    base.update(kw); return base

class Decide(unittest.TestCase):
    def test_buy_up(self):
        d = G.decide(**ctx())
        self.assertEqual(d["decision"], "WOULD_BUY"); self.assertEqual(d["side"], "Up")
        self.assertEqual(d["size_usd"], 0.75)
        self.assertEqual(d["cost_bps"], round((0.55 + 0.01 + d["fee"]) * 10000))
    def test_buy_down(self):
        d = G.decide(**ctx(p_up=0.30, ask_up=0.55, ask_dn=0.50, fee_dn=0.0125))
        self.assertEqual((d["decision"], d["side"]), ("WOULD_BUY", "Down"))
    def test_no_signal_below_threshold(self):
        d = G.decide(**ctx(p_up=0.60))
        self.assertEqual(d["decision"], "NO_SIGNAL")
    def test_missing_input_skips(self):
        for k in ("p_up", "ask_up", "ask_dn", "n_cell", "book_ts_up", "fee_up"):
            d = G.decide(**ctx(**{k: None}))
            self.assertEqual(d["decision"], "SKIP", k); self.assertTrue(d["skip_reason"], k)
    def test_stale_book_skips(self):
        d = G.decide(**ctx(book_ts_dn=1_005_000 - 25_000))
        self.assertEqual((d["decision"], d["skip_reason"]), ("SKIP", "book_stale"))
    def test_high_fee_skips(self):
        d = G.decide(**ctx(fee_up=0.02))
        self.assertEqual((d["decision"], d["skip_reason"]), ("SKIP", "fee_too_high"))
    def test_open_position_skips(self):
        d = G.decide(**ctx(open_count=1))
        self.assertEqual((d["decision"], d["skip_reason"]), ("SKIP", "position_open"))
    def test_daily_stop_skips(self):
        d = G.decide(**ctx(loss_streak=6))
        self.assertEqual((d["decision"], d["skip_reason"]), ("SKIP", "daily_stop_loss_streak"))
    def test_small_cell_no_trade(self):
        d = G.decide(**ctx(n_cell=29))
        self.assertEqual(d["decision"], "NO_SIGNAL"); self.assertIn("min_n", d["note"])
    def test_price_band(self):
        d = G.decide(**ctx(p_up=0.999, ask_up=0.90, fee_up=0.0045))   # 0.90+0.01 > 0.90
        self.assertEqual(d["decision"], "NO_SIGNAL"); self.assertIn("price_band", d["note"])
    def test_first_signal_per_round_only(self):
        d = G.decide(**ctx(round_taken=True))
        self.assertEqual((d["decision"], d["skip_reason"]), ("SKIP", "round_already_taken"))

class NoLiveOrders(unittest.TestCase):
    def test_stub_raises(self):
        import live_order_stub
        with self.assertRaises(live_order_stub.LiveTradingDisabled):
            live_order_stub.place_order(token_id="x", side="BUY", price=0.5, size=5)
    def test_no_order_libs_imported(self):
        import bot, glob
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for f in glob.glob(os.path.join(here, "*.py")):
            src = open(f, encoding="utf-8").read()
            for bad in ("py_clob_client", "post_order", "create_order", "PRIVATE_KEY", "/order"):
                if os.path.basename(f) == "live_order_stub.py" and bad == "/order": continue
                self.assertNotIn(bad, src, f + " contains " + bad)

if __name__ == "__main__":
    unittest.main()

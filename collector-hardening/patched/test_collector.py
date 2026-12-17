"""unittest for the collector (no network). Run: python3 -B -m unittest -v test_collector"""
import argparse
import gzip
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import collector as C
import verify as V

ET = ZoneInfo("America/New_York")


def ms(y, mo, d, h, mi, s=0, tz=ET):
    return int(datetime(y, mo, d, h, mi, s, tzinfo=tz).timestamp()) * 1000


def mk_args(out, **kw):
    a = argparse.Namespace(out=out, once=True, events="/nonexistent", exec_dir="/nonexistent", brief_id=None,
                           pin_file=None, delays=[60, 120], failure_probe=False, node_id="test-node")
    a.__dict__.update(kw)
    return a


class Sessions(unittest.TestCase):
    """Local fallback tagger (the pinned sessions.py is used in production when its hash matches)."""
    s = staticmethod(C._local_session_of)

    def test_weekday_boundaries(self):
        # Fri Dec 11 2026
        self.assertEqual(self.s(ms(2026, 12, 11, 9, 29, 59)), "overnight")
        self.assertEqual(self.s(ms(2026, 12, 11, 9, 30)), "us_open")
        self.assertEqual(self.s(ms(2026, 12, 11, 15, 59, 59)), "us_open")
        self.assertEqual(self.s(ms(2026, 12, 11, 16, 0)), "us_after")
        self.assertEqual(self.s(ms(2026, 12, 11, 19, 59, 59)), "us_after")
        self.assertEqual(self.s(ms(2026, 12, 11, 20, 0)), "overnight")
        self.assertEqual(self.s(ms(2026, 12, 11, 23, 59, 59)), "overnight")   # Friday night is overnight, not weekend
        self.assertEqual(self.s(ms(2026, 12, 12, 0, 0)), "weekend")
        self.assertEqual(self.s(ms(2026, 12, 13, 23, 59, 59)), "weekend")
        self.assertEqual(self.s(ms(2026, 12, 14, 0, 0)), "overnight")          # Monday small hours
        self.assertEqual(self.s(ms(2026, 12, 14, 9, 30)), "us_open")

    def test_dst_spring_forward(self):   # US clocks jump Sun 2026-03-08 02:00 EST -> 03:00 EDT
        # Fri Mar 6 (EST, UTC-5) open = 14:30Z ; Mon Mar 9 (EDT, UTC-4) open = 13:30Z
        z = lambda y, mo, d, h, mi, s: int(datetime(y, mo, d, h, mi, s, tzinfo=ZoneInfo("UTC")).timestamp()) * 1000
        self.assertEqual(self.s(z(2026, 3, 6, 14, 29, 59)), "overnight")
        self.assertEqual(self.s(z(2026, 3, 6, 14, 30, 0)), "us_open")
        self.assertEqual(self.s(z(2026, 3, 9, 13, 29, 59)), "overnight")
        self.assertEqual(self.s(z(2026, 3, 9, 13, 30, 0)), "us_open")
        self.assertEqual(self.s(z(2026, 3, 8, 12, 0, 0)), "weekend")

    def test_dst_fall_back(self):        # clocks fall back Sun 2026-11-01 02:00 EDT -> 01:00 EST
        z = lambda y, mo, d, h, mi, s: int(datetime(y, mo, d, h, mi, s, tzinfo=ZoneInfo("UTC")).timestamp()) * 1000
        self.assertEqual(self.s(z(2026, 10, 30, 19, 59, 59)), "us_open")   # Fri 15:59:59 EDT
        self.assertEqual(self.s(z(2026, 10, 30, 20, 0, 0)), "us_after")    # Fri 16:00 EDT
        self.assertEqual(self.s(z(2026, 11, 2, 14, 29, 59)), "overnight")  # Mon 09:29:59 EST
        self.assertEqual(self.s(z(2026, 11, 2, 14, 30, 0)), "us_open")

    def test_fallback_matches_pinned_sessions_when_importable(self):
        import sys
        sys.dont_write_bytecode = True
        p = os.path.join(os.path.dirname(os.path.abspath(C.__file__)), "shared")
        if not os.path.exists(os.path.join(p, "sessions.py")):
            self.skipTest("sessions.py not present")
        import importlib.util
        spec = importlib.util.spec_from_file_location("sessions_for_test", os.path.join(p, "sessions.py"))
        m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
        t = ms(2026, 12, 7, 0, 0)
        for k in range(0, 14 * 24 * 4):   # two weeks every 15 min
            self.assertEqual(self.s(t + k * 900000), m.session_of(t + k * 900000))

    def test_bank_closed_fallback(self):
        self.assertTrue(C._local_bank_closed(ms(2026, 12, 25, 10, 0)))   # Christmas
        self.assertFalse(C._local_bank_closed(ms(2026, 12, 10, 8, 30)))
        self.assertTrue(C._local_bank_closed(ms(2026, 12, 12, 10, 0)))   # Saturday


class Integers(unittest.TestCase):
    def test_to_micro(self):
        self.assertEqual(C.to_micro("48812.97"), 48812970000)
        self.assertEqual(C.to_micro("0.000001"), 1)
        self.assertEqual(C.to_micro("0"), 0)
        self.assertEqual(C.to_micro("48813.30000"), 48813300000)
        self.assertEqual(C.to_micro("0.0000005"), 0)      # half-even
        self.assertEqual(C.to_micro("0.0000015"), 2)
        self.assertEqual(C.to_micro(Decimal("0.585")), 585000)
        self.assertIsInstance(C.to_micro("1"), int)

    def test_no_floats(self):
        with self.assertRaises(TypeError):
            C.to_micro(48812.97)
        for bad in ("nan", "inf", "abc", "", None, True):
            with self.assertRaises(ValueError):
                C.to_micro(bad)

    def test_json_floats_stay_exact(self):
        j = C.jloads(b'{"p": 48788.073142330366, "n": 7}')
        self.assertIsInstance(j["p"], Decimal)
        self.assertEqual(C.to_micro(j["p"]), 48788073142)
        self.assertEqual(str(j["p"]), "48788.073142330366")

    def test_iso(self):
        self.assertEqual(C.iso_to_ms("2026-12-10T05:07:28.291815074Z"), 1796879248291)
        self.assertEqual(C.iso_to_ms("2026-12-10 05:00:23.581058+00"), 1796878823581)
        self.assertEqual(C.iso_to_ms("2026-12-10T05:00:00Z"), 1796878800000)
        with self.assertRaises(ValueError):
            C.iso_to_ms("tomorrow")

    def test_chainlink_signed_answer(self):
        f = C.Fetch("chainlink_polygon", "x", extra={"decimals": 8, "rpc": "r"})
        w = lambda n: format(n % (1 << 256), "064x")
        res = "0x" + w(1) + w(4880000000000) + w(10) + w(20) + w(1)
        out, _ = C.p_chainlink(f, {"result": res})
        self.assertEqual(out["price_micro"], 48800000000)
        self.assertEqual(out["updated_at_ms"], 20000)


class Parsers(unittest.TestCase):
    def test_gamma_resolution_only_when_closed_and_exact(self):
        def ev(closed, prices):
            m = {"id": "1", "slug": "s", "closed": closed, "outcomes": '["Up","Down"]', "outcomePrices": prices,
                 "clobTokenIds": "[]", "description": "d", "endDate": "2026-12-10T05:15:00Z"}
            return [{"id": "9", "markets": [m], "startTime": "2026-12-10T05:00:00Z",
                     "eventMetadata": {"priceToBeat": Decimal("48788.07")}}]
        self.assertEqual(C.p_gamma(None, ev(True, '["0","1"]'))[0]["resolved_outcome"], "Down")
        self.assertEqual(C.p_gamma(None, ev(True, '["1","0"]'))[0]["resolved_outcome"], "Up")
        self.assertIsNone(C.p_gamma(None, ev(False, '["1","0"]'))[0]["resolved_outcome"])
        self.assertIsNone(C.p_gamma(None, ev(True, '["0.505","0.495"]'))[0]["resolved_outcome"])
        self.assertEqual(C.p_gamma(None, ev(True, '["0","1"]'))[0]["price_to_beat_micro"], 48788070000)

    def test_crypto_price_flags_mismatch(self):
        f = C.Fetch("polymarket_crypto_price", "u", extra={"slug": "s", "resolved_outcome": "Down"})
        out, _ = C.p_crypto_price(f, {"openPrice": Decimal("100"), "closePrice": Decimal("101"), "completed": True})
        self.assertEqual(out["implied_outcome"], "Up")
        self.assertIn("INSTANT_PRICE_OUTCOME_MISMATCH", out["_flags"])
        f.extra["resolved_outcome"] = "Up"
        out, _ = C.p_crypto_price(f, {"openPrice": Decimal("100"), "closePrice": Decimal("100"), "completed": True})
        self.assertEqual(out["implied_outcome"], "Up")                  # tie resolves Up
        self.assertNotIn("_flags", out)
        f.extra["resolved_outcome"] = None
        out, _ = C.p_crypto_price(f, {"openPrice": Decimal("100"), "closePrice": None, "completed": False})
        self.assertIsNone(out["implied_outcome"])

    def test_kraken_twap_integer_step_weighted(self):
        B = 1000 * 100                                  # boundary at t=100000 s
        j = {"error": [], "result": {"X": [["100.0", "1", Decimal(str(B - 90)) + Decimal("0.0"), "b", "l", "", 1],
                                          ["200.0", "1", Decimal(str(B - 30)), "b", "l", "", 2]], "last": "1"}}
        f = C.Fetch("kraken_trades_twap60", "u", extra={"boundary": B})
        out, _ = C.p_kraken_trades_twap60(f, j)
        # 30s at 100, 30s at 200 -> 150
        self.assertEqual(out["twap_micro"], 150000000)
        self.assertFalse(out["truncated"])
        j["result"]["X"] = [["100.0", "1", Decimal(str(B - 30)), "b", "l", "", 1]]
        out, _ = C.p_kraken_trades_twap60(f, j)
        self.assertEqual(out["twap_micro"], 100000000)
        self.assertIn("NO_TRADE_BEFORE_WINDOW_START", out["_flags"])

    def test_clock_skew_flag(self):
        f = C.Fetch("kraken_time", "u"); f.req_ms = 10_000_000; f.recv_ms = 10_000_100
        out, _ = C.p_clock(f, {"error": [], "result": {"unixtime": 10_000}})     # server 10000s == local clock -> ~0
        self.assertFalse(out["skew_flag"])
        out, _ = C.p_clock(f, {"error": [], "result": {"unixtime": 9_990}})      # local clock 10 s ahead
        self.assertTrue(out["skew_flag"])
        self.assertGreater(out["skew_ms"], 9000)

    def test_origin_and_kind(self):
        self.assertEqual(C.origin_of("polygon_payout"), "polygon_chain")
        self.assertEqual(C.origin_of("chainlink_polygon"), "chainlink")
        self.assertEqual(C.origin_of("status_kraken"), "kraken")
        self.assertEqual(C.origin_of("okx_mark"), "okx")
        self.assertEqual(C.kind_of("status_coinbase"), "status_claim")
        self.assertEqual(C.kind_of("polymarket_terms"), "terms")
        self.assertEqual(C.kind_of("kraken_ohlc_refetch"), "refetch")


class ChainAndTamper(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.col = C.Collector(mk_args(self.d))
        for k in range(5):
            f = C.Fetch("coinbase_ticker", "https://x/ticker")
            f.status = 200; f.req_ms = 1000 + k; f.recv_ms = 1010 + k
            f.body = json.dumps({"price": "48812.9%d" % k, "trade_id": k, "time": "2026-12-10T05:07:28.291Z"}).encode()
            self.assertTrue(self.col.write_row(f))
        self.col.store.close()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_clean_chain_verifies(self):
        problems, st = V.verify_dir(self.d)
        self.assertEqual(problems, [])
        self.assertEqual(st["rows"], 5)
        self.assertEqual(st["raw_checked"], 5)

    def test_tamper_row_field(self):
        p = os.path.join(self.d, "rows.jsonl")
        t = open(p).read().replace("48812900000", "48999900000", 1)
        self.assertNotEqual(t, open(p).read())
        open(p, "w").write(t)
        problems, _ = V.verify_dir(self.d)
        self.assertTrue(any("entry_hash mismatch" in x for x in problems), problems)

    def test_tamper_delete_row(self):
        p = os.path.join(self.d, "rows.jsonl")
        lines = open(p).read().splitlines(True)
        open(p, "w").write("".join(lines[:2] + lines[3:]))
        problems, _ = V.verify_dir(self.d)
        self.assertTrue(any("chain broken" in x or "seq" in x for x in problems), problems)

    def test_tamper_raw_body(self):
        raw = os.path.join(self.d, "raw")
        fn = sorted(os.listdir(raw))[0]
        open(os.path.join(raw, fn), "wb").write(gzip.compress(b'{"price":"1"}'))
        problems, _ = V.verify_dir(self.d)
        self.assertTrue(any("sha256 mismatch" in x or "does not hash" in x for x in problems), problems)

    def test_missing_raw_body(self):
        raw = os.path.join(self.d, "raw")
        os.unlink(os.path.join(raw, sorted(os.listdir(raw))[0]))
        problems, _ = V.verify_dir(self.d)
        self.assertTrue(any("missing" in x for x in problems), problems)

    def test_cli_exit_codes(self):
        self.assertEqual(V.main([self.d]), 0)
        p = os.path.join(self.d, "rows.jsonl")
        open(p, "a").write("garbage\n")
        self.assertEqual(V.main([self.d]), 1)

    def test_restart_resumes_chain(self):
        col2 = C.Collector(mk_args(self.d))
        self.assertEqual(col2.store.seq, 5)
        f = C.Fetch("coinbase_ticker", "u"); f.status = 200; f.recv_ms = f.req_ms = 5
        f.body = b'{"price":"1.5","trade_id":1,"time":"2026-12-10T05:07:28Z"}'
        col2.write_row(f); col2.store.close()
        self.assertEqual(V.verify_dir(self.d)[0], [])

    def test_torn_tail_recovered_and_flagged(self):
        open(os.path.join(self.d, "rows.jsonl"), "ab").write(b'{"half":')
        col2 = C.Collector(mk_args(self.d)); col2.store.close()
        self.assertTrue(os.path.exists(os.path.join(self.d, "rows.jsonl.torn")))
        problems, _ = V.verify_dir(self.d)
        self.assertTrue(any("torn" in x for x in problems))      # kept visible on purpose


class FailureRows(unittest.TestCase):
    def test_failed_fetch_is_a_row_with_class_latency_origin(self):
        d = tempfile.mkdtemp()
        try:
            col = C.Collector(mk_args(d))
            f = C.do_fetch(C.Fetch("kraken_ticker", "http://127.0.0.1:9/x"))   # closed port
            self.assertFalse(col.write_row(f))
            col.store.close()
            row = json.loads(open(os.path.join(d, "rows.jsonl")).readline())
            self.assertIsNone(row["http_status"])
            self.assertEqual(row["error_class"], "connect")
            self.assertEqual(row["origin"], "kraken")
            self.assertIn("latency_ms", row)
            self.assertTrue(row["error"])
            self.assertEqual(V.verify_dir(d)[0], [])
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_http_error_keeps_body_and_class(self):
        d = tempfile.mkdtemp()
        try:
            col = C.Collector(mk_args(d))
            f = C.Fetch("okx_ticker", "u"); f.status = 429; f.error = "http 429"; f.error_class = "http_429"
            f.body = b'{"msg":"slow down"}'; f.req_ms = 1; f.recv_ms = 5
            self.assertFalse(col.write_row(f)); col.store.close()
            row = json.loads(open(os.path.join(d, "rows.jsonl")).readline())
            self.assertEqual((row["http_status"], row["error_class"], row["latency_ms"]), (429, "http_429", 4))
            self.assertTrue(row["body_sha256"])
        finally:
            shutil.rmtree(d, ignore_errors=True)


class Integrity(unittest.TestCase):
    def mk_exec(self):
        d = tempfile.mkdtemp()
        for n in C.PIN_FILES:
            open(os.path.join(d, n), "w").write("# %s\n" % n)
        sums = "".join("%s  %s\n" % (hashlib.sha256(open(os.path.join(d, n), "rb").read()).hexdigest(), n)
                       for n in C.PIN_FILES)
        open(os.path.join(d, "SHA256SUMS"), "w").write(sums)
        return d

    def test_pin_ok_then_mismatch_then_missing(self):
        d = self.mk_exec()
        try:
            self.assertTrue(C.pin_check(d, frozen={})[0])
            self.assertFalse(C.pin_check(d)[0])      # dummy files do not match the real frozen hashes
            open(os.path.join(d, "brief.py"), "a").write("# edited\n")
            ok, det, _ = C.pin_check(d, frozen={})
            self.assertFalse(ok); self.assertFalse(det["brief.py"]["ok"]); self.assertTrue(det["sessions.py"]["ok"])
            os.unlink(os.path.join(d, "calendar_rules.py"))
            self.assertEqual(C.pin_check(d, frozen={})[1]["calendar_rules.py"]["problem"], "missing file")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_pin_file_must_agree(self):
        d = self.mk_exec()
        try:
            pf = os.path.join(d, "pins.txt")
            open(pf, "w").write("%s  sessions.py\n" % ("0" * 64))
            self.assertFalse(C.pin_check(d, pf, frozen={})[0])
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_brief_invalid_without_id_or_file(self):
        d = self.mk_exec()
        try:
            self.assertFalse(C.load_brief(d, None, None, None)["valid"])
            self.assertFalse(C.load_brief(d, "nope", None, None)["valid"])
            self.assertFalse(C.load_brief(d, "../etc/passwd", None, None)["valid"])
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_run_without_brief_marks_every_row_false(self):
        d, ex = tempfile.mkdtemp(), self.mk_exec()
        try:
            col = C.Collector(mk_args(d, exec_dir=ex))
            import sys
            saved = {k: sys.modules.get(k) for k in ("sessions", "calendar_rules", "brief")}
            try:
                col.startup_checks()
            finally:
                for k, v in saved.items():
                    if v is None:
                        sys.modules.pop(k, None)
                    else:
                        sys.modules[k] = v
            self.assertFalse(col.counts)
            self.assertIn("no_valid_brief", col.reasons)
            f = C.Fetch("coinbase_ticker", "u"); f.status = 200; f.recv_ms = f.req_ms = 5
            f.body = b'{"price":"1.5","trade_id":1,"time":"2026-12-10T05:07:28Z"}'
            col.write_row(f); col.store.close()
            rows = [json.loads(l) for l in open(os.path.join(d, "rows.jsonl"))]
            self.assertEqual(rows[0]["source"], "collector_run_header")
            self.assertTrue(all(r["counts_toward_findings"] is False and "no_valid_brief" in r["reason"] for r in rows))
        finally:
            shutil.rmtree(d, ignore_errors=True); shutil.rmtree(ex, ignore_errors=True)


class Refetch(unittest.TestCase):
    def gamma_body(self, final):
        m = {"id": "1", "slug": "btc-updown-15m-1796877900", "closed": True, "outcomes": '["Up","Down"]',
             "outcomePrices": '["0","1"]', "clobTokenIds": "[]", "description": "rules", "endDate": "2026-12-10T05:00:00Z"}
        return json.dumps([{"id": "9", "markets": [m], "startTime": "2026-12-10T04:45:00Z",
                            "eventMetadata": {"priceToBeat": 48943.775, "finalPrice": final}}]).encode()

    def test_changed_record_is_flagged_and_unchanged_is_not(self):
        d = tempfile.mkdtemp()
        try:
            col = C.Collector(mk_args(d))
            orig = C.p_gamma(None, C.jloads(self.gamma_body(48788.073)))[0]
            snap = {k: C.jsonable(orig.get(k)) for k in C.COMPARE_FIELDS}
            ent = {"slug": orig["slug"], "label": "5m", "original_entry_hash": "ab" * 32,
                   "original_body_sha256": "cd" * 32, "snapshot": snap}
            for final, expect in ((48788.073, False), (48790.5, True)):
                f = C.Fetch("polymarket_gamma_refetch", "u", extra={"entry": ent, "slug": orig["slug"]})
                f.status = 200; f.recv_ms = f.req_ms = 5; f.body = self.gamma_body(final)
                col.write_row(f)
            col.store.close()
            rows = [json.loads(l) for l in open(os.path.join(d, "rows.jsonl"))]
            self.assertEqual([("HISTORICAL_RECORD_CHANGED" in r["flags"]) for r in rows], [False, True])
            self.assertEqual(rows[1]["parsed"]["refetch"]["diffs"]["final_price_micro"], [48788073000, 48790500000])
            self.assertEqual(rows[1]["kind"], "refetch")
            # the fake original_entry_hash used here is not in this chain: verify.py must notice
            self.assertTrue(any("re-fetch row references" in x for x in V.verify_dir(d)[0]))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_candle_change_flagged(self):
        d = tempfile.mkdtemp()
        try:
            col = C.Collector(mk_args(d))
            base = {"1796877840": [1, 2, 3, 4000000, "0.5"]}
            ent = {"slug": "btc-updown-15m-1796877900", "label": "1h", "original_entry_hash": "ab" * 32,
                   "original_body_sha256": "cd" * 32, "snapshot": {}, "candle_base": {"coinbase_candles_refetch": base}}
            S = 1796877900
            for close, expect in (("4", False), ("5", True)):
                f = C.Fetch("coinbase_candles_refetch", "u", extra={"entry": ent, "win": [S - 60, S + 840]})
                f.status = 200; f.recv_ms = f.req_ms = 5
                f.body = ('[[%d, %s, %s, %s, %s, 0.5]]' % (S - 60, "0.000001", "0.000002", "0.000003", close)).encode()
                col.write_row(f)
            col.store.close()
            rows = [json.loads(l) for l in open(os.path.join(d, "rows.jsonl"))]
            self.assertEqual(["HISTORICAL_RECORD_CHANGED" in r["flags"] for r in rows], [False, True])
            self.assertEqual(rows[1]["parsed"]["refetch"]["diffs"]["1796877840"][1][3], 5000000)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_queue_survives_restart_and_registers_once(self):
        d = tempfile.mkdtemp()
        try:
            col = C.Collector(mk_args(d, delays=[300, 3600, 86400]))
            parsed = C.p_gamma(None, C.jloads(self.gamma_body(48788.073)))[0]
            row = {"capture_ms": 1_000_000, "entry_hash": "ef" * 32, "body_sha256": "01" * 32}
            col.register_round(parsed, row); col.register_round(parsed, row)
            col.save_state(); col.store.close()
            col2 = C.Collector(mk_args(d, delays=[300, 3600, 86400]))
            q = col2.state["queue"]
            self.assertEqual([e["label"] for e in q], ["base", "5m", "1h", "24h"])
            self.assertEqual([e["due_ms"] for e in q], [1_000_000, 1_300_000, 4_600_000, 87_400_000])
            self.assertEqual(len(col2.refetch_snapshot(1_000_001)), 1)        # only 'base' due
            self.assertEqual(len(col2.refetch_snapshot(1_300_001)), 2)        # base + 5m
            col2.store.close()
        finally:
            shutil.rmtree(d, ignore_errors=True)


class Terms(unittest.TestCase):
    def test_terms_hash_stable_and_sensitive(self):
        m = {"description": "rules", "feeType": "x", "feeSchedule": {"rate": Decimal("0.05")}, "makerBaseFee": 1000}
        e = {"seriesSlug": "s"}
        a = C.terms_of(e, m)[2]
        self.assertEqual(a, C.terms_of(e, dict(m))[2])
        m2 = dict(m, makerBaseFee=1001)
        self.assertNotEqual(a, C.terms_of(e, m2)[2])
        self.assertNotEqual(a, C.terms_of(e, dict(m, description="rules."))[2])



class FrozenPins(unittest.TestCase):
    def test_real_shared_files_match_frozen_hashes_now(self):
        ex = os.path.join(os.path.dirname(os.path.abspath(C.__file__)), "shared")
        if not os.path.exists(os.path.join(ex, "SHA256SUMS")):
            self.skipTest("shared folder not present")
        ok, det, _ = C.pin_check(ex)
        for n in C.FROZEN_PINS:
            self.assertEqual(det[n]["sha256"], C.FROZEN_PINS[n], n)

    def test_frozen_must_match_even_if_sums_agree(self):
        d = Integrity().mk_exec()
        try:
            n = "sessions.py"
            h = hashlib.sha256(open(os.path.join(d, n), "rb").read()).hexdigest()
            self.assertTrue(C.pin_check(d, frozen={n: h})[0])
            ok, det, _ = C.pin_check(d, frozen={n: "0" * 64})
            self.assertFalse(ok); self.assertFalse(det[n]["ok"])
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_data_api_forbidden(self):
        with self.assertRaises(RuntimeError):
            C.do_fetch(C.Fetch("x", "https://data-api.polymarket.com/trades"))



class NodeId(unittest.TestCase):
    def test_node_id_in_every_row(self):
        d = tempfile.mkdtemp()
        try:
            col = C.Collector(mk_args(d, node_id="pi-1"))
            col.meta_row("collector_start", {})
            f = C.Fetch("coinbase_ticker", "u"); f.status = 200; f.recv_ms = f.req_ms = 5
            f.body = b'{"price":"1.5","trade_id":1,"time":"2026-12-10T05:07:28Z"}'
            col.write_row(f); col.store.close()
            rows = [json.loads(l) for l in open(os.path.join(d, "rows.jsonl"))]
            self.assertEqual({r["node_id"] for r in rows}, {"pi-1"})
        finally:
            shutil.rmtree(d, ignore_errors=True)



import http.server
import threading


class _TimeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    connections = set()

    def do_GET(self):
        body = b'{"iso":"x","epoch":1796879249.354}'
        self.connections.add(self.client_address)
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def log_message(self, *a):
        pass


class TimestampsAndPing(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.col = C.Collector(mk_args(self.d, node_id="n1"))

    def tearDown(self):
        self.col.store.close(); shutil.rmtree(self.d, ignore_errors=True)

    def rows(self):
        self.col.store.fh.flush()
        return [json.loads(l) for l in open(os.path.join(self.d, "rows.jsonl"))]

    def test_every_row_has_wall_and_monotonic_times_and_boot_id(self):
        f = C.do_fetch(C.Fetch("kraken_ticker", "http://127.0.0.1:9/x"))     # real failed request
        self.col.write_row(f)
        self.col.meta_row("collector_start", {})
        for r in self.rows():
            self.assertIsInstance(r["mono_sent_ns"], int)
            self.assertIsInstance(r["mono_recv_ns"], int)
            self.assertGreaterEqual(r["mono_recv_ns"], r["mono_sent_ns"])
            self.assertGreaterEqual(r["recv_ms"], r["sent_ms"])
            self.assertEqual(r["recv_ms"], r["capture_ms"])
            self.assertEqual(r["sent_ms"], r["request_ms"])
            self.assertEqual(r["boot_id"], self.col.boot_id)
        self.assertRegex(self.col.boot_id, r"^[0-9a-f-]+:[0-9a-f]{12}$|^noboot:[0-9a-f]{12}$")

    def test_boot_id_differs_between_runs(self):
        other = C.Collector(mk_args(tempfile.mkdtemp()))
        try:
            self.assertNotEqual(other.boot_id, self.col.boot_id)
            self.assertNotEqual(other.run_id, self.col.run_id)
        finally:
            other.store.close(); shutil.rmtree(other.out, ignore_errors=True)

    def test_venue_timestamp_present_lag_computed(self):
        f = C.Fetch("coinbase_ticker", "u"); f.status = 200; f.req_ms = 1_796_879_250_000; f.recv_ms = 1_796_879_250_120
        f.mono_sent_ns, f.mono_recv_ns = 10, 20
        f.body = b'{"price":"1.5","trade_id":1,"time":"2026-12-10T05:07:28.291815074Z"}'
        self.col.write_row(f)
        r = self.rows()[-1]
        self.assertEqual(r["venue_ts_ms"], 1796879248291)
        self.assertEqual(r["venue_ts_kind"], "event")
        self.assertIsNone(r["venue_ts_reason"])
        self.assertEqual(r["venue_lag_ms"], 1_796_879_250_120 - 1796879248291)

    def test_missing_venue_timestamp_is_null_with_reason_never_defaulted(self):
        f = C.Fetch("kraken_ticker", "u"); f.status = 200; f.req_ms = f.recv_ms = 5; f.mono_sent_ns = f.mono_recv_ns = 1
        f.body = b'{"error":[],"result":{"XXBTZUSD":{"a":["1","1","1"],"b":["1","1","1"],"c":["1","1"],"o":"1"}}}'
        self.col.write_row(f)
        r = self.rows()[-1]
        self.assertIsNone(r["venue_ts_ms"]); self.assertIsNone(r["venue_lag_ms"])
        self.assertIn("no timestamp", r["venue_ts_reason"])
        # failed fetch: null + reason too
        g = C.do_fetch(C.Fetch("coinbase_ticker", "http://127.0.0.1:9/x")); self.col.write_row(g)
        r = self.rows()[-1]
        self.assertIsNone(r["venue_ts_ms"]); self.assertIn("no usable response", r["venue_ts_reason"])
        # field absent inside a source that normally has one
        h = C.Fetch("okx_mark", "u"); h.status = 200; h.req_ms = h.recv_ms = 5; h.mono_sent_ns = h.mono_recv_ns = 1
        h.body = b'{"code":"0","msg":"","data":[{"instId":"BTC-USDT-SWAP","markPx":"1.5","ts":"x"}]}'
        self.col.write_row(h)                       # ts not an int -> parse failure -> null + reason
        self.assertIsNone(self.rows()[-1]["venue_ts_ms"])

    def test_ping_warm_connection_and_rtt(self):
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TimeHandler)
        th = threading.Thread(target=srv.serve_forever, daemon=True); th.start()
        try:
            pool = C.PingPool()
            url = "http://127.0.0.1:%d/time" % srv.server_address[1]
            fs = []
            for _ in range(3):
                f = C.Fetch("ping_coinbase", url); f.extra["warm"] = pool.one(f); fs.append(f)
            self.assertEqual([f.extra["warm"] for f in fs], [False, True, True])     # first request sets the socket up
            self.assertEqual(len({c for c in _TimeHandler.connections if c[0] == "127.0.0.1"}) >= 1, True)
            for f in fs:
                self.assertTrue(self.col.write_row(f))
            rows = self.rows()
            self.assertEqual([r["parsed"]["new_connection"] for r in rows], [True, False, False])
            for r in rows:
                self.assertEqual(r["kind"], "ping"); self.assertEqual(r["origin"], "coinbase")
                self.assertGreater(r["parsed"]["rtt_ns"], 0)
                self.assertEqual(r["parsed"]["rtt_ns"], r["mono_recv_ns"] - r["mono_sent_ns"])
                self.assertEqual(r["venue_ts_ms"], 1796879249354)       # ping row carries the server time
            pool.drop(C.urllib.parse.urlsplit(url))
        finally:
            srv.shutdown(); srv.server_close()

    def test_ping_failure_is_a_row_and_drops_connection(self):
        pool = C.PingPool()
        f = C.Fetch("ping_okx", "http://127.0.0.1:9/time"); f.extra["warm"] = pool.one(f)
        self.assertEqual(f.error_class, "connect")
        self.assertFalse(self.col.write_row(f))
        r = self.rows()[-1]
        self.assertEqual((r["origin"], r["kind"], r["http_status"]), ("okx", "ping", None))
        self.assertIsNone(r["venue_ts_ms"])

    def test_ping_job_covers_five_venues(self):
        import inspect
        src = inspect.getsource(C.job_ping)
        for n in ("ping_coinbase", "ping_kraken", "ping_okx", "ping_polymarket_clob", "ping_polygon_rpc"):
            self.assertIn(n, src)
        self.assertEqual(C.origin_of("ping_polygon_rpc"), "polygon_chain")
        self.assertEqual(C.origin_of("ping_polymarket_clob"), "polymarket")
        self.assertEqual(C.PING_EVERY_S, 5)


if __name__ == "__main__":
    unittest.main()

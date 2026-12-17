#!/usr/bin/env python3
"""Failing-first tests for the collector/verify fail-open bugs in the stress-test report.

Usage:  python3 -B tests/test_hardening.py <dir containing collector.py + verify.py>
Stdlib only. No network: synthetic bodies are fed straight into Collector.write_row(), and verify.py is run
as a subprocess on local temp folders. Exit 0 only if every test passes.

A collector attack PASSES the test only if write_row recorded an error row (returned False, error set).
A verify attack PASSES the test only if verify.py exits non-zero AND prints a PROBLEM line.
"""
import warnings; warnings.simplefilter("ignore", ResourceWarning)
import argparse, gzip, hashlib, json, os, shutil, subprocess, sys, tempfile, time, unittest

sys.dont_write_bytecode = True
TARGET = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else ".")
sys.argv = [sys.argv[0]]
sys.path.insert(0, TARGET)
import collector as C  # noqa: E402

VERIFY = os.path.join(TARGET, "verify.py")
GEN = "0" * 64
T = '"trade_id":1,"time":"2026-12-10T05:07:28.291Z"'


def canon(o):
    return json.dumps(o, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def ehash(row):
    return hashlib.sha256(canon({k: v for k, v in row.items() if k != "entry_hash"}).encode("ascii")).hexdigest()


def mk_collector(d):
    a = argparse.Namespace(out=d, once=True, events="/nonexistent", exec_dir="/nonexistent", brief_id=None,
                           pin_file=None, delays=[60, 120], failure_probe=False, node_id="hardening")
    return C.Collector(a)


def feed(col, source, body, extra=None):
    f = C.Fetch(source, "https://synthetic.invalid/x", extra=extra)
    f.status = 200; f.req_ms = 1000; f.recv_ms = 1010
    f.body = body if isinstance(body, bytes) else body.encode()
    ok = col.write_row(f)
    with open(os.path.join(col.store.out, "rows.jsonl")) as fh:
        rows = [json.loads(l) for l in fh if l.strip()]
    return ok, rows[-1]


def read_rows(p):
    with open(p, "rb") as fh:
        return [json.loads(l) for l in fh.read().decode().split("\n") if l]


def write_rows(p, rows):
    with open(p, "wb") as fh:
        fh.write(("\n".join(canon(r) for r in rows) + "\n").encode("ascii"))


def rechain(rows):
    prev = GEN
    for n, r in enumerate(rows, 1):
        r["seq"] = n; r["prev_hash"] = prev; r["entry_hash"] = ehash(r); prev = r["entry_hash"]
    return rows


def set_rewrite(rows, i, key, val, where="parsed"):
    (rows[i][where] if where else rows[i])[key] = val
    prev = GEN
    for r in rows:
        r["prev_hash"] = prev; r["entry_hash"] = ehash(r); prev = r["entry_hash"]
    return rows


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="hardening-")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    # collector helpers
    def assert_error_row(self, source, body, extra=None):
        col = mk_collector(self.d)
        try:
            ok, row = feed(col, source, body, extra)
        finally:
            col.store.close()
        self.assertTrue(ok is False and row.get("error"),
                        "FAILED OPEN: row accepted as ok, parsed=%s" % json.dumps(row.get("parsed"), sort_keys=True))

    def assert_ok_row(self, source, body, extra=None):
        col = mk_collector(self.d)
        try:
            ok, row = feed(col, source, body, extra)
        finally:
            col.store.close()
        self.assertTrue(ok is True and not row.get("error"), "CONTROL WRONGLY REJECTED: %s" % row.get("error"))
        return row

    # chain helpers
    def build_chain(self, n=6):
        d = os.path.join(self.d, "data")
        col = mk_collector(d)
        for k in range(n):
            f = C.Fetch("coinbase_ticker", "https://synthetic.invalid/x"); f.status = 200
            f.req_ms = 1000 + k; f.recv_ms = 1010 + k
            f.body = json.dumps({"price": "48812.9%d" % k, "trade_id": k, "time": "2026-12-10T05:07:28.291Z"}).encode()
            self.assertTrue(col.write_row(f), "chain fixture row rejected")
        col.store.close()
        return d

    def verify(self, d, *extra):
        r = subprocess.run([sys.executable, "-B", VERIFY, d] + list(extra), capture_output=True, text=True, timeout=60,
                           env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        return r.returncode, r.stdout + r.stderr

    def assert_verify_ok(self, d, *extra):
        rc, out = self.verify(d, *extra)
        self.assertTrue(rc == 0 and "VERIFY OK" in out, "CONTROL WRONGLY REJECTED rc=%s: %s" % (rc, out))

    def assert_verify_fails(self, d, *extra, needle=None):
        rc, out = self.verify(d, *extra)
        self.assertTrue(rc != 0 and "PROBLEM:" in out, "FAILED OPEN: verify rc=%s: %s" % (rc, out.strip()))
        if needle:
            self.assertIn(needle, out)

    def rows_path(self, d):
        return os.path.join(d, "rows.jsonl")


# ---------------------------------------------------------------- collector.py write_row / p_coinbase_ticker
class CollectorBugs(Base):
    def test_COL_P08_negative_price(self):
        self.assert_error_row("coinbase_ticker", '{"price":"-5",%s}' % T)

    def test_COL_P09_zero_price(self):
        self.assert_error_row("coinbase_ticker", '{"price":"0",%s}' % T)

    def test_COL_P10_absurd_magnitude_1e400(self):
        self.assert_error_row("coinbase_ticker", '{"price":"1e400",%s}' % T)

    def test_COL_P11_absurd_finite_price(self):
        self.assert_error_row("coinbase_ticker", '{"price":"99999999999999",%s}' % T)

    def test_COL_P15_future_exchange_time_2099(self):
        self.assert_error_row("coinbase_ticker",
                              '{"price":"48812.9","trade_id":1,"time":"2099-01-01T00:00:00Z"}')

    def test_COL_P19_crossed_book_bid_gt_ask(self):
        self.assert_error_row("coinbase_ticker", '{"price":"100","bid":"101","ask":"99",%s}' % T)


# ---------------------------------------------------------------- verify.py hash chain
class VerifyBugs(Base):
    def test_CH_COL_09_empty_rows_file(self):
        d = self.build_chain()
        with open(self.rows_path(d), "wb"):
            pass
        self.assert_verify_fails(d)

    def test_CH_COL_13_blank_line_mid_file(self):
        d = self.build_chain()
        p = self.rows_path(d)
        with open(p, "rb") as fh:
            b = fh.read()
        i = b.index(b"\n", b.index(b"\n") + 1) + 1
        with open(p, "wb") as fh:
            fh.write(b[:i] + b"\n" + b[i:])
        self.assert_verify_fails(d)

    def _mut(self, key, val, where="parsed", i=2):
        d = self.build_chain()
        rows = read_rows(self.rows_path(d))
        set_rewrite(rows, i, key, val, where)
        write_rows(self.rows_path(d), rows)
        return d

    def test_CH_COL_18_float_price_micro(self):
        self.assert_verify_fails(self._mut("price_micro", 48812.9))

    def test_CH_COL_19_nan_price_micro(self):
        self.assert_verify_fails(self._mut("price_micro", float("nan")))

    def test_CH_COL_20_bool_price_micro(self):
        self.assert_verify_fails(self._mut("price_micro", True))

    def test_CH_COL_21_negative_price_micro(self):
        self.assert_verify_fails(self._mut("price_micro", -1))

    def test_CH_COL_22_float_seq(self):
        d = self.build_chain()
        rows = read_rows(self.rows_path(d))
        rows[0]["seq"] = 1.0; rows[0]["entry_hash"] = ehash(rows[0])
        prev = rows[0]["entry_hash"]
        for r in rows[1:]:
            r["prev_hash"] = prev; r["entry_hash"] = ehash(r); prev = r["entry_hash"]
        write_rows(self.rows_path(d), rows)
        self.assert_verify_fails(d)

    def _anchored(self, d):
        rows = read_rows(self.rows_path(d))
        with open(os.path.join(d, "anchor.json"), "w") as fh:
            json.dump({"rows": len(rows), "head": rows[-1]["entry_hash"]}, fh)

    def test_CH_COL_11_tail_truncation_with_anchor(self):
        # Known chain limitation without an anchor. With an anchor (row count + head) it must fail loudly.
        d = self.build_chain()
        self._anchored(d)
        rows = read_rows(self.rows_path(d))
        write_rows(self.rows_path(d), rows[:-2])
        self.assert_verify_fails(d, needle="ERR_ANCHOR_MISMATCH")

    def test_CH_COL_12_full_rewrite_with_anchor(self):
        d = self.build_chain()
        self._anchored(d)
        rows = read_rows(self.rows_path(d))
        rows[2]["parsed"]["price_micro"] = 1
        prev = GEN
        for r in rows:
            r["prev_hash"] = prev; r["entry_hash"] = ehash(r); prev = r["entry_hash"]
        write_rows(self.rows_path(d), rows)
        self.assert_verify_fails(d, needle="ERR_ANCHOR_MISMATCH")


# ---------------------------------------------------------------- extra fail-closed requirements from the task
GAMMA = [{"id": "1", "markets": [{"id": "2", "slug": "btc-updown-15m-1", "outcomes": '["Up","Down"]',
          "outcomePrices": '["%s","%s"]', "description": "d"}]}]


def gamma_body(up, down):
    g = json.loads(json.dumps(GAMMA)); g[0]["markets"][0]["outcomePrices"] = '["%s","%s"]' % (up, down)
    return json.dumps(g)


class ExtraFailClosed(Base):
    def test_X01_gamma_outcome_price_above_1(self):
        self.assert_error_row("polymarket_gamma", gamma_body("1.5", "-0.5"))

    def test_X02_gamma_negative_outcome_price(self):
        self.assert_error_row("polymarket_gamma", gamma_body("-0.2", "1.2"))

    def test_X03_clob_book_price_above_1(self):
        self.assert_error_row("polymarket_clob_book", json.dumps(
            {"asset_id": "1", "timestamp": "1765343248291", "bids": [{"price": "1.7", "size": "5"}],
             "asks": [{"price": "1.9", "size": "5"}]}), extra={"outcome": "Up", "slug": "s"})

    def test_X04_verify_zero_price_micro_rechained(self):
        d = VerifyBugs._mut(self, "price_micro", 0)
        self.assert_verify_fails(d)

    def test_X05_verify_crossed_book_rechained(self):
        d = self.build_chain()
        rows = read_rows(self.rows_path(d))
        rows[2]["parsed"]["bid_micro"] = 101000000; rows[2]["parsed"]["ask_micro"] = 99000000
        prev = GEN
        for r in rows:
            r["prev_hash"] = prev; r["entry_hash"] = ehash(r); prev = r["entry_hash"]
        write_rows(self.rows_path(d), rows)
        self.assert_verify_fails(d, needle="ERR_CROSSED_BOOK")

    def test_X06_verify_future_venue_ts_rechained(self):
        d = VerifyBugs._mut(self, "venue_ts_ms", 4070908800000, where=None)
        self.assert_verify_fails(d, needle="future")

    def test_X07_verify_non_monotonic_venue_event_time(self):
        d = self.build_chain()
        rows = read_rows(self.rows_path(d))
        rows[3]["venue_ts_ms"] = rows[2]["venue_ts_ms"] - 60000
        prev = GEN
        for r in rows:
            r["prev_hash"] = prev; r["entry_hash"] = ehash(r); prev = r["entry_hash"]
        write_rows(self.rows_path(d), rows)
        self.assert_verify_fails(d, needle="ERR_NON_MONOTONIC")

    def test_X08_verify_duplicate_row_rechained_same_seq(self):
        d = self.build_chain()
        rows = read_rows(self.rows_path(d))
        rows.insert(3, json.loads(json.dumps(rows[2])))
        write_rows(self.rows_path(d), rows)  # verbatim duplicate: seq repeats
        self.assert_verify_fails(d)

    def test_X09_verify_broken_chain_prev_hash(self):
        d = self.build_chain()
        rows = read_rows(self.rows_path(d))
        rows[3]["prev_hash"] = "f" * 64
        write_rows(self.rows_path(d), rows)
        self.assert_verify_fails(d, needle="chain broken")

    def test_X10_verify_anchor_matching_passes(self):
        d = self.build_chain()
        VerifyBugs._anchored(self, d)
        self.assert_verify_ok(d)


# ---------------------------------------------------------------- controls: valid input must still be accepted
class Controls(Base):
    def test_CTRL_collector_valid_ticker(self):
        self.assert_ok_row("coinbase_ticker", '{"price":"48812.90",%s}' % T)

    def test_CTRL_collector_valid_book(self):
        self.assert_ok_row("coinbase_ticker", '{"price":"100","bid":"99","ask":"101",%s}' % T)

    def test_CTRL_collector_gamma_outcome_prices_in_range(self):
        self.assert_ok_row("polymarket_gamma", gamma_body("0.62", "0.38"))

    def test_CTRL_verify_clean_chain(self):
        self.assert_verify_ok(self.build_chain())


if __name__ == "__main__":
    print("target:", TARGET)
    unittest.main(verbosity=2)

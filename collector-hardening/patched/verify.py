#!/usr/bin/env python3
"""Re-check a collector data folder. Exit 0 = clean, 1 = any problem (printed), 2 = usage.

Checks: rows.jsonl hash chain (prev_hash/entry_hash over sorted-key canonical JSON, contiguous seq from 1,
genesis prev_hash), each row's canonical byte form, every referenced raw body (exists, gunzips, sha256 and
length match), every file under raw/ (name == sha256 of its content), re-fetch rows point at an earlier row.
Stdlib only, read-only.
"""
import gzip
import hashlib
import json
import os
import sys

GENESIS = "0" * 64


def canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def entry_hash_of(row):
    return hashlib.sha256(canon({k: v for k, v in row.items() if k != "entry_hash"}).encode("ascii")).hexdigest()


def type_problems(obj, path="row", under_micro=False):
    """prior fix: integer-only evidence. Any float (incl. NaN/Infinity) anywhere is refused; every value under a key
    ending in _micro must be a non-negative int (bool refused). Hash recomputation cannot hide these."""
    out = []
    if isinstance(obj, bool):
        if under_micro:
            out.append("ERR_INVALID_TYPE: %s is bool (integer base units required)" % path)
    elif isinstance(obj, float):
        out.append("ERR_INVALID_TYPE: %s is float %r (integer base units only)" % (path, obj))
    elif isinstance(obj, int):
        if under_micro and obj < 0:
            out.append("ERR_OUT_OF_RANGE: %s is negative (%d)" % (path, obj))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            out += type_problems(v, "%s.%s" % (path, k), under_micro or str(k).endswith("_micro"))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out += type_problems(v, "%s[%d]" % (path, i), under_micro)
    elif under_micro and obj is not None:
        out.append("ERR_INVALID_TYPE: %s is %s (integer base units required)" % (path, type(obj).__name__))
    return out


# hardening (2026-12-16)
import time
PROB_SOURCES = ("polymarket_gamma", "polymarket_gamma_refetch", "polymarket_clob_book")
PROB_MAX_MICRO = 1_000_000
PROB_KEYS = ("bestBid_micro", "bestAsk_micro", "lastTradePrice_micro", "best_bid_micro", "best_ask_micro", "mid_micro")
FUTURE_SKEW_MS = 5 * 60 * 1000
ANCHOR_NAME = "anchor.json"  # optional external anchor copy: {"rows": N, "head": <last entry_hash>}
SPOT_PRICE_KEYS = ("price_micro", "bid_micro", "ask_micro", "last_micro", "mark_micro", "index_micro",
                   "open_micro", "close_micro", "high_micro", "low_micro", "open_today_micro",
                   "price_to_beat_micro", "final_price_micro")


def _walk_ints(obj, path="row"):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk_ints(v, "%s.%s" % (path, k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk_ints(v, "%s[%d]" % (path, i))
    else:
        yield path, obj


def semantic_problems(row, now_ms):
    """Content checks the hash chain cannot see: zero/absurd spot prices, [0,1] outcome prices, crossed books,
    future venue timestamps. Only healthy rows (error is null) are judged; error rows carry parsed={}."""
    out = []
    if not isinstance(row, dict) or row.get("error") is not None:
        return out
    src = row.get("source")
    parsed = row.get("parsed")
    if not isinstance(parsed, dict):
        return out
    for path, v in _walk_ints(parsed, "parsed"):
        key = path.rsplit(".", 1)[-1].split("[")[0]
        if type(v) is not int:
            continue  # type problems are reported by type_problems
        if src in PROB_SOURCES and (key in PROB_KEYS or "outcome_prices_micro" in path):
            if v < 0 or v > PROB_MAX_MICRO:
                out.append("ERR_OUT_OF_RANGE: %s=%d outside [0, 1]" % (path, v))
        elif key in SPOT_PRICE_KEYS and v == 0:
            out.append("ERR_OUT_OF_RANGE: %s is zero" % path)
    for b, a in (("bid_micro", "ask_micro"), ("best_bid_micro", "best_ask_micro"), ("bestBid_micro", "bestAsk_micro")):
        if type(parsed.get(b)) is int and type(parsed.get(a)) is int and parsed[b] > parsed[a]:
            out.append("ERR_CROSSED_BOOK: %s %d > %s %d" % (b, parsed[b], a, parsed[a]))
    vts = row.get("venue_ts_ms")
    if type(vts) is int and vts > now_ms + FUTURE_SKEW_MS:
        out.append("ERR_OUT_OF_RANGE: venue_ts_ms %d is in the future" % vts)
    return out


def verify_dir(data, expect_rows=None, expect_head=None):
    problems, stats = [], {"rows": 0, "raw_checked": 0, "counts_true": 0, "counts_false": 0}
    rows_path = os.path.join(data, "rows.jsonl")
    raw_dir = os.path.join(data, "raw")
    if not os.path.exists(rows_path):
        return ["rows.jsonl missing"], stats
    with open(rows_path, "rb") as fh:
        blob = fh.read()
    if blob and not blob.endswith(b"\n"):
        problems.append("rows.jsonl: torn/unterminated last line")
    if os.path.exists(rows_path + ".torn"):
        problems.append("rows.jsonl.torn exists (a crash left a partial line; inspect it)")
    prev, seq, seen = GENESIS, 0, set()
    now_ms = int(time.time() * 1000)
    last_mono = {}      # boot_id -> last mono_recv_ns
    last_venue = {}     # (source, boot_id) -> last venue event ts
    seen_seq = set()
    head = GENESIS
    parts = blob.split(b"\n")
    for n, line in enumerate(parts, 1):
        if not line:
            if n < len(parts):  # prior fix: only the final empty piece after the last newline is allowed
                problems.append("line %d: ERR_NONCANONICAL: blank line inside rows.jsonl" % n)
            continue
        try:
            row = json.loads(line.decode("utf-8"))
        except ValueError:
            problems.append("line %d: not JSON" % n); continue
        if not isinstance(row, dict):
            problems.append("line %d: ERR_INVALID_TYPE: row is not a JSON object" % n); stats["rows"] += 1; continue
        stats["rows"] += 1
        if canon(row).encode("ascii") != line:
            problems.append("line %d: not canonical sorted-key JSON" % n)
        if type(row.get("seq")) is not int:  # prior fix: 1.0 / True used to pass because 1.0 == 1 == True
            problems.append("line %d: ERR_INVALID_TYPE: seq %r is not an int" % (n, row.get("seq")))
        elif row.get("seq") != seq + 1:
            problems.append("line %d: seq %r, expected %d" % (n, row.get("seq"), seq + 1))
        for tp in type_problems(row)[:5]:
            problems.append("line %d: %s" % (n, tp))
        if row.get("prev_hash") != prev:
            problems.append("line %d: prev_hash does not match previous entry_hash (chain broken)" % n)
        if entry_hash_of(row) != row.get("entry_hash"):
            problems.append("line %d: entry_hash mismatch (row altered)" % n)
        for sp in semantic_problems(row, now_ms):
            problems.append("line %d: %s" % (n, sp))
        sq = row.get("seq")
        if type(sq) is int:
            if sq in seen_seq:
                problems.append("line %d: ERR_DUPLICATE: seq %d already seen" % (n, sq))
            seen_seq.add(sq)
        eh = row.get("entry_hash")
        if isinstance(eh, str) and eh in seen:
            problems.append("line %d: ERR_DUPLICATE: entry_hash already seen" % n)
        boot = row.get("boot_id")
        mr = row.get("mono_recv_ns")
        if type(mr) is int and isinstance(boot, str):
            if boot in last_mono and mr < last_mono[boot]:
                problems.append("line %d: ERR_NON_MONOTONIC: mono_recv_ns %d < previous %d" % (n, mr, last_mono[boot]))
            last_mono[boot] = mr
        vts = row.get("venue_ts_ms")
        if row.get("venue_ts_kind") == "event" and type(vts) is int and row.get("error") is None:
            k = (row.get("source"), boot)
            if k in last_venue and vts < last_venue[k]:
                problems.append("line %d: ERR_NON_MONOTONIC: venue event time %d < previous %d for %s" % (n, vts, last_venue[k], row.get("source")))
            last_venue[k] = vts
        if isinstance(eh, str):
            head = eh
        prev = row.get("entry_hash")
        seq = row["seq"] if type(row.get("seq")) is int else seq + 1
        seen.add(row.get("entry_hash"))
        stats["counts_true" if row.get("counts_toward_findings") else "counts_false"] += 1
        sha = row.get("body_sha256")
        if sha:
            p = os.path.join(raw_dir, sha + ".gz")
            stats["raw_checked"] += 1
            if not os.path.exists(p):
                problems.append("line %d: raw body %s missing" % (n, sha[:12]))
            else:
                try:
                    with open(p, "rb") as fh:
                        body = gzip.decompress(fh.read())
                    if hashlib.sha256(body).hexdigest() != sha:
                        problems.append("line %d: raw body sha256 mismatch for %s" % (n, sha[:12]))
                    elif row.get("body_len") is not None and len(body) != row["body_len"]:
                        problems.append("line %d: raw body length differs from body_len" % n)
                except Exception as e:
                    problems.append("line %d: raw body unreadable (%s)" % (n, e))
        ref = (row.get("parsed") or {}).get("refetch", {}).get("original_entry_hash") if isinstance(row.get("parsed"), dict) else None
        if ref and ref not in seen:
            problems.append("line %d: re-fetch row references an original row that is not earlier in the chain" % n)
    if stats["rows"] == 0:  # prior fix: an empty chain is not evidence
        problems.append("ERR_EMPTY_EVIDENCE: rows.jsonl has no rows (INSUFFICIENT_EVIDENCE, not OK)")
    # optional anchor: detects tail truncation / full rewrite, which an unanchored chain cannot see
    anchor_path = os.path.join(data, ANCHOR_NAME)
    if os.path.exists(anchor_path):
        try:
            with open(anchor_path, "rb") as fh:
                anc = json.loads(fh.read().decode("utf-8"))
            if not isinstance(anc, dict) or type(anc.get("rows")) is not int or not isinstance(anc.get("head"), str):
                problems.append("ERR_ANCHOR: anchor.json must be {rows:int, head:str}")
            else:
                expect_rows = anc["rows"] if expect_rows is None else expect_rows
                expect_head = anc["head"] if expect_head is None else expect_head
        except Exception as e:
            problems.append("ERR_ANCHOR: anchor.json unreadable (%s)" % e)
    if expect_rows is not None and stats["rows"] != expect_rows:
        problems.append("ERR_ANCHOR_MISMATCH: %d rows, anchor says %d (truncation or insertion)" % (stats["rows"], expect_rows))
    if expect_head is not None and head != expect_head:
        problems.append("ERR_ANCHOR_MISMATCH: head %s != anchored head %s (rewrite or truncation)" % (head[:12], expect_head[:12]))
    if os.path.isdir(raw_dir):
        for fn in sorted(os.listdir(raw_dir)):
            if not fn.endswith(".gz"):
                continue
            try:
                with open(os.path.join(raw_dir, fn), "rb") as fh:
                    body = gzip.decompress(fh.read())
            except Exception as e:
                problems.append("raw/%s unreadable (%s)" % (fn, e)); continue
            if hashlib.sha256(body).hexdigest() != fn[:-3]:
                problems.append("raw/%s: content does not hash to its name" % fn)
    return problems, stats


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    expect_rows = expect_head = None
    pos = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--expect-rows" and i + 1 < len(argv):
            try:
                expect_rows = int(argv[i + 1])
            except ValueError:
                print("usage: --expect-rows N"); return 2
            i += 2; continue
        if a == "--expect-head" and i + 1 < len(argv):
            expect_head = argv[i + 1]; i += 2; continue
        pos.append(a); i += 1
    if len(pos) != 1 or pos[0] in ("-h", "--help"):
        print(__doc__); return 2
    problems, st = verify_dir(pos[0], expect_rows, expect_head)
    print("rows=%d raw_bodies_checked=%d counts_toward_findings(true/false)=%d/%d head_ok=%s" % (
        st["rows"], st["raw_checked"], st["counts_true"], st["counts_false"], not problems))
    for p in problems[:30]:
        print("PROBLEM:", p)
    if len(problems) > 30:
        print("... and %d more" % (len(problems) - 30))
    print("VERIFY FAILED" if problems else "VERIFY OK")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

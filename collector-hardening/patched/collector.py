#!/usr/bin/env python3
"""READ-ONLY collector for Bitcoin 15-minute prediction rounds  (DRAFT).

Run:  python3 collector.py --out ./data          (loops until Ctrl-C / SIGTERM)
      python3 collector.py --out ./data --once   (one cycle of every source, then exit)

No keys, no auth, no orders, no wallet: public GET endpoints, plus one
read-only JSON-RPC eth_call (latestRoundData) to a public Polygon RPC.
Python 3 standard library only.

Every fetched response -> raw body saved (gzip) under data/raw/<sha256>.gz FIRST,
then one JSONL row appended to data/rows.jsonl, flushed and fsynced. Rows are
hash-chained (prev_hash / entry_hash over sorted-key canonical JSON).
Money: prices are integer micro-USD (price x 1,000,000, parsed with Decimal, never
float); probabilities are integer micro-units (p x 1,000,000). Raw strings kept.
"""
import argparse
import concurrent.futures as cf
import gzip
import hashlib
import http.client
import json
import logging
import os
import random
import re
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

VERSION = "0.1-draft"
UA = "SovereignNexus-collector-draft/0.1 (read-only)"
GENESIS = "0" * 64
ROUND_S = 900
HTTP_TIMEOUT = 8
HEARTBEAT_EVERY_S = 20          # mandatory max is 60
SKEW_FLAG_MS = 1000
NEAR_S = 30                     # +/- seconds around a 15-min boundary = "near close"
NEAR_EVERY_S = 10
FAR_EVERY_S = 60
BACKOFF_BASE_S = 5
BACKOFF_MAX_S = 300

COINBASE = "https://api.exchange.coinbase.com"
KRAKEN = "https://api.kraken.com"
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
POLYGON_RPCS = ["https://polygon-bor-rpc.publicnode.com", "https://1rpc.io/matic",
                "https://polygon.drpc.org"]
CL_BTCUSD_POLYGON = "0xc907E116054Ad103354f2D350FD2514433D57F6f"  # proxy, Chainlink BTC/USD, Polygon PoS
SEL_LATEST_ROUND = "0xfeaf968c"   # latestRoundData()
SEL_DECIMALS = "0x313ce567"       # decimals()
DATASTREAMS_URL = "https://api.dataengine.chain.link/api/v1/reports/latest"
OKX = "https://www.okx.com"
PM_WEB = "https://polymarket.com"
POSITION_MANAGER_V2 = "0x006F54F7f9A22e0000CC2AB60031000000ae9fEF"   # Polymarket v2 PositionManager (Polygon)
SEL_GET_PAYOUT = "0x4c619e4c"                                         # getPayout(uint256 positionId, uint256 amount)
STATUS_PAGES = {"status_polymarket": "https://status.polymarket.com/api/v2/summary.json",
                "status_coinbase": "https://status.coinbase.com/api/v2/summary.json",
                "status_kraken": "https://status.kraken.com/api/v2/summary.json"}
STATUS_EVERY_S = 300
PING_EVERY_S = 5
REFETCH_DELAYS_S = [300, 3600, 86400]   # +5 min, +1 h, +24 h after settlement is confirmed
REFETCH_LABELS = {300: "5m", 3600: "1h", 86400: "24h"}
COMPARE_FIELDS = ["found", "price_to_beat_micro", "final_price_micro", "resolved_outcome",
                  "outcome_prices_micro", "closed", "terms_sha256"]

ORIGIN = [("coinbase_", "coinbase"), ("kraken_", "kraken"), ("okx_", "okx"), ("polymarket_", "polymarket"),
          ("chainlink_", "chainlink"), ("polygon_payout", "polygon_chain"), ("status_polymarket", "polymarket"), ("ping_polymarket", "polymarket"), ("ping_coinbase", "coinbase"),
          ("ping_kraken", "kraken"), ("ping_okx", "okx"), ("ping_polygon", "polygon_chain"),
          ("status_coinbase", "coinbase"), ("status_kraken", "kraken"), ("collector_", "collector")]


def origin_of(source):
    for p, o in ORIGIN:
        if source.startswith(p):
            return o
    return "collector"


def kind_of(source):
    if source.startswith("status_"):
        return "status_claim"
    if source in ("polymarket_terms", "polymarket_fee_rate", "polymarket_tick_size"):
        return "terms"
    if source.endswith("_refetch"):
        return "refetch"
    if source.startswith("ping_"):
        return "ping"
    if source.startswith("collector_") or source == "chainlink_datastreams":
        return "meta"
    return "observation"


def jsonable(o):
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, dict):
        return {str(k): jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [jsonable(x) for x in o]
    return o

ET = ZoneInfo("America/New_York")
log = logging.getLogger("collector")

# ---------------------------------------------------------------- integer parsing
def to_micro(s):
    """Decimal string/number -> integer x1,000,000 (ROUND_HALF_EVEN). Never float."""
    if isinstance(s, bool) or s is None:
        raise ValueError("not a number: %r" % (s,))
    if isinstance(s, float):
        raise TypeError("float refused; pass the decimal string")
    try:
        d = Decimal(str(s).strip())
    except InvalidOperation:
        raise ValueError("not a decimal: %r" % (s,))
    if not d.is_finite():
        raise ValueError("non-finite: %r" % (s,))
    if d.copy_abs() > MAX_ABS_USD:  # prior fix: absurd magnitude (e.g. "1e400") is refused, never stored as a huge int
        raise ValueError("ERR_OUT_OF_RANGE: absurd magnitude: %r" % (s,))
    return int((d * 1000000).to_integral_value(ROUND_HALF_EVEN))


# prior fix (2026-12-16): price fields must be finite, > 0 and below MAX_PRICE_USD. A violation raises,
# so write_row records an error row (ok=False, error_class "parse"); a bad price is never written as a healthy row.
MAX_PRICE_USD = Decimal(10_000_000)      # no asset this collector reads (BTC, 0-1 outcome prices) is near $10M
MAX_ABS_USD = Decimal(10) ** 12          # any decimal field (sizes, volumes) above $1e12 is treated as corrupt


def to_price_micro(s):
    v = to_micro(s)
    if v <= 0:
        raise ValueError("ERR_OUT_OF_RANGE: price must be > 0: %r" % (s,))
    if v > int(MAX_PRICE_USD) * 1000000:
        raise ValueError("ERR_OUT_OF_RANGE: absurd price above %s USD: %r" % (MAX_PRICE_USD, s))
    return v


def iso_to_ms(s):
    m = re.match(r"^(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(?:\.(\d+))?(Z|[+-]\d\d(?::?\d\d)?)?$", s)
    if not m:
        raise ValueError("bad iso time: %r" % (s,))
    y, mo, d, h, mi, se = (int(m.group(i)) for i in range(1, 7))
    frac = (m.group(7) or "")[:3].ljust(3, "0")
    tz = m.group(8)
    off = timedelta(0)
    if tz and tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        off = sign * timedelta(hours=int(tz[1:3]), minutes=int(tz[-2:]) if len(tz) > 3 else 0)
    dt = datetime(y, mo, d, h, mi, se, tzinfo=timezone.utc) - off
    return int(dt.timestamp()) * 1000 + int(frac)


def jloads(body):
    """JSON parse with exact Decimal floats (no binary float anywhere)."""
    return json.loads(body, parse_float=Decimal, parse_int=int)

# ---------------------------------------------------------------- sessions / flags
# Shared definitions: sessions.py (SESSIONS, session_of) and calendar_rules.py
# (bank_closed, nyse_closed, event_window), imported read-only by path. Local fallbacks below are
# marked TO BE REPLACED and are only used if the import fails. Each row records which implementation tagged it.
_IMPL = {"session": "local-fallback", "bank_closed": "local-fallback", "nyse_closed": "local-fallback",
         "event_window": "local-fallback"}


def _local_session_of(ts_ms):
    """LOCAL FALLBACK -- TO BE REPLACED by the shared sessions.py.
    America/New_York, DST-aware, start inclusive / end exclusive.
    us_open weekdays 9:30-16:00; us_after weekdays 16:00-20:00;
    overnight weekdays 20:00-9:30; weekend all Sat/Sun."""
    et = datetime.fromtimestamp(ts_ms // 1000, tz=timezone.utc).astimezone(ET)
    if et.weekday() >= 5:
        return "weekend"
    m = et.hour * 60 + et.minute
    if m < 570:
        return "overnight"
    if m < 960:
        return "us_open"
    if m < 1200:
        return "us_after"
    return "overnight"


def _nth_weekday(y, month, weekday, n):
    d = date(y, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last_weekday(y, month, weekday):
    d = date(y + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _fed_holidays(y):
    """LOCAL FALLBACK -- TO BE REPLACED. Federal Reserve holidays by rule (Sunday -> Monday)."""
    raw = [date(y, 1, 1), _nth_weekday(y, 1, 0, 3), _nth_weekday(y, 2, 0, 3),
           _last_weekday(y, 5, 0), date(y, 6, 19), date(y, 7, 4), _nth_weekday(y, 9, 0, 1),
           _nth_weekday(y, 10, 0, 2), date(y, 11, 11), _nth_weekday(y, 11, 3, 4), date(y, 12, 25)]
    return {d + timedelta(days=1) if d.weekday() == 6 else d for d in raw}


def _local_bank_closed(ts_ms):
    """LOCAL FALLBACK -- TO BE REPLACED. Weekend or Fed holiday (ET date). No Fedwire hours logic."""
    et = datetime.fromtimestamp(ts_ms // 1000, tz=timezone.utc).astimezone(ET)
    return et.weekday() >= 5 or et.date() in _fed_holidays(et.year)


def _local_nyse_closed(ts_ms):
    """LOCAL FALLBACK -- TO BE REPLACED. Weekend / outside 9:30-16:00 ET / NO holiday table (approximate)."""
    et = datetime.fromtimestamp(ts_ms // 1000, tz=timezone.utc).astimezone(ET)
    m = et.hour * 60 + et.minute
    return et.weekday() >= 5 or not (570 <= m < 960)


def _local_event_window(ts_ms, events):
    """LOCAL FALLBACK -- TO BE REPLACED. Returns {"kinds": [...]}; mirrors calendar_rules.event_window
    (actual_ms -> +/-30 min; postponed without actual never tagged; inclusive ends)."""
    kinds = []
    for e in (events["events"] if isinstance(events, dict) else events):
        try:
            if e.get("status") == "postponed":
                continue
            a = e.get("actual_ms")
            lo, hi = (a - 1800000, a + 1800000) if a is not None else (int(e["start_ms"]), int(e["end_ms"]))
            if lo <= ts_ms <= hi and e["kind"] not in kinds:
                kinds.append(e["kind"])
        except (KeyError, TypeError, ValueError):
            continue
    return {"status": "OK", "kinds": kinds, "matches": [], "problems": []}


# ---------------------------------------------------------------- canonical JSON / chain
def canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def entry_hash_of(row):
    r = {k: v for k, v in row.items() if k != "entry_hash"}
    return hashlib.sha256(canon(r).encode("ascii")).hexdigest()


class Store:
    def __init__(self, out):
        self.out = out
        self.raw_dir = os.path.join(out, "raw")
        os.makedirs(self.raw_dir, exist_ok=True)
        self.rows_path = os.path.join(out, "rows.jsonl")
        self.seq = 0
        self.prev = GENESIS
        self.count = 0
        self._recover()
        self.fh = open(self.rows_path, "ab")

    def _recover(self):
        if not os.path.exists(self.rows_path):
            return
        with open(self.rows_path, "rb") as f:
            data = f.read()
        if not data:
            return
        good_end = data.rfind(b"\n") + 1
        if good_end != len(data):  # torn trailing line from a crash: quarantine it
            torn = data[good_end:]
            with open(self.rows_path + ".torn", "ab") as t:
                t.write(torn + b"\n"); t.flush(); os.fsync(t.fileno())
            with open(self.rows_path, "r+b") as f:
                f.truncate(good_end); f.flush(); os.fsync(f.fileno())
            log.warning("recovered: moved %d torn bytes to rows.jsonl.torn", len(torn))
            data = data[:good_end]
        if data:
            last = json.loads(data.rstrip(b"\n").rsplit(b"\n", 1)[-1])
            if entry_hash_of(last) != last.get("entry_hash"):
                raise SystemExit("last row fails its own hash; run verify.py before collecting")
            self.seq, self.prev = last["seq"], last["entry_hash"]
            self.count = data.count(b"\n")

    def save_raw(self, body):
        h = hashlib.sha256(body).hexdigest()
        p = os.path.join(self.raw_dir, h + ".gz")
        if not os.path.exists(p):
            tmp = p + ".tmp%d" % os.getpid()
            with open(tmp, "wb") as f:
                f.write(gzip.compress(body, 6, mtime=0)); f.flush(); os.fsync(f.fileno())
            os.replace(tmp, p)
        return h

    def append(self, row):
        row = dict(row)
        row["seq"] = self.seq + 1
        row["prev_hash"] = self.prev
        row["entry_hash"] = entry_hash_of(row)
        self.fh.write((canon(row) + "\n").encode("ascii"))
        self.fh.flush()
        os.fsync(self.fh.fileno())
        self.seq, self.prev = row["seq"], row["entry_hash"]
        self.count += 1
        return row

    def close(self):
        try:
            self.fh.close()
        except Exception:
            pass

# ---------------------------------------------------------------- HTTP
def classify_exc(e):
    if isinstance(e, (socket.timeout, TimeoutError)):
        return "timeout"
    if isinstance(e, urllib.error.URLError):
        r = e.reason
        if isinstance(r, (socket.timeout, TimeoutError)):
            return "timeout"
        if isinstance(r, socket.gaierror):
            return "dns"
        if isinstance(r, ssl.SSLError):
            return "tls"
        if isinstance(r, ConnectionError):
            return "connect"
        return "network"
    if isinstance(e, ssl.SSLError):
        return "tls"
    if isinstance(e, ConnectionError):
        return "connect"
    if isinstance(e, OSError):
        return "network"
    return "other"


class Fetch:
    __slots__ = ("source", "url", "method", "post", "status", "body", "date_hdr", "error", "error_class",
                 "req_ms", "recv_ms", "retry_after", "extra", "mono_sent_ns", "mono_recv_ns")

    def __init__(self, source, url, method="GET", post=None, extra=None):
        self.source, self.url, self.method, self.post = source, url, method, post
        self.status = None; self.body = None; self.date_hdr = None; self.error = None; self.error_class = None
        self.req_ms = self.recv_ms = 0; self.retry_after = None; self.extra = extra or {}
        self.mono_sent_ns = self.mono_recv_ns = None


def synthetic(source, url, body, extra=None):
    """A 'fetch' whose body was derived locally (e.g. a canonical terms blob); still hashed + chained."""
    f = Fetch(source, url, extra=extra)
    f.status = 200; f.body = body; f.req_ms = f.recv_ms = int(time.time() * 1000)
    f.mono_sent_ns = f.mono_recv_ns = time.monotonic_ns()
    return f


def do_fetch(f):
    if "data-api.polymarket.com" in f.url:   # returns 410; the collector must never call it
        raise RuntimeError("data-api.polymarket.com is forbidden")
    f.req_ms = int(time.time() * 1000)
    f.mono_sent_ns = time.monotonic_ns()
    hdrs = {"User-Agent": UA, "Accept": "application/json", "Accept-Encoding": "identity"}
    data = None
    if f.post is not None:
        data = f.post.encode("utf-8"); hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(f.url, data=data, headers=hdrs, method=f.method)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
            f.status = r.status; f.body = r.read(4 << 20)
            f.date_hdr = r.headers.get("Date")
    except urllib.error.HTTPError as e:
        f.status = e.code
        try:
            f.body = e.read(1 << 20)
        except Exception:
            f.body = b""
        f.date_hdr = e.headers.get("Date") if e.headers else None
        f.retry_after = e.headers.get("Retry-After") if e.headers else None
        f.error = "http %d" % e.code
        f.error_class = "http_429" if e.code == 429 else ("http_5xx" if e.code >= 500 else "http_4xx")
    except Exception as e:  # timeout, DNS, reset ...
        f.error = "%s: %s" % (type(e).__name__, e)
        f.error_class = classify_exc(e)
    f.mono_recv_ns = time.monotonic_ns()
    f.recv_ms = int(time.time() * 1000)
    return f


class PingPool:
    """One persistent keep-alive connection per venue, so a ping measures request/response time on a warm
    connection (no DNS/TCP/TLS setup in the number). The first request on a (re)connected socket is marked
    new_connection=true and is a warm-up; a second, warm sample is taken right after it."""
    def __init__(self):
        self.conns, self.lock = {}, threading.Lock()

    def _conn(self, u):
        key = (u.scheme, u.netloc)
        c = self.conns.get(key)
        if c is None:
            cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
            c = self.conns[key] = {"c": cls(u.netloc, timeout=5), "used": False}
        return c

    def drop(self, u):
        c = self.conns.pop((u.scheme, u.netloc), None)
        if c:
            try:
                c["c"].close()
            except Exception:
                pass

    def one(self, f):
        """Fill f in place (status/body/error/mono/wall times). Returns True if the connection was already warm."""
        u = urllib.parse.urlsplit(f.url)
        path = u.path + ("?" + u.query if u.query else "")
        with self.lock:
            c = self._conn(u)
        warm = c["used"]
        hdrs = {"User-Agent": UA, "Accept": "application/json", "Accept-Encoding": "identity", "Connection": "keep-alive"}
        f.status = f.body = f.error = f.error_class = None
        f.req_ms = int(time.time() * 1000)
        f.mono_sent_ns = time.monotonic_ns()
        try:
            if f.post is not None:
                hdrs["Content-Type"] = "application/json"
                c["c"].request("POST", path, body=f.post.encode("utf-8"), headers=hdrs)
            else:
                c["c"].request("GET", path, headers=hdrs)
            r = c["c"].getresponse()
            f.body = r.read(1 << 20); f.status = r.status; f.date_hdr = r.getheader("Date")
            c["used"] = True
            if not 200 <= r.status < 300:
                f.error = "http %d" % r.status
                f.error_class = "http_429" if r.status == 429 else ("http_5xx" if r.status >= 500 else "http_4xx")
        except Exception as e:
            f.error = "%s: %s" % (type(e).__name__, e)
            f.error_class = classify_exc(e)
            self.drop(u)
        f.mono_recv_ns = time.monotonic_ns()
        f.recv_ms = int(time.time() * 1000)
        return warm


PING_POOL = PingPool()

# ---------------------------------------------------------------- parsers (bytes -> ints)
# hardening (2026-12-16): COL-P15 / COL-P19. A violation raises, so write_row records an error row.
PROB_SOURCES = ("polymarket_gamma", "polymarket_gamma_refetch", "polymarket_clob_book")  # 0-1 outcome prices
# probability-valued fields only; gamma final_price_micro / price_to_beat_micro are BTC prices, not probabilities
PROB_KEYS = ("bestBid_micro", "bestAsk_micro", "lastTradePrice_micro", "best_bid_micro", "best_ask_micro", "mid_micro")
PROB_MAX_MICRO = 1_000_000          # outcome / CLOB prices are probabilities: valid range [0, 1]
FUTURE_SKEW_MS = 5 * 60 * 1000      # venue event time may lead the local clock by at most 5 minutes


def check_prob_micro(v, name):
    if v is None:
        return v
    if type(v) is not int or v < 0 or v > PROB_MAX_MICRO:
        raise ValueError("ERR_OUT_OF_RANGE: %s=%r outside [0, 1]" % (name, v))
    return v


def check_not_future(ts_ms, ref_ms, name):
    if type(ts_ms) is int and type(ref_ms) is int and ts_ms > ref_ms + FUTURE_SKEW_MS:
        raise ValueError("ERR_OUT_OF_RANGE: %s=%d is %d ms in the future (max lead %d ms)"
                         % (name, ts_ms, ts_ms - ref_ms, FUTURE_SKEW_MS))
    return ts_ms


def check_book(bid, ask):
    if type(bid) is int and type(ask) is int and bid > ask:
        raise ValueError("ERR_CROSSED_BOOK: bid %d > ask %d" % (bid, ask))


def sanity_check(src, f, parsed):
    """Post-parse fail-closed checks (COL-P15 future venue time, COL-P19 crossed book, [0,1] outcome prices)."""
    if not isinstance(parsed, dict):
        return
    ref = f.recv_ms if type(f.recv_ms) is int and f.recv_ms > 10 ** 12 else int(time.time() * 1000)
    for k in ("exch_time_ms", "exch_ts_ms", "book_ts_ms"):
        if k in parsed:
            check_not_future(parsed[k], ref, k)
    for b, a in (("bid_micro", "ask_micro"), ("best_bid_micro", "best_ask_micro"), ("bestBid_micro", "bestAsk_micro")):
        if b in parsed and a in parsed:
            check_book(parsed[b], parsed[a])
    if src in PROB_SOURCES:
        for k, v in parsed.items():
            if k == "outcome_prices_micro" and isinstance(v, list):
                for i, x in enumerate(v):
                    check_prob_micro(x, "%s[%d]" % (k, i))
            elif k in PROB_KEYS:
                check_prob_micro(v, k)


def _flag(out, name):
    out.setdefault("_flags", []).append(name)


def p_coinbase_ticker(f, j):
    out = {"price_micro": to_price_micro(j["price"]), "trade_id": int(j["trade_id"]),
           "exch_time_ms": iso_to_ms(j["time"])}
    raw = {"price": str(j["price"]), "size": str(j.get("size"))}
    for k in ("bid", "ask"):
        if j.get(k) not in (None, ""):
            out[k + "_micro"] = to_price_micro(j[k]); raw[k] = str(j[k])
    check_book(out.get("bid_micro"), out.get("ask_micro"))  # COL-P19
    return out, raw


def p_coinbase_candles(f, j):
    # [time_s, low, high, open, close, volume]
    cs, raw = [], []
    for c in j:
        cs.append([int(c[0]), to_price_micro(c[1]), to_price_micro(c[2]), to_price_micro(c[3]), to_price_micro(c[4])])
        raw.append(str(c[5]))
    out = {"candles_t_low_high_open_close_micro": cs, "n": len(cs)}
    win = f.extra.get("win")
    if win:  # re-fetch rows: keep the settlement-window candles in a comparable form
        out["window_candles"] = {str(c[0]): c[1:] + [v] for c, v in zip(cs, raw) if win[0] <= c[0] <= win[1]}
    return out, {"volumes_btc": raw}


def p_coinbase_candle60(f, j):
    """Candle for the minute ending at boundary B (approximation of a 60s average; NOT the Chainlink TWAP)."""
    B = f.extra["boundary"]
    for c in j:
        if int(c[0]) == B - 60:
            lo, hi, op, cl = (to_price_micro(c[i]) for i in (1, 2, 3, 4))
            return ({"boundary_ms": B * 1000, "candle_t": B - 60, "open_micro": op, "high_micro": hi,
                     "low_micro": lo, "close_micro": cl, "ohlc4_micro": (op + hi + lo + cl) // 4,
                     "approx": "ohlc4 of the 1m candle [B-60,B); not a TWAP"}, {"volume_btc": str(c[5])})
    return {"boundary_ms": B * 1000, "found": False}, {}


def p_kraken_ticker(f, j):
    if j.get("error"):
        raise ValueError("kraken error %s" % j["error"])
    k, v = next(iter(j["result"].items()))
    return ({"pair_key": k, "ask_micro": to_price_micro(v["a"][0]), "bid_micro": to_price_micro(v["b"][0]),
             "last_micro": to_price_micro(v["c"][0]), "open_today_micro": to_price_micro(v["o"])},
            {"a": v["a"], "b": v["b"], "c": v["c"], "o": v["o"]})


def p_kraken_ohlc(f, j):
    if j.get("error"):
        raise ValueError("kraken error %s" % j["error"])
    res = j["result"]
    k = [x for x in res if x != "last"][0]
    cs, vols = [], []
    for c in res[k]:  # [time, o, h, l, c, vwap, volume, count]
        cs.append([int(c[0])] + [to_price_micro(c[i]) for i in (1, 2, 3, 4, 5)] + [int(c[7])])
        vols.append(c[6])
    out = {"pair_key": k, "candles_t_open_high_low_close_vwap_micro_count": cs, "n": len(cs),
           "last": int(res["last"])}
    win = f.extra.get("win")
    if win:
        out["window_candles"] = {str(c[0]): c[1:] + [v] for c, v in zip(cs, vols) if win[0] <= c[0] <= win[1]}
    return out, {"volumes_btc": vols}


def p_kraken_trades_twap60(f, j):
    """Step-weighted (carry-forward) average of Kraken XBT/USD trade prices over [B-60s, B].
    Integer math only. An approximation of a 60s TWAP, not the Chainlink figure."""
    if j.get("error"):
        raise ValueError("kraken error %s" % j["error"])
    B = f.extra["boundary"] * 1000
    res = j["result"]
    k = [x for x in res if x != "last"][0]
    tr = [(int((Decimal(str(t[2])) * 1000).to_integral_value(ROUND_HALF_EVEN)), to_price_micro(t[0])) for t in res[k]]
    tr.sort()
    ws = B - 60000
    prior = [p for t, p in tr if t <= ws]
    inwin = [(t, p) for t, p in tr if ws < t <= B]
    out = {"boundary_ms": B, "window_start_ms": ws, "n_trades_fetched": len(tr), "n_trades_in_window": len(inwin),
           "last_trade_ms": tr[-1][0] if tr else None}
    truncated = len(tr) >= 1000 and tr[-1][0] < B
    out["truncated"] = truncated
    cur = prior[-1] if prior else (inwin[0][1] if inwin else None)
    if cur is None or truncated:
        out["twap_micro"] = None
        _flag(out, "TWAP_INCOMPLETE")
        return out, {}
    if not prior:
        _flag(out, "NO_TRADE_BEFORE_WINDOW_START")
    acc, t0 = 0, ws
    for t, p in inwin:
        acc += cur * (t - t0); t0, cur = t, p
    acc += cur * (B - t0)
    out["twap_micro"] = acc // 60000
    out["open_ref_micro"] = prior[-1] if prior else inwin[0][1]
    out["method"] = "step-weighted trailing 60s over Kraken trades, carry-forward, ms-weighted"
    return out, {}


def p_clock(f, j):
    """Server-time endpoints. Skew = local clock - server clock, with endpoint resolution + RTT folded in."""
    name = f.source
    if name == "coinbase_time":
        srv = int((Decimal(str(j["epoch"])) * 1000).to_integral_value(ROUND_HALF_EVEN)); res = 1
    elif name == "kraken_time":
        if j.get("error"):
            raise ValueError("kraken error")
        srv = int(j["result"]["unixtime"]) * 1000; res = 1000
    elif name == "polymarket_clob_time":
        srv = int(j) * 1000; res = 1000
    elif name == "okx_time":
        srv = int(j["data"][0]["ts"]); res = 1
    else:
        raise ValueError(name)
    rtt = f.recv_ms - f.req_ms
    mid = (f.req_ms + f.recv_ms) // 2
    lo = mid - (srv + res - 1) - rtt // 2   # smallest plausible skew
    hi = mid - srv + rtt // 2               # largest plausible skew
    dist = 0 if lo <= 0 <= hi else min(abs(lo), abs(hi))
    out = {"server_ms": srv, "server_resolution_ms": res, "rtt_ms": rtt, "skew_ms": (lo + hi) // 2,
           "skew_min_ms": lo, "skew_max_ms": hi, "skew_abs_min_ms": dist,
           "skew_flag": dist > SKEW_FLAG_MS}
    return out, {}


def _okx(j):
    if j.get("code") != "0":
        raise ValueError("okx code %s %s" % (j.get("code"), j.get("msg")))
    return j["data"][0]


def p_okx_ticker(f, j):
    d = _okx(j)
    out = {"inst_id": d["instId"], "last_micro": to_price_micro(d["last"]), "bid_micro": to_price_micro(d["bidPx"]),
           "ask_micro": to_price_micro(d["askPx"]), "bid_size_micro": to_micro(d["bidSz"]),
           "ask_size_micro": to_micro(d["askSz"]), "exch_ts_ms": int(d["ts"])}
    return out, {"last": d["last"], "bidPx": d["bidPx"], "askPx": d["askPx"]}


def p_okx_mark(f, j):
    d = _okx(j)
    return {"inst_id": d["instId"], "mark_micro": to_price_micro(d["markPx"]), "exch_ts_ms": int(d["ts"])}, {"markPx": d["markPx"]}


def p_okx_index(f, j):
    d = _okx(j)
    return {"inst_id": d["instId"], "index_micro": to_price_micro(d["idxPx"]), "exch_ts_ms": int(d["ts"])}, {"idxPx": d["idxPx"]}


def terms_of(e, m):
    """Terms/rules/fee fields Gamma exposes for a market (identical across rounds unless Polymarket changes them)."""
    desc = m.get("description") or e.get("description") or ""
    t = {"rules_text": desc, "resolution_source": m.get("resolutionSource") or e.get("resolutionSource"),
         "crypto_market_config": m.get("cryptoMarketConfig"), "fee_type": m.get("feeType"),
         "fee_schedule": m.get("feeSchedule"), "maker_base_fee": m.get("makerBaseFee"),
         "taker_base_fee": m.get("takerBaseFee"), "fees_enabled": m.get("feesEnabled"),
         "maker_rebates_fee_share_bps": m.get("makerRebatesFeeShareBps"),
         "order_price_min_tick_size": m.get("orderPriceMinTickSize"), "order_min_size": m.get("orderMinSize"),
         "resolution_mechanism": m.get("resolutionMechanism"),
         "fallback_resolution_type": m.get("fallbackResolutionType"),
         "rewards_min_size": m.get("rewardsMinSize"), "rewards_max_spread": m.get("rewardsMaxSpread"),
         "series_slug": e.get("seriesSlug"), "version": m.get("version") or e.get("version"),
         "outcomes": m.get("outcomes")}
    t = jsonable(t)
    blob = canon(t).encode("ascii")
    return t, blob, hashlib.sha256(blob).hexdigest()


def p_gamma(f, j):
    if not j:
        return {"found": False}, {}
    e = j[0]
    m = e["markets"][0]
    md = e.get("eventMetadata") or {}
    desc = m.get("description") or e.get("description") or ""
    outcomes = json.loads(m.get("outcomes") or "[]")
    prices_raw = json.loads(m.get("outcomePrices") or "[]")
    prices = [to_micro(x) for x in prices_raw]
    _t, _blob, tsha = terms_of(e, m)
    out = {"found": True, "event_id": int(e["id"]), "market_id": int(m["id"]), "slug": m["slug"],
           "condition_id": m.get("conditionId"), "version": m.get("version") or e.get("version"),
           "start_ms": iso_to_ms(e["startTime"]) if e.get("startTime") else None,
           "end_ms": iso_to_ms(m["endDate"]) if m.get("endDate") else None,
           "closed_time_ms": iso_to_ms(m["closedTime"]) if m.get("closedTime") else None,
           "updated_at_ms": iso_to_ms(m["updatedAt"]) if m.get("updatedAt") else None,
           "outcomes": outcomes, "outcome_prices_micro": prices,
           "active": bool(m.get("active")), "closed": bool(m.get("closed")),
           "accepting_orders": m.get("acceptingOrders"),
           "resolution_source": m.get("resolutionSource") or e.get("resolutionSource"),
           "resolution_mechanism": m.get("resolutionMechanism"),
           "resolution_status": m.get("resolutionStatus"),
           "uma_resolution_statuses": m.get("umaResolutionStatuses"),
           "crypto_market_config": m.get("cryptoMarketConfig"),
           "series_slug": e.get("seriesSlug"),
           "rules_sha256": hashlib.sha256(desc.encode("utf-8")).hexdigest(), "terms_sha256": tsha,
           "clob_token_ids": json.loads(m.get("clobTokenIds") or "[]")}
    raw = {"outcome_prices": prices_raw, "rules_text": desc}
    for k in ("bestBid", "bestAsk", "lastTradePrice"):
        if m.get(k) is not None:
            out[k + "_micro"] = to_micro(m[k]); raw[k] = str(m[k])
    for k in ("priceToBeat", "finalPrice"):  # exposed under eventMetadata
        if md.get(k) is not None:
            out[{"priceToBeat": "price_to_beat_micro", "finalPrice": "final_price_micro"}[k]] = to_price_micro(md[k])
            raw[k] = str(md[k])
    # derived resolution: ONLY when the market is closed AND prices are exactly 1/0.
    res = None
    if out["closed"] and len(prices) == 2 and sorted(prices) == [0, 1000000] and len(outcomes) == 2:
        res = outcomes[prices.index(1000000)]
    out["resolved_outcome"] = res
    return out, raw


def p_terms(f, j):
    out = {"terms_sha256": f.extra["terms_sha"], "series_key": f.extra["series_key"],
           "first_seen_slug": f.extra["slug"], "terms": j}
    if f.extra.get("prev_terms_sha"):
        out["prev_terms_sha256"] = f.extra["prev_terms_sha"]
        _flag(out, "TERMS_CHANGED_FROM_PREVIOUS")
    return out, {"rules_text": j.get("rules_text", "")}


def p_fee_rate(f, j):
    return {"token_id": f.extra.get("token_id"), "base_fee_bps": int(j["base_fee"])}, {}


def p_tick_size(f, j):
    return {"token_id": f.extra.get("token_id"), "min_tick_micro": to_micro(j["minimum_tick_size"])}, {"minimum_tick_size": str(j["minimum_tick_size"])}


def p_crypto_price(f, j):
    """polymarket.com/api/crypto/crypto-price (undocumented by Polymarket; observed live). Instantaneous-style
    open/close. Flags rows whose implied Up/Down disagrees with the Gamma-resolved outcome."""
    op = to_price_micro(j["openPrice"]) if j.get("openPrice") is not None else None
    cl = to_price_micro(j["closePrice"]) if j.get("closePrice") is not None else None
    out = {"slug": f.extra["slug"], "open_micro": op, "close_micro": cl, "completed": bool(j.get("completed")),
           "cached": j.get("cached"), "api_timestamp_ms": j.get("timestamp")}
    raw = {k: str(j[k]) for k in ("openPrice", "closePrice") if j.get(k) is not None}
    implied = None
    if op is not None and cl is not None and out["completed"]:
        implied = "Up" if cl >= op else "Down"
    out["implied_outcome"] = implied
    res = f.extra.get("resolved_outcome")
    out["gamma_resolved_outcome"] = res
    if implied and res and implied != res:
        _flag(out, "INSTANT_PRICE_OUTCOME_MISMATCH")
    return out, raw


def p_clob_book(f, j):
    bids = [(to_price_micro(x["price"]), x["size"]) for x in j.get("bids", [])]
    asks = [(to_price_micro(x["price"]), x["size"]) for x in j.get("asks", [])]
    out = {"token_id": j.get("asset_id"), "outcome": f.extra.get("outcome"), "slug": f.extra.get("slug"),
           "book_ts_ms": int(j["timestamp"]) if j.get("timestamp") else None,
           "n_bids": len(bids), "n_asks": len(asks)}
    raw = {}
    if bids:
        b = max(bids); out["best_bid_micro"] = b[0]; out["best_bid_size_micro"] = to_micro(b[1]); raw["best_bid_size"] = b[1]
    if asks:
        a = min(asks); out["best_ask_micro"] = a[0]; out["best_ask_size_micro"] = to_micro(a[1]); raw["best_ask_size"] = a[1]
    if bids and asks:
        out["mid_micro"] = (out["best_bid_micro"] + out["best_ask_micro"]) // 2
    return out, raw


def _words(hexs):
    h = hexs[2:] if hexs.startswith("0x") else hexs
    return [int(h[i:i + 64], 16) for i in range(0, len(h), 64)]


def p_chainlink(f, j):
    if "error" in j:
        raise ValueError("rpc error %s" % j["error"])
    w = _words(j["result"])
    if f.source == "chainlink_polygon_decimals":
        return {"decimals": w[0]}, {}
    rid, ans, started, updated, air = w[:5]
    if ans >= 1 << 255:
        ans -= 1 << 256
    dec = f.extra.get("decimals", 8)
    out = {"round_id": rid, "answer_raw": ans, "decimals_assumed": dec, "started_at_ms": started * 1000,
           "updated_at_ms": updated * 1000, "answered_in_round": air,
           "feed_address": CL_BTCUSD_POLYGON, "rpc": f.extra.get("rpc"),
           "note": "Chainlink Polygon BTC/USD price-feed aggregator: independent reference, NOT the Data Streams 60s TWAP Polymarket settles on"}
    scaled = Decimal(ans) * Decimal(10) ** (6 - dec)
    out["price_micro"] = int(scaled.to_integral_value(ROUND_HALF_EVEN))
    return out, {"answer_raw": str(ans)}


def p_payout(f, j):
    if "error" in j:
        raise ValueError("rpc error %s" % j["error"])
    v = _words(j["result"])[0]
    return ({"slug": f.extra["slug"], "outcome": f.extra["outcome"], "token_id": f.extra["token_id"],
             "payout_units_per_1e6": v, "position_manager": POSITION_MANAGER_V2, "rpc": f.extra.get("rpc"),
             "refetch_label": f.extra.get("label")}, {"payout_hex": j["result"]})


def p_status(f, j):
    page = j.get("page") or {}
    st = j.get("status") or {}
    comps = [c.get("name") for c in (j.get("components") or []) if c.get("status") not in (None, "operational")]
    out = {"page_name": page.get("name"), "page_status": page.get("status"),
           "indicator": st.get("indicator"), "description": st.get("description"),
           "non_operational_components": comps[:25], "n_components": len(j.get("components") or []),
           "open_incidents": len(j.get("incidents") or []) if "incidents" in j else None,
           "page_updated_at": page.get("updated_at"),
           "page_updated_at_ms": iso_to_ms(page["updated_at"]) if page.get("updated_at") else None, "claim": "venue self-reported status; not independent evidence"}
    return out, {}


def p_ping(f, j):
    """Round trip on a warm keep-alive connection. rtt_ns is monotonic (never compare across boot_id)."""
    name = f.source
    if name == "ping_coinbase":
        srv, res = int((Decimal(str(j["epoch"])) * 1000).to_integral_value(ROUND_HALF_EVEN)), 1
    elif name == "ping_kraken":
        if j.get("error"):
            raise ValueError("kraken error")
        srv, res = int(j["result"]["unixtime"]) * 1000, 1000
    elif name == "ping_okx":
        srv, res = int(j["data"][0]["ts"]), 1
    elif name == "ping_polymarket_clob":
        srv, res = int(j) * 1000, 1000
    elif name == "ping_polygon_rpc":
        srv, res = None, None
        if "result" not in j:
            raise ValueError("rpc error %s" % j.get("error"))
    else:
        raise ValueError(name)
    rtt = f.mono_recv_ns - f.mono_sent_ns
    out = {"rtt_ns": rtt, "rtt_us": rtt // 1000, "rtt_ms": rtt // 1000000, "new_connection": not f.extra.get("warm", False)}
    if srv is not None:
        out["server_ms"] = srv; out["server_resolution_ms"] = res
    else:
        out["block_number"] = int(j["result"], 16)
    return out, {}


# (parsed key, kind, resolution ms) of the venue's own timestamp inside the response. A source/field not listed, or a
# value that is absent, yields venue_ts_ms = null + a reason. Nothing is ever defaulted or inferred.
VENUE_TS = {"coinbase_ticker": ("exch_time_ms", "event", 1), "coinbase_time": ("server_ms", "server", 1),
            "kraken_time": ("server_ms", "server", 1000), "kraken_trades_twap60": ("last_trade_ms", "event", 1),
            "okx_ticker": ("exch_ts_ms", "event", 1), "okx_mark": ("exch_ts_ms", "event", 1),
            "okx_index": ("exch_ts_ms", "event", 1), "okx_time": ("server_ms", "server", 1),
            "polymarket_clob_book": ("book_ts_ms", "event", 1), "polymarket_clob_time": ("server_ms", "server", 1000),
            "polymarket_crypto_price": ("api_timestamp_ms", "api_timestamp", 1), "chainlink_polygon": ("updated_at_ms", "oracle_update", 1000),
            "polymarket_gamma": ("updated_at_ms", "last_update", 1), "polymarket_gamma_refetch": ("updated_at_ms", "last_update", 1),
            "ping_coinbase": ("server_ms", "server", 1), "ping_kraken": ("server_ms", "server", 1000),
            "ping_okx": ("server_ms", "server", 1), "ping_polymarket_clob": ("server_ms", "server", 1000)}
for _n in STATUS_PAGES:
    VENUE_TS[_n] = ("page_updated_at_ms", "last_update", 1)
NO_TS_REASON = {"coinbase_candles": "response has candle open times only, no server/event timestamp",
                "kraken_ticker": "Ticker response has no timestamp", "kraken_ohlc": "OHLC response has candle times only, no server timestamp",
                "polymarket_fee_rate": "response has no timestamp", "polymarket_tick_size": "response has no timestamp",
                "polygon_payout": "eth_call at 'latest' returns no block timestamp",
                "chainlink_polygon_decimals": "response has no timestamp", "coinbase_candle60": "candle open times only",
                "ping_polygon_rpc": "eth_blockNumber returns a block number, not a timestamp",
                "polymarket_terms": "locally derived blob, not a venue response"}


def venue_ts(source, parsed, ok):
    """-> (venue_ts_ms, kind, resolution_ms, reason). Never defaults a missing timestamp."""
    if not ok:
        return None, None, None, "no usable response (fetch or parse failed)"
    spec = VENUE_TS.get(source)
    if spec is None:
        return None, None, None, NO_TS_REASON.get(source, "response carries no timestamp")
    v = parsed.get(spec[0])
    if v is None or isinstance(v, bool) or not isinstance(v, int):
        return None, None, None, "timestamp field %s absent in this response" % spec[0]
    return v, spec[1], spec[2], None


PARSERS = {"coinbase_ticker": p_coinbase_ticker, "coinbase_candles": p_coinbase_candles,
           "coinbase_candles_refetch": p_coinbase_candles, "coinbase_candle60": p_coinbase_candle60,
           "coinbase_time": p_clock, "kraken_ticker": p_kraken_ticker, "kraken_ohlc": p_kraken_ohlc,
           "kraken_ohlc_refetch": p_kraken_ohlc, "kraken_trades_twap60": p_kraken_trades_twap60,
           "kraken_time": p_clock, "okx_ticker": p_okx_ticker, "okx_mark": p_okx_mark,
           "okx_index": p_okx_index, "okx_time": p_clock, "polymarket_clob_time": p_clock,
           "polymarket_gamma": p_gamma, "polymarket_gamma_refetch": p_gamma, "polymarket_terms": p_terms,
           "polymarket_fee_rate": p_fee_rate, "polymarket_tick_size": p_tick_size,
           "polymarket_crypto_price": p_crypto_price, "polymarket_clob_book": p_clob_book,
           "chainlink_polygon": p_chainlink, "chainlink_polygon_decimals": p_chainlink,
           "polygon_payout": p_payout}
for _n in STATUS_PAGES:
    PARSERS[_n] = p_status
PARSERS["collector_failure_probe"] = lambda f, j: ({}, {})
for _n in ("ping_coinbase", "ping_kraken", "ping_okx", "ping_polymarket_clob", "ping_polygon_rpc"):
    PARSERS[_n] = p_ping

# ---------------------------------------------------------------- startup integrity: pins, brief, verify
PIN_FILES = ("sessions.py", "calendar_rules.py", "brief.py", "verify_briefs.py")
# Frozen internal pins (Dec 9 2026). Must match these AND SHA256SUMS.
# verify_briefs.py is checked against SHA256SUMS only; gate.py is deliberately not pinned.
FROZEN_PINS = {"brief.py": "0000000000000000000000000000000000000000000000000000000000000000",
               "sessions.py": "0000000000000000000000000000000000000000000000000000000000000000",
               "calendar_rules.py": "0000000000000000000000000000000000000000000000000000000000000000"}  # internal pins redacted for publication
FROZEN_LEDGER_HEAD = "0000000000000000000000000000000000000000000000000000000000000000"  # internal ledger head redacted for publication
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def parse_sums(text):
    out = {}
    for line in text.splitlines():
        m = re.match(r"^([0-9a-f]{64})\s+\*?(.+?)\s*$", line)
        if m:
            out[m.group(2)] = m.group(1)
    return out


def pin_check(exec_dir, pin_file=None, frozen=None):
    """Hash the shared files BEFORE importing/running anything from there.
    Returns (ok, details, data) where data maps name -> the exact bytes that were hashed."""
    frozen = FROZEN_PINS if frozen is None else frozen
    det, data, ok = {}, {}, True
    sums, pins, sums_err = {}, None, None
    try:
        sums = parse_sums(open(os.path.join(exec_dir, "SHA256SUMS"), encoding="utf-8").read())
    except OSError as e:
        sums_err = str(e)
    if pin_file:
        try:
            pins = parse_sums(open(pin_file, encoding="utf-8").read())
        except OSError as e:
            sums_err = "pin file: %s" % e
            pins = {}
    for n in PIN_FILES:
        d = {"sha256": None, "sha256sums": sums.get(n), "frozen": frozen.get(n),
             "pin_file": None if pins is None else pins.get(n), "ok": False}
        try:
            b = open(os.path.join(exec_dir, n), "rb").read()
            data[n] = b
            d["sha256"] = hashlib.sha256(b).hexdigest()
        except OSError:
            d["problem"] = "missing file"
        if d["sha256"]:
            d["ok"] = (d["sha256"] == d["sha256sums"]) and (pins is None or d["sha256"] == d["pin_file"]) \
                and (n not in frozen or d["sha256"] == frozen[n])
            if not d["ok"]:
                d["problem"] = "hash mismatch or no expected hash"
        ok = ok and d["ok"]
        det[n] = d
    if sums_err:
        ok = False
        det["_error"] = sums_err
    return ok, det, data


def load_verified_modules(data):
    """Build modules from the exact bytes that were hashed (no re-read, no .pyc), in dependency order."""
    import types
    mods = {}
    for name in ("sessions", "calendar_rules", "brief"):
        src = data[name + ".py"]
        m = types.ModuleType(name)
        m.__file__ = "<pinned:%s.py>" % name
        sys.modules[name] = m
        try:
            exec(compile(src, m.__file__, "exec"), m.__dict__)
            mods[name] = m
        except Exception as e:
            sys.modules.pop(name, None)
            log.warning("pinned module %s failed to load: %s: %s", name, type(e).__name__, e)
            if name != "brief":
                return mods, "%s: %s" % (name, e)
    return mods, None


def ledger_head(exec_dir):
    """Newest briefs/LEDGER.jsonl entry's own entry_hash (seal line), else sha256 of its line. Read-only."""
    try:
        with open(os.path.join(exec_dir, "briefs", "LEDGER.jsonl"), "rb") as fh:
            lines = [ln for ln in fh.read().split(b"\n") if ln.strip()]
        e = json.loads(lines[-1].decode("utf-8"))
        return e.get("entry_hash") or hashlib.sha256(lines[-1]).hexdigest()
    except (OSError, ValueError, IndexError):
        return None


def load_brief(exec_dir, brief_id, brief_mod, events_sha):
    r = {"brief_id": brief_id, "valid": False, "problems": [], "sha256": None, "ledger_line_sha256": None,
         "ledger_line": None, "raw": None}
    if not brief_id:
        r["problems"].append("no --brief-id"); return r
    if not _ID_RE.match(brief_id):
        r["problems"].append("bad brief id"); return r
    try:
        raw = open(os.path.join(exec_dir, "briefs", brief_id + ".json"), "rb").read()
    except OSError as e:
        r["problems"].append("brief file unreadable: %s" % e.strerror); return r
    r["raw"] = raw; r["sha256"] = hashlib.sha256(raw).hexdigest()
    try:
        obj = json.loads(raw.decode("utf-8"))
    except ValueError:
        r["problems"].append("brief not JSON"); return r
    if not isinstance(obj, dict) or obj.get("test_id") != brief_id:
        r["problems"].append("brief test_id mismatch")
    if not str((obj or {}).get("schema", "")).startswith("session-brief/"):
        r["problems"].append("unknown brief schema")
    try:
        lines = open(os.path.join(exec_dir, "briefs", "LEDGER.jsonl"), "rb").read().split(b"\n")
    except OSError as e:
        r["problems"].append("ledger unreadable: %s" % e.strerror); return r
    hits, last = [], None
    for ln in lines:
        if not ln.strip():
            continue
        try:
            e = json.loads(ln.decode("utf-8"))
        except ValueError:
            continue
        last = (ln, e)
        if e.get("test_id") == brief_id:
            hits.append((ln, e))
    if last:   # head = the newest entry's own entry_hash (seal line) else sha256 of its line
        r["ledger_head"] = last[1].get("entry_hash") or hashlib.sha256(last[0]).hexdigest()
        r["ledger_head_matches_frozen"] = r["ledger_head"] == FROZEN_LEDGER_HEAD
    if len(hits) != 1:
        r["problems"].append("ledger entries for id: %d (want 1)" % len(hits))
    else:
        ln, e = hits[0]
        r["ledger_line_sha256"] = hashlib.sha256(ln).hexdigest()   # whole line bytes, without the newline
        r["ledger_line"] = ln.decode("utf-8")
        if e.get("sha256_of_json") != r["sha256"]:
            r["problems"].append("brief sha256 != ledger sha256_of_json")
    if brief_mod is not None:
        try:
            if brief_mod.canonical_json(obj).encode("utf-8") != raw:
                r["problems"].append("brief not canonical JSON")
        except Exception as e:
            r["problems"].append("canonical check failed: %s" % e)
    r["events_file_sha256_in_brief"] = (obj or {}).get("events_file_sha256")
    r["events_sha_matches_collector"] = (obj or {}).get("events_file_sha256") == events_sha
    r["valid"] = not r["problems"]
    return r

# ---------------------------------------------------------------- jobs
def iso_z(sec):
    return datetime.fromtimestamp(sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slug_start(slug):
    return int(slug.rsplit("-", 1)[1])


class Ctx:
    """State shared with worker threads."""
    def __init__(self):
        self.decimals = 8
        self.terms_seen = {}
        self.payout_done = set()
        self.dead_status = set()
        self.refetch_snapshot = lambda now_ms: []
        self.failure_probe = False
        self.cp_done = set()      # rounds whose completed crypto-price record is already captured
        self.cp_last = 0.0


def gamma_fetch(slug, source="polymarket_gamma", extra=None):
    x = {"slug": slug}; x.update(extra or {})
    return Fetch(source, GAMMA + "/events?slug=" + slug, extra=x)


def crypto_price_fetch(slug, resolved=None):
    s = slug_start(slug)
    u = "%s/api/crypto/crypto-price?symbol=BTC&eventStartTime=%s&variant=fifteen&endDate=%s" % (
        PM_WEB, iso_z(s), iso_z(s + ROUND_S))
    return Fetch("polymarket_crypto_price", u, extra={"slug": slug, "resolved_outcome": resolved})


def _resolved_of(body):
    try:
        j = jloads(body)
        return p_gamma(None, j)[0].get("resolved_outcome") if j else None
    except Exception:
        return None


def payout_fetches(gamma_body, extra):
    """On-chain payout read (Polygon PositionManager v2) for a resolved round. v1 markets are not covered."""
    out = []
    try:
        j = jloads(gamma_body)
        m = j[0]["markets"][0]
        if (m.get("version") or j[0].get("version")) != "v2":
            return out
        toks = json.loads(m["clobTokenIds"]); outs = json.loads(m["outcomes"])
        for t, o in zip(toks, outs):
            data = SEL_GET_PAYOUT + format(int(t), "064x") + format(1000000, "064x")
            body = json.dumps({"jsonrpc": "2.0", "id": 3, "method": "eth_call",
                               "params": [{"to": POSITION_MANAGER_V2, "data": data}, "latest"]})
            for rpc in POLYGON_RPCS:
                x = {"slug": m["slug"], "outcome": o, "token_id": t, "rpc": rpc}; x.update(extra)
                f = do_fetch(Fetch("polygon_payout", rpc, "POST", body, x))
                out.append(f)
                if f.status == 200 and not f.error and b'"result"' in (f.body or b""):
                    break
    except Exception as e:
        log.debug("payout_fetches: %s", e)
    return out


def job_coinbase(ctx):
    now = int(time.time())
    q = "?granularity=60&start=%s&end=%s" % (iso_z(now - 420), iso_z(now + 60))
    return [Fetch("coinbase_ticker", COINBASE + "/products/BTC-USD/ticker"),
            Fetch("coinbase_candles", COINBASE + "/products/BTC-USD/candles" + q)]


def job_kraken(ctx):
    since = int(time.time()) - 420
    return [Fetch("kraken_ticker", KRAKEN + "/0/public/Ticker?pair=XBTUSD"),
            Fetch("kraken_ohlc", KRAKEN + "/0/public/OHLC?pair=XBTUSD&interval=1&since=%d" % since)]


def job_okx(ctx):
    return [Fetch("okx_ticker", OKX + "/api/v5/market/ticker?instId=BTC-USDT-SWAP"),
            Fetch("okx_mark", OKX + "/api/v5/public/mark-price?instType=SWAP&instId=BTC-USDT-SWAP"),
            Fetch("okx_index", OKX + "/api/v5/market/index-tickers?instId=BTC-USDT")]


def job_clock(ctx):
    return [Fetch("coinbase_time", COINBASE + "/time"), Fetch("kraken_time", KRAKEN + "/0/public/Time"),
            Fetch("okx_time", OKX + "/api/v5/public/time"), Fetch("polymarket_clob_time", CLOB + "/time")]


def job_status(ctx):
    return [Fetch(n, u) for n, u in STATUS_PAGES.items() if n not in ctx.dead_status]


def job_ping(ctx):
    """Cheap per-venue round-trip pings on warm keep-alive connections (~1 request/s in total)."""
    eth_bn = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "eth_blockNumber", "params": []})
    specs = [("ping_coinbase", COINBASE + "/time", None), ("ping_kraken", KRAKEN + "/0/public/Time", None),
             ("ping_okx", OKX + "/api/v5/public/time", None), ("ping_polymarket_clob", CLOB + "/time", None),
             ("ping_polygon_rpc", POLYGON_RPCS[0], eth_bn)]
    out = []
    for name, url, post in specs:
        f = Fetch(name, url, "POST" if post else "GET", post)
        f.extra["warm"] = PING_POOL.one(f)
        out.append(f)
        if not f.extra["warm"] and f.error is None:      # first request on a new socket: take a warm sample too
            g = Fetch(name, url, "POST" if post else "GET", post)
            g.extra["warm"] = PING_POOL.one(g)
            out.append(g)
    return out


def job_failure_probe(ctx):
    return [Fetch("collector_failure_probe", "http://127.0.0.1:9/probe")]  # closed port: a real, local failure


def job_boundary(ctx):
    B = int(time.time()) // ROUND_S * ROUND_S
    return [Fetch("kraken_trades_twap60",
                  KRAKEN + "/0/public/Trades?pair=XBTUSD&since=%d&count=1000" % ((B - 300) * 1000000000),
                  extra={"boundary": B}),
            Fetch("coinbase_candle60", COINBASE + "/products/BTC-USD/candles?granularity=60&start=%s&end=%s" % (
                iso_z(B - 180), iso_z(B)), extra={"boundary": B})]


def job_pm_live(ctx):
    """Current + next 15m round (Gamma); current round's Up/Down order books, instant price, and terms."""
    b = int(time.time()) // ROUND_S * ROUND_S
    cur_slug = "btc-updown-15m-%d" % b
    out = []
    cur = do_fetch(gamma_fetch(cur_slug)); out.append(cur)
    out.append(do_fetch(gamma_fetch("btc-updown-15m-%d" % (b + ROUND_S))))
    if time.time() - ctx.cp_last >= 30:       # polymarket.com rate-limits (saw HTTP 429): at most every 30 s
        ctx.cp_last = time.time()
        out.append(do_fetch(crypto_price_fetch(cur_slug)))
    try:
        if cur.status == 200:
            j = jloads(cur.body)
            if j:
                e, m = j[0], j[0]["markets"][0]
                toks = json.loads(m["clobTokenIds"]); outs = json.loads(m["outcomes"])
                for t, o in zip(toks, outs):
                    out.append(do_fetch(Fetch("polymarket_clob_book", CLOB + "/book?token_id=" + t,
                                              extra={"outcome": o, "slug": m["slug"]})))
                terms, blob, tsha = terms_of(e, m)
                key = e.get("seriesSlug") or "btc-up-or-down-15m"
                prev = ctx.terms_seen.get(key)
                if prev is None or prev.get("sha") != tsha:
                    x = {"terms_sha": tsha, "series_key": key, "slug": m["slug"],
                         "prev_terms_sha": prev.get("sha") if prev else None}
                    out.append(synthetic("polymarket_terms", "derived://polymarket/gamma-terms/" + m["slug"], blob, x))
                    if toks:
                        out.append(do_fetch(Fetch("polymarket_fee_rate", CLOB + "/fee-rate?token_id=" + toks[0],
                                                  extra={"token_id": toks[0]})))
                        out.append(do_fetch(Fetch("polymarket_tick_size", CLOB + "/tick-size?token_id=" + toks[0],
                                                  extra={"token_id": toks[0]})))
                    ctx.terms_seen[key] = {"sha": tsha, "first_seen_ms": int(time.time() * 1000), "slug": m["slug"]}
    except Exception as e:
        log.debug("pm_live follow-ups: %s", e)
    return out


def job_pm_settle(ctx):
    """Last 3 completed rounds: Gamma + instant price (+ on-chain payout once per resolved round)."""
    b = int(time.time()) // ROUND_S * ROUND_S
    out = []
    for k in (1, 2, 3):
        slug = "btc-updown-15m-%d" % (b - ROUND_S * k)
        g = do_fetch(gamma_fetch(slug)); out.append(g)
        res = _resolved_of(g.body) if g.status == 200 else None
        if slug not in ctx.cp_done:
            cp = do_fetch(crypto_price_fetch(slug, res)); out.append(cp)
            try:
                if cp.status == 200 and res and jloads(cp.body).get("completed"):
                    ctx.cp_done.add(slug)
            except Exception:
                pass
        if res and slug not in ctx.payout_done:
            pf = payout_fetches(g.body, {"label": "first_seen"})
            out += pf
            if pf and all(p.status == 200 and not p.error for p in pf[-2:]):
                ctx.payout_done.add(slug)
    return out


def job_refetch(ctx):
    """+5m / +1h / +24h re-fetch of a settled round: Gamma again, plus Coinbase and Kraken 1m candles
    covering the settlement window. 'base' entries capture the candle baseline right after settlement."""
    out = []
    for e in ctx.refetch_snapshot(int(time.time() * 1000))[:3]:
        slug = e["slug"]; S = slug_start(slug); E = S + ROUND_S
        win = [S - 60, E - 60]   # candles whose open time is in [S-60, E-60] cover the TWAP lookback + round
        ex = {"entry": {k: e[k] for k in ("slug", "label", "original_entry_hash", "original_body_sha256",
                                           "snapshot", "candle_base") if k in e}, "slug": slug, "label": e["label"],
              "win": win}
        for src in e["pending"]:
            if src == "polymarket_gamma_refetch":
                g = do_fetch(gamma_fetch(slug, src, ex)); out.append(g)
                if g.status == 200:
                    out += payout_fetches(g.body, {"label": e["label"]})
            elif src == "coinbase_candles_refetch":
                u = COINBASE + "/products/BTC-USD/candles?granularity=60&start=%s&end=%s" % (iso_z(S - 60), iso_z(E))
                out.append(do_fetch(Fetch(src, u, extra=ex)))
            elif src == "kraken_ohlc_refetch":
                out.append(do_fetch(Fetch(src, KRAKEN + "/0/public/OHLC?pair=XBTUSD&interval=1&since=%d" % (S - 61), extra=ex)))
    return out


def job_chainlink(ctx):
    out = []
    for rpc in POLYGON_RPCS:  # first RPC that answers wins; failures are logged as rows too
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                           "params": [{"to": CL_BTCUSD_POLYGON, "data": SEL_LATEST_ROUND}, "latest"]})
        f = do_fetch(Fetch("chainlink_polygon", rpc, "POST", body, {"rpc": rpc, "decimals": ctx.decimals}))
        out.append(f)
        if f.status == 200 and not f.error and b'"result"' in (f.body or b""):
            break
    return out


def job_chainlink_decimals(ctx):
    out = []
    for rpc in POLYGON_RPCS:
        body = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "eth_call",
                           "params": [{"to": CL_BTCUSD_POLYGON, "data": SEL_DECIMALS}, "latest"]})
        f = do_fetch(Fetch("chainlink_polygon_decimals", rpc, "POST", body, {"rpc": rpc}))
        out.append(f)
        if f.status == 200 and not f.error:
            break
    return out


def _multi(fn):
    """Wrap a job that returns unfetched Fetches so it fetches them in the worker."""
    def run(ctx):
        return [f if f.recv_ms else do_fetch(f) for f in fn(ctx)]
    return run


class Job:
    def __init__(self, name, fn, near_s=NEAR_EVERY_S, far_s=FAR_EVERY_S, ready=None):
        self.name, self.fn, self.near_s, self.far_s, self.ready = name, fn, near_s, far_s, ready
        self.last_attempt = 0.0
        self.backoff_until = 0.0
        self.fails = 0
        self.target = None

    def due_at(self, near):
        return max(self.last_attempt + (self.near_s if near else self.far_s), self.backoff_until)

    def is_due(self, now, near):
        if now < self.backoff_until:
            return False
        if self.ready is not None:
            return bool(self.ready(now))
        return now >= self.due_at(near)


def is_near_close(now_s):
    r = now_s % ROUND_S
    return r >= ROUND_S - NEAR_S or r < NEAR_S

# ---------------------------------------------------------------- collector
class Collector:
    def __init__(self, a):
        os.makedirs(a.out, exist_ok=True)
        self.a = a
        self.out = a.out
        self.store = Store(a.out)
        self.ctx = Ctx()
        self.ctx.failure_probe = a.failure_probe
        self.ctx.refetch_snapshot = self.refetch_snapshot
        self.lock = threading.Lock()
        self.state_path = os.path.join(a.out, "state.json")
        self.state = {"v": 1, "registered": {}, "queue": [], "terms_seen": {}, "payout_done": []}
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path) as fh:
                    self.state.update(json.load(fh))
            except ValueError:
                log.error("state.json unreadable; starting with empty state (old file kept as state.json.bad)")
                os.replace(self.state_path, self.state_path + ".bad")
        self.ctx.terms_seen = self.state["terms_seen"]
        self.ctx.payout_done = set(self.state["payout_done"])
        self.delays = a.delays
        self.stop = False
        self.started_ms = int(time.time() * 1000)
        self.started_mono_ns = time.monotonic_ns()
        self.run_id = uuid.uuid4().hex[:12]
        try:
            with open("/proc/sys/kernel/random/boot_id") as fh:
                self.os_boot_id = fh.read().strip()
        except OSError:
            self.os_boot_id = "noboot"
        # monotonic values are only comparable between rows that share the same boot_id
        self.boot_id = "%s:%s" % (self.os_boot_id, self.run_id)
        self.events_path = a.events
        self.events, self.events_sha, self._events_mtime = [], None, None
        self.fn = None
        self.counts, self.reasons, self.brief_id = False, [], a.brief_id
        self.hb_last = 0.0
        self.skews, self.rules_seen, self.src_state = {}, set(), {}
        self.probe_done = False
        self.ref_done = None
        self.state_dirty = False
        self.unavailable = {"chainlink_datastreams": "needs authenticated API (HMAC user id + secret); no free unauthenticated access"}
        self.jobs = self.make_jobs()

    # ---- jobs
    def make_jobs(self):
        def boundary_ready(now):
            B = int(now) // ROUND_S * ROUND_S
            return 8 <= now - B < 150 and self.ref_done != B

        def refetch_ready(now):
            return bool(self.refetch_snapshot(int(now * 1000)))
        js = [Job("chainlink_decimals", job_chainlink_decimals, 3600, 3600),
              Job("coinbase", _multi(job_coinbase)), Job("kraken", _multi(job_kraken)),
              Job("okx", _multi(job_okx)), Job("polymarket_live", job_pm_live),
              Job("polymarket_settle", job_pm_settle, 60, 60), Job("chainlink_polygon", job_chainlink),
              Job("clock", _multi(job_clock), 60, 60), Job("ping", job_ping, PING_EVERY_S, PING_EVERY_S), Job("status", _multi(job_status), STATUS_EVERY_S, STATUS_EVERY_S),
              Job("boundary_refs", _multi(job_boundary), 10, 10, ready=boundary_ready),
              Job("refetch", job_refetch, 15, 15, ready=refetch_ready)]
        if self.a.failure_probe:
            js.append(Job("failure_probe", _multi(job_failure_probe), 120, 120, ready=lambda now: not self.probe_done))
        return js

    # ---- state
    def save_state(self):
        with self.lock:
            self.state["payout_done"] = sorted(self.ctx.payout_done)
            data = canon(jsonable(self.state)).encode("ascii")
        tmp = self.state_path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(data); fh.flush(); os.fsync(fh.fileno())
        os.replace(tmp, self.state_path)
        self.state_dirty = False

    def refetch_snapshot(self, now_ms):
        with self.lock:
            out = []
            for e in self.state["queue"]:
                if not e["done"] and e["due_ms"] <= now_ms and e["pending"]:
                    c = json.loads(json.dumps(e))
                    c["candle_base"] = self.state["registered"].get(e["slug"], {}).get("candle_base", {})
                    out.append(c)
            return out

    # ---- startup integrity (once; no re-import mid-run)
    def startup_checks(self):
        a = self.a
        self.reload_events()
        pin_ok, pins, data = pin_check(a.exec_dir, a.pin_file)
        self.pin_ok, self.pins = pin_ok, pins
        mods = {}
        if pin_ok:
            mods, err = load_verified_modules(data)
            if err:
                log.warning("pinned import failed (%s): using local fallback tagger", err)
                mods = {}
        else:
            log.warning("PIN CHECK FAILED: not importing the shared code; local fallback tagger; run does not count toward findings")
            for n, d in pins.items():
                if isinstance(d, dict) and not d.get("ok"):
                    log.warning("  pin %s: %s", n, d.get("problem"))
        self.fn = {"session_of": _local_session_of, "bank_closed": _local_bank_closed,
                   "nyse_closed": _local_nyse_closed, "event_window": _local_event_window}
        if "sessions" in mods and "calendar_rules" in mods:
            try:
                self.fn.update(session_of=mods["sessions"].session_of, bank_closed=mods["calendar_rules"].bank_closed,
                               nyse_closed=mods["calendar_rules"].nyse_closed,
                               event_window=mods["calendar_rules"].event_window)
                _IMPL.update(session="sessions.py", bank_closed="calendar_rules.py", nyse_closed="calendar_rules.py",
                             event_window="calendar_rules.py")
            except AttributeError as e:
                log.warning("pinned modules lack an expected function (%s): local fallback tagger", e)
        self.brief = load_brief(a.exec_dir, a.brief_id, mods.get("brief"), self.events_sha)
        # verify_briefs.py: subprocess, read-only, pinned hash first
        vb_path = os.path.join(a.exec_dir, "verify_briefs.py")
        self.vb = {"exit_code": None, "ran": False, "output_tail": None}
        if pins.get("verify_briefs.py", {}).get("ok"):
            try:
                r = subprocess.run([sys.executable, "-B", vb_path], capture_output=True, timeout=30, cwd=a.exec_dir)
                self.vb = {"exit_code": r.returncode, "ran": True,
                           "output_tail": (r.stdout + r.stderr).decode("utf-8", "replace")[-400:]}
            except Exception as e:
                self.vb = {"exit_code": None, "ran": False, "output_tail": "%s: %s" % (type(e).__name__, e)}
        else:
            self.vb["output_tail"] = "not run: verify_briefs.py failed the hash pin"
        reasons = []
        if not self.pin_ok:
            reasons.append("pinned_hash_mismatch")
        if not self.brief["valid"]:
            reasons.append("no_valid_brief")
        if self.vb["exit_code"] != 0:
            reasons.append("brief_verify_failed")
        self.reasons = reasons
        self.counts = not reasons
        try:   # information only: hashed, never imported, never affects counts_toward_findings
            with open(os.path.join(a.exec_dir, "gate.py"), "rb") as fh:
                self.gate_sha = hashlib.sha256(fh.read()).hexdigest()
        except OSError:
            self.gate_sha = None
        try:
            self.gate_sums = parse_sums(open(os.path.join(a.exec_dir, "SHA256SUMS"), encoding="utf-8").read()).get("gate.py")
        except OSError:
            self.gate_sums = None
        self.l_head = ledger_head(a.exec_dir)
        self.write_header()

    def write_header(self):
        b = self.brief
        parsed = {"brief_id": self.brief_id, "brief_valid": b["valid"], "brief_problems": b["problems"],
                  "brief_sha256": b["sha256"], "ledger_line_sha256": b["ledger_line_sha256"],
                  "ledger_line": b["ledger_line"], "ledger_head": self.l_head,
                  "ledger_head_expected": FROZEN_LEDGER_HEAD, "ledger_head_matches_expected": self.l_head == FROZEN_LEDGER_HEAD,
                  "gate_py_sha256": self.gate_sha, "gate_py_sha256sums": self.gate_sums,
                  "gate_hash_match": self.gate_sha is not None and self.gate_sha == self.gate_sums, "gate_note": "information only; gate.py is not imported or pinned",
                  "events_sha256": self.events_sha,
                  "brief_events_sha256": b.get("events_file_sha256_in_brief"),
                  "brief_events_sha_matches_collector": b.get("events_sha_matches_collector"),
                  "verify_briefs_exit_code": self.vb["exit_code"], "verify_briefs": self.vb,
                  "pin_ok": self.pin_ok, "pins": self.pins, "pin_file": self.a.pin_file,
                  "counts_toward_findings": self.counts, "reason": ",".join(self.reasons) or None,
                  "impl": dict(_IMPL), "collector_version": VERSION, "mode": "once" if self.a.once else "loop", "node_id": self.a.node_id,
                  "boot_id": self.boot_id, "os_boot_id": self.os_boot_id, "run_id": self.run_id,
                  "process_start_ms": self.started_ms, "process_start_mono_ns": self.started_mono_ns, "pid": os.getpid(),
                  "mono_note": "mono_*_ns come from time.monotonic_ns(); compare them only between rows with the same boot_id", "python": sys.version.split()[0],
                  "platform": sys.platform,
                  "refetch_delays_s": self.delays, "note": "pins/brief/verify are checked once at startup only"}
        self.meta_row("collector_run_header", parsed, body=b["raw"])
        log.info("run header: brief_id=%s counts_toward_findings=%s reason=%s verify_briefs_exit=%s",
                 self.brief_id, self.counts, ",".join(self.reasons) or None, self.vb["exit_code"])

    # ---- events / tags
    def reload_events(self):
        try:
            st = os.stat(self.events_path)
        except OSError:
            self.events, self.events_sha, self._events_mtime = [], None, None
            return
        if st.st_mtime == self._events_mtime:
            return
        raw = open(self.events_path, "rb").read()
        try:
            self.events = json.loads(raw)
        except Exception as e:
            log.error("events.json unparsable (%s); using no events", e)
            self.events = {"events": []}
        self.events_sha = hashlib.sha256(raw).hexdigest()
        self._events_mtime = st.st_mtime

    def tags(self, ms):
        t = {"session": None, "bank_closed": None, "nyse_closed": None, "event_window": [], "event_window_status": None}
        if self.fn is None:
            return t
        try:
            t["session"] = self.fn["session_of"](ms)
            t["bank_closed"] = bool(self.fn["bank_closed"](ms))
            t["nyse_closed"] = bool(self.fn["nyse_closed"](ms))
            ev = self.fn["event_window"](ms, self.events if self.events else {"events": []})
            t["event_window"] = list(ev.get("kinds", [])) if isinstance(ev, dict) else list(ev)
            t["event_window_status"] = ev.get("status") if isinstance(ev, dict) else None
        except Exception as e:
            log.warning("tagging failed: %s: %s", type(e).__name__, e)
        return t

    def common(self):
        return {"node_id": self.a.node_id, "boot_id": self.boot_id, "brief_id": self.brief_id, "counts_toward_findings": self.counts,
                "reason": ",".join(self.reasons) or None, "tag_impl": dict(_IMPL)}

    def st(self, source):
        return self.src_state.setdefault(source, {"last_ok_ms": None, "last_attempt_ms": None, "ok": 0, "errors": 0,
                                                  "consecutive_errors": 0, "last_error": None, "last_error_class": None,
                                                  "origin": origin_of(source)})

    # ---- rows
    def meta_row(self, source, parsed, body=None):
        ms = int(time.time() * 1000)
        sha = self.store.save_raw(body) if body is not None else None
        mono = time.monotonic_ns()
        row = {"v": 1, "kind": kind_of(source), "origin": origin_of(source), "source": source, "url": None,
               "method": None, "http_status": None, "request_ms": ms, "capture_ms": ms, "latency_ms": 0,
               "sent_ms": ms, "recv_ms": ms, "mono_sent_ns": mono, "mono_recv_ns": mono,
               "venue_ts_ms": None, "venue_ts_kind": None, "venue_ts_res_ms": None,
               "venue_ts_reason": "collector-generated row, not a venue response", "venue_lag_ms": None,
               "body_sha256": sha, "body_len": None if body is None else len(body), "date_header": None,
               "error": None, "error_class": None, "parsed": jsonable(parsed), "raw_strings": {}, "flags": []}
        row.update(self.tags(ms)); row.update(self.common())
        return self.store.append(row)

    def write_row(self, f):
        src = f.source
        s = self.st(src)
        s["last_attempt_ms"] = f.recv_ms
        ok = f.error is None and f.status is not None and 200 <= f.status < 300
        sha = self.store.save_raw(f.body) if f.body is not None else None
        parsed, raw_str, flags, perr = {}, {}, [], None
        if ok:
            try:
                parsed, raw_str = PARSERS[src](f, jloads(f.body))
                sanity_check(src, f, parsed)  # hardening: future time / crossed book / [0,1] outcome price
                flags += parsed.pop("_flags", [])
                self.pre_hooks(f, parsed, raw_str, flags)
            except Exception as e:
                perr = "parse: %s: %s" % (type(e).__name__, e)
                ok = False; parsed, raw_str, flags = {}, {}, []
        err = f.error or perr
        eclass = f.error_class or ("parse" if perr else None)
        if ok:
            s["last_ok_ms"] = f.recv_ms; s["ok"] += 1; s["consecutive_errors"] = 0
        else:
            s["errors"] += 1; s["consecutive_errors"] += 1; s["last_error"] = err; s["last_error_class"] = eclass
        if src in STATUS_PAGES and f.status == 404:
            self.ctx.dead_status.add(src); log.info("%s: 404, skipping from now on", src)
        vts, vkind, vres, vreason = venue_ts(src, parsed, ok)
        row = {"v": 1, "kind": kind_of(src), "origin": origin_of(src), "source": src, "url": f.url, "method": f.method,
               "http_status": f.status, "request_ms": f.req_ms, "capture_ms": f.recv_ms,
               "sent_ms": f.req_ms, "recv_ms": f.recv_ms, "mono_sent_ns": f.mono_sent_ns, "mono_recv_ns": f.mono_recv_ns,
               "venue_ts_ms": vts, "venue_ts_kind": vkind, "venue_ts_res_ms": vres, "venue_ts_reason": vreason,
               "venue_lag_ms": None if vts is None else f.recv_ms - vts,
               "latency_ms": f.recv_ms - f.req_ms, "body_sha256": sha,
               "body_len": None if f.body is None else len(f.body), "date_header": f.date_hdr,
               "error": err, "error_class": eclass, "parsed": jsonable(parsed), "raw_strings": jsonable(raw_str),
               "flags": sorted(set(flags))}
        row.update(self.tags(f.recv_ms)); row.update(self.common())
        row = self.store.append(row)
        if ok:
            try:
                self.post_hooks(f, row, parsed)
            except Exception as e:
                log.error("post-hook %s failed: %s: %s", src, type(e).__name__, e)
        return ok

    def pre_hooks(self, f, parsed, raw_str, flags):
        src = f.source
        if src in ("coinbase_time", "kraken_time", "okx_time", "polymarket_clob_time"):
            self.skews[src] = parsed
            if parsed["skew_flag"]:
                log.warning("CLOCK SKEW FLAG %s: skew %d ms (>%d) range [%d,%d]", src, parsed["skew_ms"],
                            SKEW_FLAG_MS, parsed["skew_min_ms"], parsed["skew_max_ms"])
                flags.append("CLOCK_SKEW")
        elif src == "chainlink_polygon_decimals" and parsed.get("decimals") is not None:
            self.ctx.decimals = parsed["decimals"]
        elif src == "polymarket_gamma" and parsed.get("found"):
            if parsed["rules_sha256"] in self.rules_seen:
                raw_str.pop("rules_text", None)
            self.rules_seen.add(parsed["rules_sha256"])
        elif src in ("polymarket_gamma_refetch", "coinbase_candles_refetch", "kraken_ohlc_refetch"):
            ent = f.extra["entry"]
            rf = {"label": ent["label"], "original_entry_hash": ent["original_entry_hash"],
                  "original_body_sha256": ent["original_body_sha256"], "body_sha256": hashlib.sha256(f.body).hexdigest()}
            rf["body_sha256_same_as_original"] = rf["body_sha256"] == ent["original_body_sha256"] if src == "polymarket_gamma_refetch" else None
            diffs = {}
            if src == "polymarket_gamma_refetch":
                snap = ent["snapshot"]
                diffs = {k: [snap.get(k), jsonable(parsed.get(k))] for k in COMPARE_FIELDS
                         if snap.get(k) != jsonable(parsed.get(k))}
            elif ent["label"] != "base":
                base = (ent.get("candle_base") or {}).get(src)
                if base is None:
                    rf["baseline"] = "missing"
                else:
                    new = parsed.get("window_candles", {})
                    for t in sorted(set(base) | set(new)):
                        if base.get(t) != new.get(t):
                            diffs[t] = [base.get(t), new.get(t)]
            rf["diffs"] = diffs
            parsed["refetch"] = rf
            if diffs:
                flags.append("HISTORICAL_RECORD_CHANGED")
                log.warning("HISTORICAL_RECORD_CHANGED %s %s %s: %s", src, ent["slug"], ent["label"], list(diffs)[:6])
        elif src == "polymarket_crypto_price":
            pass

    def post_hooks(self, f, row, parsed):
        src = f.source
        if src == "polymarket_gamma" and parsed.get("found") and parsed.get("resolved_outcome") \
                and parsed.get("final_price_micro") is not None:
            self.register_round(parsed, row)
        elif src in ("polymarket_gamma_refetch", "coinbase_candles_refetch", "kraken_ohlc_refetch"):
            ent = f.extra["entry"]
            with self.lock:
                if ent["label"] == "base" and src != "polymarket_gamma_refetch":
                    reg = self.state["registered"].get(ent["slug"])
                    if reg is not None:
                        reg.setdefault("candle_base", {})[src] = parsed.get("window_candles", {})
                for q in self.state["queue"]:
                    if q["slug"] == ent["slug"] and q["label"] == ent["label"] and src in q["pending"]:
                        q["pending"].remove(src)
                        if not q["pending"]:
                            q["done"] = True; q["done_ms"] = row["capture_ms"]
                self.state_dirty = True
        elif src == "polymarket_terms":
            self.state_dirty = True
        elif src == "polygon_payout":
            self.state_dirty = True

    def register_round(self, parsed, row):
        slug = parsed["slug"]
        with self.lock:
            if slug in self.state["registered"]:
                return
            anchor = row["capture_ms"]
            snap = {k: jsonable(parsed.get(k)) for k in COMPARE_FIELDS}
            self.state["registered"][slug] = {
                "anchor_ms": anchor, "original_entry_hash": row["entry_hash"],
                "original_body_sha256": row["body_sha256"], "closed_time_ms": parsed.get("closed_time_ms"),
                "late_registration": bool(parsed.get("closed_time_ms") and anchor - parsed["closed_time_ms"] > 180000),
                "snapshot": snap, "candle_base": {}}
            cb = ["coinbase_candles_refetch", "kraken_ohlc_refetch"]
            plan = [("base", 0, cb)] + [(REFETCH_LABELS.get(d, "%ds" % d), d, ["polymarket_gamma_refetch"] + cb)
                                        for d in self.delays]
            for label, d, pend in plan:
                self.state["queue"].append({"slug": slug, "label": label, "delay_s": d, "anchor_ms": anchor,
                                            "due_ms": anchor + d * 1000, "pending": list(pend), "done": False,
                                            "original_entry_hash": row["entry_hash"],
                                            "original_body_sha256": row["body_sha256"], "snapshot": snap})
            self.state_dirty = True
        log.info("registered settled round %s (%s) -> re-fetch queue %s", slug, parsed["resolved_outcome"],
                 [REFETCH_LABELS.get(d, "%ds" % d) for d in self.delays])

    # ---- heartbeat
    def write_heartbeat(self, force=False):
        now = time.time()
        if not force and now - self.hb_last < HEARTBEAT_EVERY_S:
            return
        self.hb_last = now
        srcs = {k: dict(v) for k, v in self.src_state.items()}
        for k, why in self.unavailable.items():
            srcs[k] = {"status": "UNAVAILABLE", "reason": why, "last_ok_ms": None, "errors": 0, "origin": "chainlink"}
        with self.lock:
            pend = sum(1 for q in self.state["queue"] if not q["done"])
        hb = {"updated_ms": int(now * 1000), "started_ms": self.started_ms, "pid": os.getpid(), "version": VERSION,
              "rows": self.store.count, "last_seq": self.store.seq, "chain_head": self.store.prev, "sources": srcs,
              "clock": {k: {"skew_ms": v["skew_ms"], "flag": v["skew_flag"]} for k, v in self.skews.items()},
              "clock_flag": any(v["skew_flag"] for v in self.skews.values()), "impl": dict(_IMPL),
              "events_sha256": self.events_sha, "brief_id": self.brief_id, "node_id": self.a.node_id, "boot_id": self.boot_id,
              "counts_toward_findings": self.counts, "reason": ",".join(self.reasons) or None,
              "refetch_pending": pend, "stopping": self.stop}
        p = os.path.join(self.out, "heartbeat.json")
        tmp = p + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(canon(hb).encode("ascii")); fh.flush(); os.fsync(fh.fileno())
        os.replace(tmp, p)

    # ---- running
    def run_jobs(self, jobs, ex):
        now = time.time()
        B = int(now) // ROUND_S * ROUND_S
        futs = {}
        for j in jobs:
            j.last_attempt = now; j.target = B
            futs[ex.submit(j.fn, self.ctx)] = j
        for fut in cf.as_completed(futs):
            j = futs[fut]
            try:
                fetches = fut.result()
            except Exception as e:
                log.error("job %s crashed: %s: %s", j.name, type(e).__name__, e)
                j.fails += 1; j.backoff_until = time.time() + min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2 ** min(j.fails, 6))
                continue
            job_ok, retry = False, 0
            for f in fetches:
                ok = self.write_row(f)
                job_ok = job_ok or ok
                if not ok:
                    log.warning("FAIL %s %s -> http=%s class=%s lat=%dms (%s)", f.source, f.url[:80], f.status,
                                f.error_class, f.recv_ms - f.req_ms, f.error)
                    try:
                        retry = max(retry, min(BACKOFF_MAX_S, int(f.retry_after or 0)))
                    except ValueError:
                        pass
            if j.name == "failure_probe":
                self.probe_done = True
            elif j.name == "boundary_refs":
                if job_ok:
                    self.ref_done = j.target
            if job_ok or not fetches:
                j.fails = 0; j.backoff_until = 0.0
            else:
                j.fails += 1
                wait = max(retry, min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2 ** min(j.fails, 6))) * (0.8 + 0.4 * random.random())
                j.backoff_until = time.time() + wait
                log.warning("job %s failing (%d in a row): backing off %.0fs; other sources continue", j.name, j.fails, wait)
        if self.state_dirty:
            self.save_state()

    def cycle(self, ex):
        self.reload_events()
        now = time.time()
        near = is_near_close(int(now))
        due = [j for j in self.jobs if j.is_due(now, near)]
        if due:
            self.run_jobs(due, ex)
        self.write_heartbeat()
        return near

    def run(self):
        a = self.a
        self.startup_checks()            # brief/pin/verify first; first chained row of the run
        self.meta_row("collector_start", {"version": VERSION, "pid": os.getpid(), "impl": dict(_IMPL),
                                          "events_sha256": self.events_sha, "events_path": self.events_path,
                                          "jobs": [j.name for j in self.jobs], "unavailable": self.unavailable,
                                          "sources": sorted(PARSERS)})
        for k, why in self.unavailable.items():
            self.meta_row(k, {"status": "UNAVAILABLE", "reason": why, "docs": "https://docs.chain.link/data-streams",
                              "probe": "GET %s without credentials returns HTTP 400 requiring UserId/Timestamp/HmacSignature headers" % DATASTREAMS_URL})
        with cf.ThreadPoolExecutor(max_workers=8) as ex:
            self.run_jobs([j for j in self.jobs if j.name == "chainlink_decimals"], ex)
            if a.once:
                self.run_jobs([j for j in self.jobs if j.name != "chainlink_decimals"
                               and (j.ready is None or j.name in ("boundary_refs", "failure_probe") or j.ready(time.time()))], ex)
            else:
                while not self.stop:
                    near = self.cycle(ex)
                    nxt = min([j.due_at(near) for j in self.jobs if j.ready is None] + [time.time() + 1.0])
                    t_end = time.time() + max(0.05, min(1.0, nxt - time.time()))
                    while not self.stop and time.time() < t_end:
                        time.sleep(0.05)
        self.meta_row("collector_stop", {"rows_before_stop": self.store.count, "reason": "once" if a.once else "signal"})
        self.stop = True
        self.save_state()
        self.write_heartbeat(force=True)
        self.store.close()
        log.info("collector stopped; %d rows", self.store.count)


def parse_delays(s):
    try:
        d = [int(x) for x in s.split(",") if x.strip()]
        if d and all(x > 0 for x in d):
            return d
    except ValueError:
        pass
    raise SystemExit("--refetch-delays-s must be comma-separated positive integers")


def main(argv=None):
    here = os.path.dirname(os.path.abspath(__file__))
    env = os.environ.get
    ev_default = env("COLLECTOR_EVENTS") or next((p for p in (os.path.join(here, "events.json"),
                                                              os.path.join(here, "..", "events.json"))
                                                  if os.path.exists(p)), os.path.join(here, "events.json"))
    ap = argparse.ArgumentParser(description="Read-only BTC 15m prediction-round collector (draft). "
                                 "Every option can also be set by the COLLECTOR_* environment variable shown.")
    ap.add_argument("--out", default=env("COLLECTOR_OUT") or os.path.join(here, "data"), help="data folder [COLLECTOR_OUT]")
    ap.add_argument("--once", action="store_true", help="one cycle of every source, then exit")
    ap.add_argument("--events", default=ev_default, help="events.json, read-only [COLLECTOR_EVENTS]; default ./events.json or ../events.json")
    ap.add_argument("--exec-dir", default=env("COLLECTOR_EXEC_DIR") or os.path.join(here, "shared"),
                    help="shared-definitions folder (read-only): sessions.py, calendar_rules.py, brief.py, verify_briefs.py, SHA256SUMS, briefs/ [COLLECTOR_EXEC_DIR]")
    ap.add_argument("--brief-id", default=env("COLLECTOR_BRIEF_ID"), help="id of a brief in <exec-dir>/briefs; without it rows do NOT count toward findings [COLLECTOR_BRIEF_ID]")
    ap.add_argument("--pin-file", default=env("COLLECTOR_PIN_FILE"), help="optional extra expected sha256s ('<hash>  <name>' lines) [COLLECTOR_PIN_FILE]")
    ap.add_argument("--node-id", default=env("COLLECTOR_NODE_ID") or socket.gethostname(),
                    help="written into every row and the heartbeat so runs on different hosts can be told apart [COLLECTOR_NODE_ID]")
    ap.add_argument("--refetch-delays-s", default=",".join(str(x) for x in REFETCH_DELAYS_S),
                    help="seconds after settlement for re-fetches (default 300,3600,86400); shorten only for tests")
    ap.add_argument("--failure-probe", action="store_true", help="make one deliberate failing fetch (closed local port) to prove failure rows")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    a.delays = parse_delays(a.refetch_delays_s)
    os.makedirs(a.out, exist_ok=True)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(sys.stderr),
                                  logging.FileHandler(os.path.join(a.out, "collector.log"))])
    lock = os.path.join(a.out, "collector.lock")
    try:  # single instance per data dir
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY); os.write(fd, str(os.getpid()).encode()); os.close(fd)
    except FileExistsError:
        try:
            pid = int(open(lock).read().strip() or 0); os.kill(pid, 0)
            raise SystemExit("another collector is running on %s (pid %d)" % (a.out, pid))
        except (ValueError, ProcessLookupError, PermissionError):
            os.unlink(lock); fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode()); os.close(fd)
    c = Collector(a)

    def _sig(*_):
        c.stop = True
    signal.signal(signal.SIGINT, _sig); signal.signal(signal.SIGTERM, _sig)
    try:
        c.run()
    finally:
        try:
            os.unlink(lock)
        except OSError:
            pass


if __name__ == "__main__":
    main()

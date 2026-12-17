"""SHADOW-MODE execution bot for the BTC 5m late-round Polymarket model.
NO REAL ORDERS. There is no live order path; live_order_stub.place_order() only raises.

  python bot.py run [--minutes N] [--cap USD] [--data DIR]   # shadow loop (default: forever)
  python bot.py verify [--data DIR]                          # check the ledger hash chain
  python bot.py gate   [--data DIR]                          # fixed-n verdict (read-only vendor/verdict_gate.py)
  python bot.py status [--data DIR]                          # counts, day P&L, pending
Stdlib only. Settlement is the Chainlink BTC/USD 60s TWAP; Coinbase values are logged as a PROXY only."""
import argparse, datetime as dt, hashlib, importlib.util, json, os, sys, time, urllib.request
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import guards as G, ledger as L, model as M

GAMMA = "https://gamma-api.polymarket.com"
CLOB_BOOK = "https://clob.polymarket.com/book?token_id="
CB_CANDLES = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
CB_TICKER = "https://api.exchange.coinbase.com/products/BTC-USD/ticker"
SECS = 300
DECIDE_DELAY = 2        # seconds after T before deciding (lets the T-60 candle close)
DECIDE_WINDOW = 20      # give up on a decision point this many seconds after T
RESOLVE_AFTER = 45      # first resolution poll this many seconds after round end
GATE_EDGE_BPS = 337     # PREREGISTERED (2026-12-10): EDGE 3.37c -> n_target = 1,964 at c=0.453. Do not change mid-run.
GATE_SHA256 = "f3dd6934dd024ec3a69dcf821e33af1e85120dacccb36fb2433b5ee0f630fb72"
try:
    PT = ZoneInfo("America/Los_Angeles")
except Exception:          # Windows Python without tzdata: fall back to the PC local clock (the author's PC is on PT)
    PT = None
SPOT_LABEL = "PROXY: Coinbase BTC-USD, NOT settlement (settles on Chainlink BTC/USD 60s TWAP)"

def get(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": "shadow-bot/1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())

def slug(s): return "btc-updown-5m-%d" % s

def fetch_market(s):
    js = get(GAMMA + "/markets?slug=" + slug(s))
    if not js: raise LookupError("market_not_found")
    m = js[0]
    if m.get("slug") != slug(s): raise LookupError("slug_mismatch")
    outs = json.loads(m.get("outcomes") or "[]"); toks = json.loads(m.get("clobTokenIds") or "[]")
    if outs != ["Up", "Down"] or len(toks) != 2: raise LookupError("outcomes_or_tokens_unexpected")
    return dict(tok_up=toks[0], tok_dn=toks[1], fees_enabled=m.get("feesEnabled"), fee_schedule=m.get("feeSchedule"),
                accepting=m.get("acceptingOrders"), closed=m.get("closed"), min_size=m.get("orderMinSize"),
                gamma_best_ask=m.get("bestAsk"), res_src=m.get("resolutionSource"))

def best_ask(book):
    asks = [float(a["price"]) for a in book.get("asks") or [] if float(a.get("size", 0)) > 0]
    return min(asks) if asks else None

def fetch_book(tok):
    b = get(CLOB_BOOK + tok)
    try: ts = int(b.get("timestamp"))
    except (TypeError, ValueError): ts = None
    return best_ask(b), ts

def fetch_candles(T):
    a = dt.datetime.fromtimestamp(T - 64 * 60, dt.timezone.utc).isoformat(); z = dt.datetime.fromtimestamp(T, dt.timezone.utc).isoformat()
    url = CB_CANDLES + "?granularity=60&start=" + a + "&end=" + z
    return {int(c[0]): [c[3], c[4], c[2], c[1]] for c in get(url)}   # same o,c,h,l mapping as crypto-edge/collect.py

def fetch_event_meta(s):
    js = get(GAMMA + "/events?slug=" + slug(s))
    if not js: return None, None
    e = js[0]; md = e.get("eventMetadata") or {}; mk = (e.get("markets") or [{}])[0]
    return md, mk

def ask_s(a): return "-" if a is None else "%.2f" % a

class Bot:
    def __init__(self, data_dir, cap, lock=True):
        os.makedirs(data_dir, exist_ok=True)
        self.data, self.cap = data_dir, cap
        self.lpath = os.path.join(data_dir, "ledger.jsonl"); self.gpath = os.path.join(data_dir, "gate_rows.jsonl")
        self.lockf = None
        if lock: self._lock()
        self.led = L.Ledger(self.lpath)
        self.mdl = M.load_model()
        self._rebuild_state()

    def _lock(self):
        p = os.path.join(self.data, "bot.lock")
        try:
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY); os.write(fd, str(os.getpid()).encode()); os.close(fd)
        except FileExistsError:
            sys.exit("Another instance holds " + p + ". If none is running, delete it and restart.")
        self.lockf = p

    def unlock(self):
        if self.lockf:
            try: os.remove(self.lockf)
            except OSError: pass

    def _rebuild_state(self):
        rows = self.led.rows()
        self.buys = {r["round"]: r for r in rows if r.get("type") == "decision" and r.get("decision") == "WOULD_BUY"}
        self.resolved = {r["round"]: r for r in rows if r.get("type") == "resolve"}
        self.done = {(r["round"], r["m"]) for r in rows if r.get("type") == "decision"}

    def day_state(self, now):
        today = dt.datetime.fromtimestamp(now, PT).date()
        pnl, streak, pending = 0.0, 0, []
        for rnd in sorted(self.buys):
            b = self.buys[rnd]
            if dt.datetime.fromtimestamp(b["ts"], PT).date() != today: continue
            res = self.resolved.get(rnd)
            if res is None or res.get("won") is None: pending.append(b["size_usd"]); continue
            pnl += res["pnl_usd"]; streak = 0 if res["won"] else streak + 1
        open_count = sum(1 for rnd in self.buys if rnd + SECS > now)
        return round(pnl, 6), streak, pending, open_count

    def decide_point(self, s, m, now):
        T = s + SECS - 60 * m
        row = dict(type="decision", ts=int(now), ts_pt=dt.datetime.fromtimestamp(now, PT).isoformat(timespec="seconds"),
                   round=s, slug=slug(s), m=m, T=T, cap_usd=self.cap, mode="SHADOW")
        sig, mk = {}, {}
        ask_up = ask_dn = ts_up = ts_dn = fee_up = fee_dn = None
        errs = []
        try: mk = fetch_market(s)
        except Exception as e: errs.append("market:" + str(e)[:80])
        try:
            sig = M.signal(self.mdl, fetch_candles(T), s, m)
            if sig.get("err"): errs.append("model:" + sig["err"])
        except Exception as e: errs.append("candles:" + repr(e)[:80])
        if mk:
            if mk.get("accepting") is not True or mk.get("closed") is not False: errs.append("market_not_accepting")
            try: ask_up, ts_up = fetch_book(mk["tok_up"])
            except Exception as e: errs.append("book_up:" + repr(e)[:60])
            try: ask_dn, ts_dn = fetch_book(mk["tok_dn"])
            except Exception as e: errs.append("book_dn:" + repr(e)[:60])
            fee_up = G.fee_per_share(ask_up, mk.get("fee_schedule"), mk.get("fees_enabled"))
            fee_dn = G.fee_per_share(ask_dn, mk.get("fee_schedule"), mk.get("fees_enabled"))
        now_ms = int(time.time() * 1000)
        pnl, streak, pending, open_count = self.day_state(now)
        d = G.decide(p_up=sig.get("p_up"), n_cell=sig.get("n_cell"), ask_up=ask_up, ask_dn=ask_dn, fee_up=fee_up, fee_dn=fee_dn,
                     book_ts_up=ts_up, book_ts_dn=ts_dn, now_ms=now_ms, cap=self.cap, open_count=open_count,
                     day_pnl=pnl, loss_streak=streak, pending=pending, round_taken=s in self.buys)
        if errs and d["decision"] != "SKIP":
            d = dict(decision="SKIP", skip_reason=errs[0], side=None, size_usd=None)
        if d["decision"] == "WOULD_BUY" and mk.get("min_size") is not None:
            d["min_order_ok"] = d["shares"] >= float(mk["min_size"])   # informational in shadow; see README
        try:
            sp = get(CB_TICKER); spot = dict(bid=sp.get("bid"), ask=sp.get("ask"), time=sp.get("time"))
        except Exception as e: spot = dict(err=repr(e)[:60])
        row.update(signal=dict(z=sig.get("z"), lead=sig.get("lead"), vol_bps=sig.get("vol_bps"), est=sig.get("est_cb_proxy"),
                               start_est=sig.get("start_est_cb_proxy"), n_cell=sig.get("n_cell"), err=sig.get("err")),
                   p_up=sig.get("p_up"), ask_up=ask_up, ask_dn=ask_dn,
                   book_age_ms_up=(now_ms - ts_up) if ts_up else None, book_age_ms_dn=(now_ms - ts_dn) if ts_dn else None,
                   fee_up=fee_up, fee_dn=fee_dn, fee_schedule=mk.get("fee_schedule"), fees_enabled=mk.get("fees_enabled"),
                   errors=errs or None, day_pnl=pnl, loss_streak=streak, spot_proxy=spot, spot_proxy_label=SPOT_LABEL)
        row.update(d)
        row.setdefault("p_model", sig.get("p_up")); row.setdefault("ask", None); row.setdefault("fee", None); row.setdefault("cost_bps", None)
        row["hash"] = self.led.append(row)
        self.done.add((s, m))
        if d["decision"] == "WOULD_BUY": self.buys[s] = row
        return row

    def try_resolve(self, now):
        for rnd, b in sorted(self.buys.items()):
            if rnd in self.resolved or now < rnd + SECS + RESOLVE_AFTER: continue
            try: md, mk = fetch_event_meta(rnd)
            except Exception: continue
            if not mk or mk.get("closed") is not True: continue
            try: op = json.loads(mk.get("outcomePrices") or "[]")
            except ValueError: continue
            if op == ["1", "0"]: outcome = "Up"
            elif op == ["0", "1"]: outcome = "Down"
            else: continue
            won = outcome == b["side"]
            ptb, fin = (md or {}).get("priceToBeat"), (md or {}).get("finalPrice")
            row = dict(type="resolve", ts=int(now), round=rnd, slug=slug(rnd), decision="WOULD_BUY", decision_hash=b["hash"],
                       side=b["side"], outcome=outcome, won=won, cost_bps=b["cost_bps"], size_usd=b["size_usd"],
                       pnl_usd=G.shadow_pnl(b["size_usd"], b["shares"], b["fee"], won),
                       chainlink_price_to_beat=ptb, chainlink_final=fin,
                       metadata_agrees=(None if ptb is None or fin is None else ((fin >= ptb) == (outcome == "Up"))))
            row["hash"] = h = self.led.append(row)
            L.append_gate_row(self.gpath, won=won, cost_bps=b["cost_bps"], ledger_hash=h)
            self.resolved[rnd] = row
            print("[resolve] %d side=%s outcome=%s won=%s pnl=%s" % (rnd, b["side"], outcome, won, row["pnl_usd"]), flush=True)

    def run(self, minutes=None):
        now = time.time(); end = now + minutes * 60 if minutes else None
        s0 = int(now) // SECS * SECS
        for m in self.mdl["grid"]:                             # don't backfill points already past at startup
            if now > s0 + SECS - 60 * m + DECIDE_DELAY: self.done.add((s0, m))
        print("SHADOW MODE (no orders). cap=%s USD size=%s USD ledger=%s" % (self.cap, G.size_usd(self.cap), self.lpath), flush=True)
        while end is None or time.time() < end:
            now = time.time(); s = int(now) // SECS * SECS
            for m in self.mdl["grid"]:
                T = s + SECS - 60 * m
                if (s, m) in self.done or now < T + DECIDE_DELAY: continue
                if now > T + DECIDE_WINDOW or s in self.buys:   # missed window / first signal per round only
                    self.done.add((s, m)); continue
                r = self.decide_point(s, m, now)
                pu = r["p_up"]
                print("[%s] round=%d m=%d %s %s p_up=%s askU=%s askD=%s %s" % (r["ts_pt"], s, m, r["decision"], r.get("side") or "",
                      "-" if pu is None else "%.3f" % pu, ask_s(r["ask_up"]), ask_s(r["ask_dn"]), r.get("skip_reason") or r.get("note") or ""), flush=True)
            self.try_resolve(now)
            time.sleep(1.0)
        if minutes:                                            # final sweep so rounds that ended in the run get resolved
            deadline = time.time() + SECS + RESOLVE_AFTER + 60
            while any(r not in self.resolved for r in self.buys) and time.time() < deadline:
                time.sleep(10); self.try_resolve(time.time())

def load_gate():
    p = os.path.join(HERE, "vendor", "verdict_gate.py")
    with open(p, "rb") as f:
        if hashlib.sha256(f.read()).hexdigest() != GATE_SHA256: sys.exit("verdict_gate.py sha256 mismatch: refusing")
    spec = importlib.util.spec_from_file_location("verdict_gate", p); mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("cmd", choices=["run", "verify", "gate", "status"])
    ap.add_argument("--minutes", type=float); ap.add_argument("--cap", type=float, default=float(os.environ.get("SHADOW_CAP_USD", "100")))
    ap.add_argument("--data", default=os.path.join(HERE, "data"))
    a = ap.parse_args()
    lpath = os.path.join(a.data, "ledger.jsonl"); gpath = os.path.join(a.data, "gate_rows.jsonl")
    if a.cmd == "verify":
        ok, n, err = L.verify(lpath); print(json.dumps(dict(ok=ok, rows=n, error=err))); sys.exit(0 if ok else 1)
    if a.cmd == "gate":
        rows, err = L.load_gate_rows(gpath, lpath)
        if err: print(json.dumps(dict(verdict="HARD_FAIL", why=err))); sys.exit(1)
        vg = load_gate()
        out = vg.verdict_rows([r["won"] for r in rows], [r["cost_bps"] for r in rows], GATE_EDGE_BPS)
        out["edge_bps"] = GATE_EDGE_BPS; print(json.dumps(out)); return
    if a.cmd == "status":
        b = Bot(a.data, a.cap, lock=False); pnl, streak, pending, oc = b.day_state(time.time())
        print(json.dumps(dict(rows=b.led.n, would_buys=len(b.buys), resolved=len(b.resolved), today_pnl=pnl, loss_streak=streak, pending=len(pending))))
        return
    b = Bot(a.data, a.cap)
    try: b.run(a.minutes)
    except KeyboardInterrupt: print("stopped", flush=True)
    finally: b.unlock()

if __name__ == "__main__":
    main()

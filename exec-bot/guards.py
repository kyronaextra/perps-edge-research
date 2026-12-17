"""Pure guard functions. Fail closed: anything missing or malformed -> SKIP with a reason."""
import math

MAX_BOOK_AGE_MS = 20_000      # book must be < 20 s old
MAX_FUTURE_SKEW_MS = 5_000    # book timestamp more than 5 s in our future -> clock problem -> skip
MAX_FEE = 0.017               # $/share; above this the shrunk edge (~1.7c) is gone
SIZE_FRAC = 0.0075            # 0.75% of cap per would-buy
DAILY_STOP_FRAC = 0.10        # stop for the day at -10% of cap
MAX_LOSS_STREAK = 6           # or 6 losses in a row
# Frozen model rule (crypto-edge test_default): edge >= 0.05, cell n >= 30, 0.10 <= price <= 0.90, 1c slip, first signal per round.
EDGE_THR = 0.05
MIN_N = 30
SLIP = 0.01
PRICE_MIN, PRICE_MAX = 0.10, 0.90

def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)

def check_book_fresh(book_ts_ms, now_ms, max_age_ms=MAX_BOOK_AGE_MS):
    if not _num(book_ts_ms) or not _num(now_ms):
        return "book_ts_missing"
    age = now_ms - book_ts_ms
    if age < -MAX_FUTURE_SKEW_MS:
        return "book_ts_future"
    if age >= max_age_ms:
        return "book_stale"
    return None

def fee_per_share(price, schedule, fees_enabled):
    """Polymarket docs: fee = C * feeRate * (p*(1-p))^exponent  (exponent=1 on BTC 5m/15m today)."""
    if fees_enabled is False:
        return 0.0
    if fees_enabled is not True or not isinstance(schedule, dict) or not _num(price) or not 0 < price < 1:
        return None
    rate, expo = schedule.get("rate"), schedule.get("exponent")
    if not _num(rate) or not _num(expo) or rate < 0 or expo <= 0:
        return None
    return rate * (price * (1 - price)) ** expo

def check_fee(fee, max_fee=MAX_FEE):
    if not _num(fee) or fee < 0:
        return "fee_unknown"
    if fee > max_fee + 1e-12:
        return "fee_too_high"
    return None

def size_usd(cap, frac=SIZE_FRAC):
    if not _num(cap) or cap <= 0:
        return None
    return round(cap * frac, 2)

def check_one_open(open_count):
    if not isinstance(open_count, int) or isinstance(open_count, bool) or open_count < 0:
        return "position_state_unknown"
    return "position_open" if open_count >= 1 else None

def check_daily_stop(day_pnl, loss_streak, cap, pending):
    if not _num(day_pnl) or not isinstance(loss_streak, int) or isinstance(loss_streak, bool) or not _num(cap) or cap <= 0 \
            or not isinstance(pending, list) or any(not _num(x) for x in pending):
        return "stop_state_unknown"
    limit = -DAILY_STOP_FRAC * cap
    if day_pnl <= limit + 1e-9:
        return "daily_stop_drawdown"
    if loss_streak >= MAX_LOSS_STREAK:
        return "daily_stop_loss_streak"
    if pending and (day_pnl - sum(pending) <= limit + 1e-9 or loss_streak + len(pending) >= MAX_LOSS_STREAK):
        return "stop_unknown_pending"   # an unresolved would-buy could trip the stop if it lost
    return None

def edge(p, ask, slip, fee):
    if not all(_num(x) for x in (p, ask, slip, fee)):
        return None
    return p - (ask + slip + fee)

def _skip(reason, **kw):
    d = dict(decision="SKIP", skip_reason=reason, side=None, size_usd=None); d.update(kw); return d

def decide(p_up, n_cell, ask_up, ask_dn, fee_up, fee_dn, book_ts_up, book_ts_dn, now_ms,
           cap, open_count, day_pnl, loss_streak, pending, round_taken):
    if round_taken is not False:
        return _skip("round_already_taken")
    r = check_daily_stop(day_pnl, loss_streak, cap, pending)
    if r: return _skip(r)
    r = check_one_open(open_count)
    if r: return _skip(r)
    for k, v in (("p_up", p_up), ("n_cell", n_cell), ("ask_up", ask_up), ("ask_dn", ask_dn)):
        if not _num(v): return _skip("missing_input:" + k)
    if not 0 <= p_up <= 1 or not 0 < ask_up < 1 or not 0 < ask_dn < 1:
        return _skip("input_out_of_range")
    for ts in (book_ts_up, book_ts_dn):
        r = check_book_fresh(ts, now_ms)
        if r: return _skip(r)
    for f in (fee_up, fee_dn):
        r = check_fee(f)
        if r: return _skip(r, fee_up=fee_up, fee_dn=fee_dn)
    size = size_usd(cap)
    if size is None: return _skip("cap_invalid")
    eu = edge(p_up, ask_up, SLIP, fee_up); ed = edge(1 - p_up, ask_dn, SLIP, fee_dn)
    base = dict(edge_up=round(eu, 6), edge_dn=round(ed, 6), skip_reason=None)
    side = None
    if eu >= EDGE_THR and eu >= ed: side, p, ask, fee, e = "Up", p_up, ask_up, fee_up, eu
    elif ed >= EDGE_THR: side, p, ask, fee, e = "Down", 1 - p_up, ask_dn, fee_dn, ed
    if side is None:
        return dict(decision="NO_SIGNAL", side=None, size_usd=None, note="edge_below_thr", **base)
    price = ask + SLIP
    notes = []
    if n_cell < MIN_N: notes.append("min_n")
    if not PRICE_MIN <= price <= PRICE_MAX: notes.append("price_band")
    if notes:
        return dict(decision="NO_SIGNAL", side=None, size_usd=None, note=",".join(notes), cand_side=side, **base)
    shares = size / price
    return dict(decision="WOULD_BUY", side=side, p_model=round(p, 6), ask=ask, slip=SLIP, fee=round(fee, 6),
                edge=round(e, 6), cost_bps=int(round((ask + SLIP + fee) * 10000)), size_usd=size,
                shares=round(shares, 4), note="", **base)

def shadow_pnl(size, shares, fee, won):
    fee_usd = shares * fee
    return round((shares - size - fee_usd) if won else (-size - fee_usd), 6)

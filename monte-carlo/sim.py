#!/usr/bin/env python3
"""Monte Carlo bankroll simulator for the BTC 5m Polymarket strategy (paper only).

Model
-----
* Binary contract costs c per contract (ask + slippage + fee); a win pays 1.
  Stake = f * current bankroll.  Win: bankroll *= 1 + f*b with b = (1-c)/c.
  Loss: bankroll *= 1 - f.
* Sizing: flat fraction (default f = 0.75%) or quarter-Kelly
  f = 0.25*(p-c)/(1-c), floored at 0, capped at 5%.
* One trade per 5-minute round, 288 rounds/day.
* Daily stop: halt for the rest of the day once bankroll <= 0.90 * day's
  starting bankroll, or after 6 consecutive losses (streak resets each day).
* Drawdown is measured on bankroll after every executed trade, from the
  running peak (peak starts at the initial bankroll). 50% drawdown means the
  path's max drawdown >= 50%.

Uses numpy if installed, otherwise a stdlib fallback (slower).
Usage: python sim.py [--paths 10000] [--seed 20261216] [--bankroll 100] [--out results.md]
"""
import argparse
import math
import os
import random
import sys
import time

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

C_BAR = 0.4529
P_HAT = 0.4866
ROUNDS_PER_DAY = 288
DEFAULT_F = 0.0075
KELLY_FRACTION = 0.25
KELLY_CAP = 0.05
DAY_STOP = 0.10
LOSS_STREAK_STOP = 6
DD_LEVEL = 0.50


def quarter_kelly(p, c):
    if c >= 1.0:
        return 0.0
    return min(KELLY_CAP, max(0.0, KELLY_FRACTION * (p - c) / (1.0 - c)))


def analytic_g(p, c, f):
    """Expected log growth per trade: p ln(1+f b) + (1-p) ln(1-f), b=(1-c)/c."""
    if f == 0.0:
        return 0.0
    b = (1.0 - c) / c
    return p * math.log(1.0 + f * b) + (1.0 - p) * math.log(1.0 - f)


def scenarios():
    edge = P_HAT - C_BAR
    return [
        ("a null p=c", C_BAR, C_BAR),
        ("b candidate", P_HAT, C_BAR),
        ("c candidate half edge", C_BAR + edge / 2.0, C_BAR),
        ("d fee +1.0c", P_HAT, C_BAR + 0.010),
        ("d fee +1.7c", P_HAT, C_BAR + 0.017),
        ("d fee +2.0c", P_HAT, C_BAR + 0.020),
    ]


def _pct(sorted_vals, q):
    """Linear-interpolated percentile (numpy default method)."""
    n = len(sorted_vals)
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, n - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def simulate(p, c, f, days, paths, bankroll, seed, stops=True, chunk=2000):
    """Return per-path arrays: end bankroll, max drawdown, sum log growth, trades."""
    if np is not None:
        return _simulate_np(p, c, f, days, paths, bankroll, seed, stops, chunk)
    return _simulate_py(p, c, f, days, paths, bankroll, seed, stops)


def _simulate_np(p, c, f, days, paths, bankroll, seed, stops, chunk):
    rng = np.random.default_rng(seed)
    b = (1.0 - c) / c
    win_mult = 1.0 + f * b
    loss_mult = 1.0 - f
    ends, dds, logs, ntr = [], [], [], []
    done = 0
    while done < paths:
        n = min(chunk, paths - done)
        B = np.full(n, float(bankroll))
        peak = B.copy()
        mdd = np.zeros(n)
        sumlog = np.zeros(n)
        trades = np.zeros(n, dtype=np.int64)
        for _d in range(days):
            day_start = B.copy()
            active = np.ones(n, dtype=bool)
            streak = np.zeros(n, dtype=np.int64)
            u = rng.random((ROUNDS_PER_DAY, n))
            for r in range(ROUNDS_PER_DAY):
                if f == 0.0:
                    break
                idx = np.flatnonzero(active)
                if idx.size == 0:
                    break
                win = u[r, idx] < p
                before = B[idx]
                after = before * np.where(win, win_mult, loss_mult)
                B[idx] = after
                sumlog[idx] += np.log(after / before)
                trades[idx] += 1
                pk = np.maximum(peak[idx], after)
                peak[idx] = pk
                mdd[idx] = np.maximum(mdd[idx], 1.0 - after / pk)
                if stops:
                    streak[idx] = np.where(win, 0, streak[idx] + 1)
                    halt = (after <= day_start[idx] * (1.0 - DAY_STOP)) | (streak[idx] >= LOSS_STREAK_STOP)
                    active[idx[halt]] = False
        ends.append(B); dds.append(mdd); logs.append(sumlog); ntr.append(trades)
        done += n
    return (np.concatenate(ends), np.concatenate(dds), np.concatenate(logs), np.concatenate(ntr))


def _simulate_py(p, c, f, days, paths, bankroll, seed, stops):  # pragma: no cover
    rng = random.Random(seed)
    b = (1.0 - c) / c
    win_mult = 1.0 + f * b
    loss_mult = 1.0 - f
    ends, dds, logs, ntr = [], [], [], []
    for _ in range(paths):
        B = float(bankroll); peak = B; mdd = 0.0; sl = 0.0; tr = 0
        for _d in range(days):
            ds = B; active = True; streak = 0
            for _r in range(ROUNDS_PER_DAY):
                u = rng.random()
                if f == 0.0 or not active:
                    continue
                win = u < p
                before = B
                B = before * (win_mult if win else loss_mult)
                sl += math.log(B / before); tr += 1
                peak = max(peak, B); mdd = max(mdd, 1.0 - B / peak)
                if stops:
                    streak = 0 if win else streak + 1
                    if B <= ds * (1.0 - DAY_STOP) or streak >= LOSS_STREAK_STOP:
                        active = False
        ends.append(B); dds.append(mdd); logs.append(sl); ntr.append(tr)
    return ends, dds, logs, ntr


def summarize(res, bankroll):
    ends, dds, logs, ntr = res
    e = sorted(float(x) for x in ends)
    d = sorted(float(x) for x in dds)
    n = len(e)
    total_tr = float(sum(ntr))
    return {
        "median": _pct(e, 0.50), "p05": _pct(e, 0.05), "p95": _pct(e, 0.95),
        "p_below_start": sum(1 for x in e if x < bankroll) / n,
        "p_dd50": sum(1 for x in d if x >= DD_LEVEL) / n,
        "dd_p05": _pct(d, 0.05), "dd_median": _pct(d, 0.50), "dd_p95": _pct(d, 0.95),
        "dd_max": d[-1],
        "sim_g": (float(sum(logs)) / total_tr) if total_tr else 0.0,
        "mean_trades": total_tr / n,
    }


def run_all(paths=10000, seed=20261216, bankroll=100.0, flat_f=DEFAULT_F, horizons=(7, 30)):
    rows = []
    for si, (name, p, c) in enumerate(scenarios()):
        for sizing in ("flat", "qkelly"):
            f = flat_f if sizing == "flat" else quarter_kelly(p, c)
            for days in horizons:
                # same seed per scenario/sizing so horizons share the path prefix
                s = seed + 1000 * si + (0 if sizing == "flat" else 500)
                res = simulate(p, c, f, days, paths, bankroll, s)
                row = summarize(res, bankroll)
                row.update({"scenario": name, "p": p, "c": c, "sizing": sizing, "f": f,
                            "days": days, "g": analytic_g(p, c, f)})
                rows.append(row)
    return rows


def format_table(rows, paths, seed, bankroll):
    L = []
    L.append("# Monte Carlo bankroll simulation: BTC 5m Polymarket (paper only)")
    L.append("")
    L.append(f"Paths/scenario: {paths}. Seed: {seed}. Start bankroll: ${bankroll:.2f}. "
             f"Backend: {'numpy ' + np.__version__ if np is not None else 'stdlib'}.")
    L.append("")
    L.append("Rules: one trade per 5-min round (288/day). Daily stop: halt for the day at -10% of the "
             "day's starting bankroll or after 6 losses in a row (streak resets each day). "
             "Flat sizing f = 0.75%. qkelly = 0.25*(p-c)/(1-c), floored at 0, capped at 5%. "
             "Drawdown measured after each trade from the running peak; DD50 = P(max DD >= 50%). "
             "sim g = mean simulated log growth per executed trade.")
    L.append("")
    L.append("| scenario | p | c | sizing | f | days | median | p05 | p95 | P(<start) | P(DD>=50%) | maxDD p05 | maxDD med | maxDD p95 | maxDD worst | g analytic | g sim | trades/path |")
    L.append("|" + "---|" * 18)
    for r in rows:
        L.append("| {scenario} | {p:.4f} | {c:.4f} | {sizing} | {f:.5f} | {days} | {median:.2f} | {p05:.2f} | {p95:.2f} | "
                 "{p_below_start:.3f} | {p_dd50:.3f} | {dd_p05:.1%} | {dd_median:.1%} | {dd_p95:.1%} | {dd_max:.1%} | "
                 "{g:+.6f} | {sim_g:+.6f} | {mean_trades:.0f} |".format(**r))
    return "\n".join(L) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--paths", type=int, default=10000)
    ap.add_argument("--seed", type=int, default=20261216)
    ap.add_argument("--bankroll", type=float, default=100.0)
    ap.add_argument("--fraction", type=float, default=DEFAULT_F)
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "results.md"))
    a = ap.parse_args(argv)
    t0 = time.time()
    rows = run_all(a.paths, a.seed, a.bankroll, a.fraction)
    txt = format_table(rows, a.paths, a.seed, a.bankroll)
    txt += f"\nRuntime: {time.time() - t0:.1f} s\n"
    with open(a.out, "w", encoding="utf-8") as fh:
        fh.write(txt)
    sys.stdout.write(txt)


if __name__ == "__main__":
    main()

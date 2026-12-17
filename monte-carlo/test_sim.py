#!/usr/bin/env python3
"""Known-answer tests for sim.py. Run: python test_sim.py  (or pytest test_sim.py)"""
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sim

PATHS = 10000
SEED = 20261216


def test_null_p_equals_c_roughly_zero_drift():
    """p = c: per-trade drift is ~0 (slightly negative from variance drag); median end ~ start."""
    c = sim.C_BAR
    f = sim.DEFAULT_F
    g = sim.analytic_g(c, c, f)
    assert g < 0 and abs(g) < 1e-4, g
    res = sim.simulate(c, c, f, 30, PATHS, 100.0, SEED, stops=False)
    s = sim.summarize(res, 100.0)
    # per-trade log drift within 5e-5 of zero
    assert abs(s["sim_g"]) < 5e-5, s["sim_g"]
    # p = c makes each trade a fair bet in arithmetic terms: E[multiplier] = 1,
    # so the MEAN ending bankroll stays at the start (median sits lower from variance drag).
    ends = [float(x) for x in res[0]]
    mean_end = sum(ends) / len(ends)
    se = (sum((x - mean_end) ** 2 for x in ends) / (len(ends) - 1)) ** 0.5 / len(ends) ** 0.5
    assert abs(mean_end - 100.0) < 4 * se, (mean_end, se)
    # drift is far smaller than the candidate's
    g_cand = sim.analytic_g(sim.P_HAT, c, f)
    assert abs(g) < 0.1 * g_cand, (g, g_cand)
    return f"null g={g:+.3e}, sim_g={s['sim_g']:+.3e}, mean end 30d (no stops)={mean_end:.2f} +/- {se:.2f}, median={s['median']:.2f}"


def test_f_zero_bankroll_unchanged():
    """f = 0: every path ends exactly at the start, zero drawdown, zero log growth."""
    for p, c in ((sim.P_HAT, sim.C_BAR), (sim.C_BAR, sim.C_BAR), (0.9, 0.1)):
        ends, dds, logs, ntr = sim.simulate(p, c, 0.0, 30, 500, 100.0, SEED)
        assert all(float(x) == 100.0 for x in ends)
        assert all(float(x) == 0.0 for x in dds)
        assert all(float(x) == 0.0 for x in logs)
    assert sim.analytic_g(sim.P_HAT, sim.C_BAR, 0.0) == 0.0
    assert sim.quarter_kelly(sim.C_BAR, sim.C_BAR) == 0.0  # null -> qkelly f=0
    return "f=0: all paths end at 100.00 exactly"


def test_analytic_g_matches_simulated():
    """Analytic g equals simulated mean log growth per trade within 4 standard errors."""
    out = []
    for p, c, f in ((sim.P_HAT, sim.C_BAR, 0.0075),
                    (sim.C_BAR, sim.C_BAR, 0.0075),
                    (sim.P_HAT, sim.C_BAR + 0.02, 0.0075),
                    (sim.P_HAT, sim.C_BAR, sim.quarter_kelly(sim.P_HAT, sim.C_BAR))):
        ends, dds, logs, ntr = sim.simulate(p, c, f, 7, PATHS, 100.0, SEED + 7, stops=False)
        n = float(sum(ntr))
        sim_g = float(sum(logs)) / n
        b = (1.0 - c) / c
        step_sd = math.sqrt(p * (1 - p)) * abs(math.log(1 + f * b) - math.log(1 - f))
        se = step_sd / math.sqrt(n)
        g = sim.analytic_g(p, c, f)
        assert abs(sim_g - g) < 4 * se, (p, c, f, g, sim_g, se)
        out.append(f"p={p:.4f} c={c:.4f} f={f:.5f}: g={g:+.6f} sim={sim_g:+.6f} 4se={4*se:.1e}")
    return "; ".join(out)


if __name__ == "__main__":
    fails = 0
    for t in (test_null_p_equals_c_roughly_zero_drift, test_f_zero_bankroll_unchanged,
              test_analytic_g_matches_simulated):
        try:
            print(f"PASS {t.__name__}: {t()}")
        except AssertionError as e:
            fails += 1
            print(f"FAIL {t.__name__}: {e}")
    print(f"{3 - fails}/3 passed")
    sys.exit(1 if fails else 0)

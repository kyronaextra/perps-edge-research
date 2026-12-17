"""Fixed-n verdict gate for a binary-market edge test.
PASS only when z > Z and n >= max(N_FLOOR, n_target), where n_target comes from a
PREREGISTERED target edge, never from the observed p_hat (that collapses to plain z>Z).
No defaults for money/probability inputs: missing -> INCOMPLETE, invalid -> HARD_FAIL."""
import math, sys

def n_target(c_bar, edge, z=3.0):
    return math.ceil(z * z * c_bar * (1 - c_bar) / (edge * edge))

def verdict(wins, n, c_bar, edge, z_req=3.0, n_floor=200):
    if None in (wins, n, c_bar, edge):
        return {"verdict": "INCOMPLETE", "why": "missing input"}
    if not (isinstance(wins, int) and isinstance(n, int)) or isinstance(wins, bool) or isinstance(n, bool) or n < 0 or not 0 <= wins <= n \
            or not 0 < c_bar < 1 or not 0 < edge < 1:
        return {"verdict": "HARD_FAIL", "why": "invalid input"}
    if n == 0:
        return {"verdict": "INCOMPLETE", "n": 0}
    p_hat = wins / n
    z = (p_hat - c_bar) / math.sqrt(c_bar * (1 - c_bar) / n)
    need = max(n_floor, n_target(c_bar, edge, z_req))
    if n >= need:
        v = "PASS" if z > z_req else "FAIL"
    else:
        v = "POSITIVE, KEEP LOGGING" if z > z_req else "INCOMPLETE"
    return {"verdict": v, "n": n, "n_needed": need, "p_hat": round(p_hat, 4), "z": round(z, 3)}

def _selftest():
    assert n_target(0.62, 0.03) == 2356
    # lucky streak: 25 wins of 27 (~93%), c=0.62 -> must NOT pass
    r = verdict(25, 27, 0.62, 0.03); assert r["verdict"] == "POSITIVE, KEEP LOGGING", r
    # the old collapsed gate would have passed it
    p = 25 / 27; assert (p - 0.62) / math.sqrt(0.62 * 0.38 / 27) > 3
    assert verdict(1600, 2356, 0.62, 0.03)["verdict"] == "PASS"       # p_hat~0.679
    assert verdict(1461, 2356, 0.62, 0.03)["verdict"] == "FAIL"       # p_hat=c
    assert verdict(None, 10, 0.62, 0.03)["verdict"] == "INCOMPLETE"
    assert verdict(5, 10, 1.2, 0.03)["verdict"] == "HARD_FAIL"
    assert verdict(11, 10, 0.62, 0.03)["verdict"] == "HARD_FAIL"
    print("selftest OK: 8/8")


# ---- v2 additions (QA findings 2026-12-09): integer math, bool rejection, horizon lock ----
def _is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)

def n_target_bps(c_bps, edge_bps, z=3):
    """Exact integer ceil(z^2 * c(1-c) / edge^2) with prices in basis points."""
    num = z * z * c_bps * (10000 - c_bps)
    den = edge_bps * edge_bps
    return -(-num // den)

def verdict_rows(won, c_bps, edge_bps, z_req=3, n_floor=200):
    """won: list of bools per round in time order; c_bps: list of int cost in bps per round.
    Verdict is judged ONCE on the first n_needed rounds; later rows never reopen it."""
    if won is None or c_bps is None or edge_bps is None:
        return {"verdict": "INCOMPLETE", "why": "missing input"}
    if not _is_int(edge_bps) or not 0 < edge_bps < 10000 or len(won) != len(c_bps) \
            or any(not isinstance(w, bool) for w in won) \
            or any(not _is_int(c) or not 0 < c < 10000 for c in c_bps):
        return {"verdict": "HARD_FAIL", "why": "invalid input"}
    n = len(won)
    if n == 0:
        return {"verdict": "INCOMPLETE", "n": 0}
    c_head = c_bps[:n]
    c_bar_bps_ceil = -(-sum(c_head) // n)
    need = max(n_floor, n_target_bps(c_bar_bps_ceil, edge_bps, z_req))
    k = min(n, need)
    wins = sum(won[:k]); c_bar = sum(c_bps[:k]) / k / 10000
    p_hat = wins / k
    z = (p_hat - c_bar) / math.sqrt(c_bar * (1 - c_bar) / k)
    if n >= need:
        v = "PASS" if z > z_req else "FAIL"
    else:
        v = "POSITIVE, KEEP LOGGING" if z > z_req else "INCOMPLETE"
    return {"verdict": v, "judged_on": k, "rows_seen": n, "n_needed": need, "z": round(z, 3)}

def _selftest_v2():
    assert n_target_bps(6100, 300) == 2379          # float version gives 2380
    assert n_target(0.61, 0.03) == 2380              # documents the float bug
    assert n_target_bps(6200, 300) == 2356
    assert verdict(True, True, 0.62, 0.03)["verdict"] == "HARD_FAIL"             # bools rejected in v1 too
    assert verdict_rows([True, True], [6200, 6200], 300)["verdict"] == "INCOMPLETE"
    assert verdict_rows([1, 1], [6200, 6200], 300)["verdict"] == "HARD_FAIL"      # ints not bools
    assert verdict_rows([True], [True], 300)["verdict"] == "HARD_FAIL"            # bool price
    assert verdict_rows([True], [62.0], 300)["verdict"] == "HARD_FAIL"            # float price
    # horizon lock: FAIL at 2356 must not flip after more good rows
    base = [True] * 1461 + [False] * (2356 - 1461)
    r1 = verdict_rows(base, [6200] * 2356, 300); assert r1["verdict"] == "FAIL", r1
    more = base + [True] * 144
    r2 = verdict_rows(more, [6200] * 2500, 300)
    assert r2["verdict"] == "FAIL" and r2["judged_on"] == 2356, r2
    print("selftest v2 OK: 10/10")

if __name__ == "__main__":
    _selftest()
    _selftest_v2()

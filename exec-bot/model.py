"""BTC 5m late-round model, reproduced line-for-line from the model author's model_build.py
(tw, vol_bps, band, lookup, and the z computation inside build_rows) with no numpy.
Live tables = vendor/edge-model.json (sha pinned below). Candles: {start_ts: [open, close, high, low]} (Coinbase 1m)."""
import bisect, hashlib, json, math, os

HERE = os.path.dirname(os.path.abspath(__file__))
MODEL_PATH = os.path.join(HERE, "vendor", "edge-model.json")
MODEL_SHA256 = "ae0fd534d0891fe021cf03984040e6a89830f07c88065b0f9a0de49ecc9147b4"
NAME, SECS = "5m", 300

def model_sha_ok(path=MODEL_PATH):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest() == MODEL_SHA256

def load_model(path=MODEL_PATH):
    if not model_sha_ok(path):
        raise RuntimeError("edge-model.json sha256 mismatch: refusing to run on an unknown model")
    with open(path) as f:
        m = json.load(f)
    t = m["tables"][NAME]
    return dict(edges=m["edges"], grid=t["m"], N=t["n"], P=t["p"], corr_bps=m["bias_correction_bps"],
                L=m["vol_lookback_min"], sigma_floor=m.get("sigma_floor_bps", 1.0))

def tw(cb, T):                                   # model_build.tw
    c = cb.get(T - 60)
    return (c[0] + c[1]) / 2 if c else None

def vol_bps(cb, T, L):                           # model_build.vol_bps (np.std = population std)
    cl = [cb.get(T - 60 * i) for i in range(1, L + 2)]
    r = []
    for a, b in zip(cl[1:], cl[:-1]):
        if a and b: r.append(math.log(b[1] / a[1]))
    if len(r) < 0.7 * L: return None
    mu = sum(r) / len(r)
    return math.sqrt(sum((x - mu) ** 2 for x in r) / len(r)) * 1e4

def band(edges, z):
    return bisect.bisect_right(edges, z)

def lookup(mdl, m, z):                           # model_build.lookup
    G, N, P = mdl["grid"], mdl["N"], mdl["P"]; b = band(mdl["edges"], z)
    if m <= G[-1]: gi = (len(G) - 1, len(G) - 1, 0)
    elif m >= G[0]: gi = (0, 0, 0)
    else:
        for i in range(len(G) - 1):
            if G[i] >= m >= G[i + 1]: gi = (i, i + 1, (G[i] - m) / (G[i] - G[i + 1])); break
    i0, i1, f = gi
    return P[i0][b] * (1 - f) + P[i1][b] * f, min(N[i0][b], N[i1][b])

def signal(mdl, cb, s, m):
    """Signal at T = end - m*60 for the round starting at s. Uses only candles that closed by T."""
    cb = {k: v for k, v in cb.items() if k + 60 <= s + SECS - 60 * m}   # hard no-lookahead filter
    T = s + SECS - m * 60
    corr, L = mdl["corr_bps"], mdl["L"]
    t = tw(cb, T)
    if t is None: return dict(err="candle_T_missing")
    t0 = tw(cb, s)
    if t0 is None: return dict(err="candle_start_missing")
    v = vol_bps(cb, T, L)
    if v is None: return dict(err="vol_insufficient_candles")
    est = t * (1 + corr / 1e4); lead = est - t0 * (1 + corr / 1e4)
    sig = max(v, mdl["sigma_floor"]) / 1e4 * est * math.sqrt(m)
    z = lead / sig
    p, n = lookup(mdl, m, z)
    return dict(err=None, T=T, est_cb_proxy=est, start_est_cb_proxy=t0 * (1 + corr / 1e4), lead=lead, vol_bps=v, z=z, p_up=p, n_cell=n)

"""Append-only JSONL ledger with a sha256 chain (same pattern as hour-logger/logger.py):
row["prev"] = previous row hash; row["hash"] = sha256(json.dumps(row_without_hash, sort_keys=True))."""
import hashlib, json, os

ZERO = "0" * 64

class ChainBroken(RuntimeError):
    pass

def _h(row):
    return hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()

def iter_rows(path):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for i, line in enumerate(f, 1):
            if line.strip():
                yield i, line

def verify(path):
    """-> (ok, n_rows, error_or_None)"""
    prev, n = ZERO, 0
    for i, line in iter_rows(path):
        try:
            row = json.loads(line)
        except ValueError:
            return False, n, f"line {i}: not JSON"
        if not isinstance(row, dict) or "hash" not in row or "prev" not in row:
            return False, n, f"line {i}: no prev/hash"
        h = row.pop("hash")
        if row["prev"] != prev:
            return False, n, f"line {i}: prev mismatch (row deleted or reordered)"
        if _h(row) != h:
            return False, n, f"line {i}: hash mismatch (row edited)"
        prev, n = h, n + 1
    return True, n, None

class Ledger:
    def __init__(self, path):
        self.path = path
        ok, n, err = verify(path)
        if not ok:
            raise ChainBroken(f"{path}: {err}. Refusing to append. Move the file aside and investigate.")
        self.n = n
        self.last = ZERO
        for _, line in iter_rows(path):
            self.last = json.loads(line)["hash"]

    def append(self, row):
        row = dict(row); row.pop("hash", None); row["prev"] = self.last
        row["hash"] = h = _h(row)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n"); f.flush(); os.fsync(f.fileno())
        self.last, self.n = h, self.n + 1
        return h

    def rows(self):
        return [json.loads(l) for _, l in iter_rows(self.path)]

def append_gate_row(path, won, cost_bps, ledger_hash):
    if not isinstance(won, bool):
        raise ValueError("won must be bool")
    if not isinstance(cost_bps, int) or isinstance(cost_bps, bool) or not 0 < cost_bps < 10000:
        raise ValueError("cost_bps must be int in (0, 10000)")
    if not isinstance(ledger_hash, str) or len(ledger_hash) != 64:
        raise ValueError("hash must be 64-hex ledger hash")
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"won": won, "cost_bps": cost_bps, "hash": ledger_hash}, sort_keys=True) + "\n")

def load_gate_rows(gate_path, ledger_path):
    """Every gate row must point at a resolve row in a valid ledger with the same won/cost_bps. -> (rows, err)"""
    ok, _, err = verify(ledger_path)
    if not ok:
        return None, "ledger chain broken: " + err
    res = {}
    for _, line in iter_rows(ledger_path):
        r = json.loads(line)
        if r.get("type") == "resolve":
            res[r["hash"]] = (r.get("won"), r.get("cost_bps"))
    rows, seen = [], set()
    for i, line in iter_rows(gate_path):
        try:
            g = json.loads(line)
        except ValueError:
            return None, f"gate line {i}: not JSON"
        if set(g) != {"won", "cost_bps", "hash"}:
            return None, f"gate line {i}: wrong keys"
        if g["hash"] in seen:
            return None, f"gate line {i}: duplicate hash"
        if g["hash"] not in res:
            return None, f"gate line {i}: hash not a resolved would-buy in ledger"
        if res[g["hash"]] != (g["won"], g["cost_bps"]):
            return None, f"gate line {i}: won/cost_bps differ from ledger"
        seen.add(g["hash"]); rows.append(g)
    return rows, None

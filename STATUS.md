# Status: where we're leaving off (Dec 16, 2026)

Paper / shadow only. Nothing live.

## Edge: none proven

- Best candidate: **BTC 5m late-round model**.
- z = 0.926 on 187 out-of-sample rounds. p̂ = 0.4866 vs c̄ = 0.4529 (edge 3.37 points). Pass bar is z > 3.
- Proving it takes **1,964 rounds**, about 6.8 days at 288 rounds a day.
- Taker fees above about 1.7¢ per contract kill it (EV zero or negative).
- Verdict: FAIL, not proven. Keep logging.

## Gate: fixed-n, locked

- n_target = ⌈9c(1−c)/EDGE²⌉ with EDGE = 0.03 preregistered (2,356 at c = 0.62).
- PASS needs z > 3 **and** n ≥ max(200, n_target), judged **once** at the horizon. It can't reopen.
- Below the horizon the only labels are POSITIVE, KEEP LOGGING or INCOMPLETE.
- Computing n from p̂ is the peeking bug; it collapses into plain z > 3.
- For the shadow bot, the horizon uses the candidate edge of 337 bps, giving n_target = 1,964 resolved would-buys.

## Collector hardening: patch built

- The stress test found 42 bugs that failed open across 12 components. 15 were in the collector and its verify.py.
- 11 of those 15 had already been fixed earlier the same day by a prior fix pass. Those fixes are kept.
- The patch adds the rest: future trade times, crossed book (bid > ask), out-of-range and zero prices, backwards timestamps, plus extra fail-closed checks.
- Truncated or rewritten logs are caught only when a row-count / head-hash anchor is supplied (CH-COL-11, CH-COL-12).
- Tests: **29/29 pass** on the patched files.
- The other 27 bugs are in other components; all pass on re-run except 3 that need an external anchor.

## Other components

| Item | Status |
|---|---|
| Shadow-mode execution bot (BTC 5m, no live orders) | Built; code, tests and README in `exec-bot/` (49/49 tests pass). No live order path exists: `live_order_stub.place_order()` raises. |
| Monte Carlo bankroll simulator | Done; `monte-carlo/` (sim.py, test_sim.py 3/3 pass, results.md). Paper only. |
| Assessment of local-model research | In progress. If it beats the BTC 5m candidate, it replaces it. |

## Pending

- Pending: TWAP data column, longer shadow run.

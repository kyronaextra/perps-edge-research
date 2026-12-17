# Collector / verify.py hardening

Date: 2026-12-16 (PT).

## Source versions
- Originals: the collector and verify.py as they stood before the stress test.
- A prior fix pass on 2026-12-16 had already fixed 11 of the 15 collector bugs. patched/ starts from those files and keeps all of their fixes, then adds the fixes below.
- hardening.patch is the diff from the originals to patched/. If applying it to files that already contain the prior fixes, diff patched/ against those files first.

## Bug ID -> fix -> test
| bug ID | component | fix | test |
|---|---|---|---|
| COL-P08 | collector.py | prior fix: `to_price_micro`: price <= 0 refused, error row | test_COL_P08_negative_price |
| COL-P09 | collector.py | prior fix: `to_price_micro`: zero refused | test_COL_P09_zero_price |
| COL-P10 | collector.py | prior fix: `to_micro`: abs > 1e12 refused | test_COL_P10_absurd_magnitude_1e400 |
| COL-P11 | collector.py | prior fix: `to_price_micro`: price > $10M refused | test_COL_P11_absurd_finite_price |
| COL-P15 | collector.py | NEW `sanity_check`: exch/book time more than 5 min ahead of recv_ms (or the wall clock if recv_ms is not a real epoch) raises, so an error row is recorded | test_COL_P15_future_exchange_time_2099 |
| COL-P19 | collector.py | NEW `check_book` in p_coinbase_ticker + `sanity_check`: bid > ask raises (ERR_CROSSED_BOOK) | test_COL_P19_crossed_book_bid_gt_ask |
| CH-COL-09 | verify.py | prior fix: 0 rows -> ERR_EMPTY_EVIDENCE, exit 1 | test_CH_COL_09_empty_rows_file |
| CH-COL-13 | verify.py | prior fix: blank line inside file -> ERR_NONCANONICAL | test_CH_COL_13_blank_line_mid_file |
| CH-COL-18 | verify.py | prior fix: `type_problems`: any float refused | test_CH_COL_18_float_price_micro |
| CH-COL-19 | verify.py | prior fix: `type_problems`: NaN is a float, refused | test_CH_COL_19_nan_price_micro |
| CH-COL-20 | verify.py | prior fix: `type_problems`: bool under *_micro refused | test_CH_COL_20_bool_price_micro |
| CH-COL-21 | verify.py | prior fix: `type_problems`: negative *_micro refused | test_CH_COL_21_negative_price_micro |
| CH-COL-22 | verify.py | prior fix: seq must be `type is int` | test_CH_COL_22_float_seq |
| CH-COL-11 | verify.py | PARTIAL. Tail truncation is invisible to an unanchored chain (known limitation). NEW optional anchor: `anchor.json` {rows, head} in the data dir, or `--expect-rows N --expect-head HASH`. With an anchor it fails with ERR_ANCHOR_MISMATCH. Without one the behaviour is unchanged, so the stress case still verifies OK | test_CH_COL_11_tail_truncation_with_anchor |
| CH-COL-12 | verify.py | PARTIAL. Same as CH-COL-11: a full rewrite is caught only when an anchor is supplied | test_CH_COL_12_full_rewrite_with_anchor |

Extra fail-closed checks added by this hardening (not report bug IDs):
| id | fix | test |
|---|---|---|
| X01/X02 | collector: gamma outcomePrices outside [0,1] refused | test_X01_gamma_outcome_price_above_1, test_X02_gamma_negative_outcome_price |
| X03 | collector: CLOB book price > 1 refused | test_X03_clob_book_price_above_1 |
| X04 | verify: zero spot price_micro refused even when re-chained | test_X04_verify_zero_price_micro_rechained |
| X05 | verify: crossed book in a stored row refused | test_X05_verify_crossed_book_rechained |
| X06 | verify: future venue_ts_ms refused | test_X06_verify_future_venue_ts_rechained |
| X07 | verify: venue event time going backwards for the same source and boot refused (ERR_NON_MONOTONIC); mono_recv_ns going backwards within a boot_id refused | test_X07_verify_non_monotonic_venue_event_time |
| X08 | verify: duplicate row/seq refused (already refused before) | test_X08_verify_duplicate_row_rechained_same_seq |
| X09 | verify: broken prev_hash refused (already refused before) | test_X09_verify_broken_chain_prev_hash |
| X10 | verify: a matching anchor still verifies OK | test_X10_verify_anchor_matching_passes |

Controls: test_CTRL_* (valid ticker, valid book, gamma 0.62/0.38, clean chain). All pass on original and patched.

## Results
- originals: 29 tests, 22 FAIL, 7 ok (4 controls + X08 + X09 + X10).
- after the prior fix pass: 29 tests, 11 FAIL (COL-P15, COL-P19, X01-X07, CH-COL-11, CH-COL-12).
- patched/: 29 tests, OK.
- collector's own unit tests: 44/44 OK on originals and on patched.

Run: python3 -B tests/test_hardening.py <dir with collector.py and verify.py>. Stdlib only, no network.

## Scope note: the other 27 of the 42
The stress test's 42 FAILs span 12 components. Only 15 are collector.py / collector verify.py, and those are the ones handled here.
The other 27 are in other components (the gate, case files, sizing, publish checks, manifest verification and the builder registry).
On re-run all of them pass except REG-03, REG-04 and CF-VER-09a, which are known limitations that need an external anchor.

## Publication note
Internal file paths, agent names and hash pins were removed for publication. The frozen hash pins in patched/collector.py are replaced with zero placeholders, and the default shared-definitions folder is ./shared next to the collector.

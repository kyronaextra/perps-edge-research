# Findings: Polymarket BTC 5-Minute Late-Round Model (Dec 16, 2026)

No proven edge exists. The best candidate, the BTC 5m late-round model, scores z = 0.93 against a pass bar of z > 3. Keep logging.

Sources: edge-search notes from the model author, the model files, the stress-test report, and the fixed-n verdict gate specification.

## Bottom line

No proven edge exists. No candidate clears z > 3 out of sample. Keep logging.

## Best candidate: BTC 5m late-round model

| Measure | Value |
|---|---:|
| Out-of-sample rounds (n) | 187 |
| Win rate (p̂) | 0.4866 |
| Average cost (c̄) | 0.4529 |
| Edge (p̂ − c̄) | 3.37 points |
| z | 0.926 |
| Pass bar | z > 3 |
| Verdict | FAIL, not proven |
| Chance the edge is real | 15–20% (model author's estimate) |
| Rounds needed to prove a 3.37-point edge | 1,964 |
| Time at 288 rounds a day | about 6.8 days |

$$
z = \frac{\hat{p} - \bar{c}}{\sqrt{\frac{\bar{c}(1 - \bar{c})}{n}}} = \frac{0.4866 - 0.4529}{\sqrt{\frac{0.4529 \times 0.5471}{187}}} = 0.926
$$

$$
n \approx \frac{9c(1 - c)}{(p - c)^2} = \frac{9 \times 0.4529 \times 0.5471}{0.0337^2} = 1{,}963.6 \rightarrow 1{,}964 \text{ rounds}
$$

z and n were recomputed for this write-up.

## Catches

- Taker fees aren't modeled. Above about 1.7¢ per contract, the EV is zero or negative.
- The model needs odds less than 20 seconds old, so a per-trade human approval is too slow. Any live use would need a pre-authorized session with a fixed cap and time limit.
- The SMA50 trend filter says hold cash.
- The mean-reversion signal was luck.

## Resolution rule

Polymarket BTC Up/Down resolves on the Chainlink BTC/USD 60s TWAP. A tie goes Up. It is not spot. Coinbase is only a proxy until a Chainlink TWAP column is added.

## The gate: fixed-n, locked

$$
n_{\text{target}} = \frac{9c(1 - c)}{0.03^2} = 2{,}356 \text{ at } c = 0.62
$$

- The edge is preregistered at 0.03, which sets n_target.
- PASS needs z > 3 AND n ≥ max(200, n_target), judged once at the horizon. It can't reopen.
- Below the horizon the only labels are POSITIVE, KEEP LOGGING or INCOMPLETE.
- Computing n from p̂ is the peeking bug: it collapses into plain z > 3.

| Case | Result | Fixed-n label | Note |
|---|---|---|---|
| 25/27 wins, c̄ = 0.62 | z = 3.275 | POSITIVE, KEEP LOGGING | the old gate said PASS |
| 24/27 wins, c̄ = 0.62 | z = 2.879 | INCOMPLETE | below z > 3 |
| n = 2,356, p̂ = 0.65 | z = 3.000 | at the bar | PASS needs z > 3, strict |
| c = 0.62, EDGE = 0.03 | n_target = 2,356 | horizon | integer bps gives the same |

## Sizing

$$
f = \frac{1}{4} \cdot \frac{p - c}{1 - c} = \frac{1}{4} \cdot \frac{0.4866 - 0.4529}{1 - 0.4529} = 1.54\%
$$

Quarter-Kelly is capped at 5%. For the candidate, the formula gives 1.54% of the cap. The model author's plan is 0.75% of the cap per trade, quarter-Kelly on a halved edge; the halved-edge value recomputes to 0.77%.

## Infrastructure issue

A stress test ran 530 attacks and controls: 42 failed open. The collector's hash-chain verifier passes an empty file, and the collector records negative, zero and absurd prices as healthy rows. The fix patch is in [collector-hardening/](collector-hardening/).

## Status

| Item | Status |
|---|---|
| Assessment of the local-model research | In progress |
| Shadow-mode execution bot (no live orders) | Built, 49/49 tests pass; see [exec-bot/](exec-bot/) |
| Collector fix patch | Built, 29/29 tests pass; see [collector-hardening/](collector-hardening/) |
| Monte Carlo bankroll simulator | Built, 3/3 tests pass; see [monte-carlo/](monte-carlo/) |

Pending: TWAP data column, longer shadow run.

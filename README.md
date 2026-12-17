# Polymarket BTC 5-Minute Up/Down: Late-Round Edge Research

Author: Kyleigh May Peterson

Research notes and code for testing whether a late-round model on Polymarket's **BTC Up/Down 5-minute** markets has a tradable edge. Everything here is paper / shadow research. No live orders are placed by any code in this repository.

## What was tested

A late-round model for the Polymarket BTC 5-minute Up/Down market. Each round lasts 5 minutes (288 rounds a day). Near the end of a round (4, 3, 2 and 1 minutes before close) the model estimates the probability that the round resolves **Up**, using recent Coinbase BTC-USD 1-minute candles, and compares that probability with the price of buying the outcome on the Polymarket order book.

The edge of a trade is

$$
\text{edge} = p - c, \qquad c = \text{ask} + \text{slippage} + \text{fee}
$$

where $p$ is the model's win probability and $c$ is the all-in cost per contract.

## Bottom line

**No proven edge.**

| Measure | Value |
|---|---:|
| Out-of-sample rounds $n$ | 187 |
| Win rate $\hat{p}$ | 0.4866 |
| Average all-in cost $\bar{c}$ | 0.4529 |
| Edge $\hat{p} - \bar{c}$ | 3.37 points |
| $z$ | 0.926 |
| Pass bar | $z > 3$ |
| Verdict | not proven |
| Rounds needed to prove a 3.37-point edge | about 1,964 (about 6.8 days) |

$$
z = \frac{\hat{p} - \bar{c}}{\sqrt{\dfrac{\bar{c}(1 - \bar{c})}{n}}}
  = \frac{0.4866 - 0.4529}{\sqrt{\dfrac{0.4529 \times 0.5471}{187}}} = 0.926
$$

$$
n \approx \frac{9\,c(1 - c)}{(p - c)^2}
  = \frac{9 \times 0.4529 \times 0.5471}{0.0337^2} = 1{,}963.6 \;\rightarrow\; 1{,}964 \text{ rounds}
$$

The observed edge is small and far from significant. Taker fees above about **1.7¢ per contract** push the expected value to zero or below. The model also needs order-book prices less than 20 seconds old, so execution speed matters.

## Method: the fixed-n verdict gate

The target edge is preregistered at $\text{EDGE} = 0.03$. That fixes the sample size before any data is judged:

$$
n_{\text{target}} = \left\lceil \frac{9\,c(1 - c)}{\text{EDGE}^2} \right\rceil
$$

For example $n_{\text{target}} = 2{,}356$ at $c = 0.62$.

- **PASS** requires $z > 3$ **and** $n \ge \max(200,\, n_{\text{target}})$, judged **once**, at the horizon (the first $n_{\text{target}}$ rounds). The verdict cannot be reopened later.
- Before the horizon, the only labels are **POSITIVE, KEEP LOGGING** or **INCOMPLETE**. A high $z$ on a small sample is not a pass.
- Invalid inputs (for example booleans where integers are expected) give **HARD_FAIL**.

**Why computing $n$ from $\hat{p}$ is a peeking bug.** If the required sample size is recomputed from the observed win rate, $n_{\text{needed}} = 9\hat{c}(1-\hat{c})/(\hat{p}-\hat{c})^2$, then the condition $n \ge n_{\text{needed}}$ is algebraically the same as $z \ge 3$. Checking that condition repeatedly as data arrives means the test stops at the first moment the data happens to look good, which inflates the false-pass rate. Fixing $n$ in advance from a preregistered edge removes that.

| Case | $z$ | Fixed-n label |
|---|---:|---|
| 25/27 wins, $\bar{c} = 0.62$ | 3.275 | POSITIVE, KEEP LOGGING |
| 24/27 wins, $\bar{c} = 0.62$ | 2.879 | INCOMPLETE |
| $n = 2{,}356$, $\hat{p} = 0.65$ | 3.000 | at the bar (PASS needs $z > 3$, strict) |

## Resolution rule

Polymarket BTC Up/Down rounds resolve on the **Chainlink BTC/USD 60-second TWAP** data stream. **Up** wins if the TWAP at the end of the round is greater than or equal to the TWAP at the start, so ties go Up. This is not a spot price; Coinbase spot is only a proxy.

## Contents

| Path | What |
|---|---|
| [FINDINGS.md](FINDINGS.md) | Full findings: candidate numbers, catches, gate, sizing, infrastructure checks |
| [STATUS.md](STATUS.md) | Where the work stands |
| [monte-carlo/](monte-carlo/) | Bankroll simulator (`sim.py`, `test_sim.py`, `results.md`) |
| [collector-hardening/](collector-hardening/) | Fail-closed fixes for the market-data collector and its hash-chain verifier, with tests and a patch |
| [exec-bot/](exec-bot/) | Shadow-mode bot: logs would-buy decisions against the live order book. The live order function is a stub that always raises |

## Status

Paper / shadow only. No edge is proven. Pending: TWAP data column, longer shadow run.

## License

MIT. See [LICENSE](LICENSE).

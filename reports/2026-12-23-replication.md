# BTC 5-minute edge: replication and limits

## Verdict

**No proven edge in the previously reported sample. Fixed-horizon verdict remains incomplete.**

The committed findings report 187 held-out would-buys, hit rate 0.4866,
average cost 0.4529, and z = 0.926 against a threshold above 3.
The reported difference is 3.37 percentage points. The existing sample is
below the preregistered horizon. This is an inconclusive result, not proof
that the true edge is zero.

## What was rerun

On 2026-12-23, `monte-carlo/sim.py` completed 10,000 paths per scenario
and sizing for 7- and 30-day horizons, seed 20261216, starting at $100.
The [full output](monte-carlo-2026-12-23.md) includes null, candidate,
half-edge and fee scenarios with flat and quarter-Kelly sizing.

The simulator draws Bernoulli outcomes from assumed probabilities. The
candidate scenario uses p = 0.4866 and c = 0.4529. Its results are
conditional projections. They do not add observations or validate a
market edge. The null scenario has no positive arithmetic edge.

## Why the real-data gate remains open

The repository contains the aggregate findings and model tables, but no
complete raw chronological quote/outcome dataset sufficient to evaluate
the preregistered first 1,964 would-buys. The recorded source notes also
identify Coinbase as a proxy for the Chainlink 60-second TWAP resolution.
Historical midpoint or last-trade prices cannot establish executable asks
and contemporaneous fees. A new real-data pass requires those records,
timestamps, market IDs, resolution values and the frozen selection rule.

The original 187-round aggregate was checked with the documented formula:
(0.4866 - 0.4529) / sqrt(0.4529 * 0.5471 / 187) = 0.9258.
The planning expression gives ceil(1963.5942) = 1964.
This calculation uses rounded published inputs and is not an independent
reconstruction of the underlying trades.

## Methodological caveats

The gate's row implementation derives the horizon from the observed cost
average over all supplied rows. That can move the horizon as data arrives.
For a truly fixed design, preregister the cost assumption and horizon
before collection, freeze the first eligible rows, and retain an immutable
verdict. Also assess serial dependence, multiple candidate selection,
fees, slippage and executable liquidity. A z threshold alone does not
resolve these issues.

## Reproduce

```sh
python3 monte-carlo/test_sim.py
python3 monte-carlo/sim.py --paths 10000 --seed 20261216 --out /tmp/monte-carlo.md
```

No orders were submitted. No live trading or profitability claim follows
from this simulation.

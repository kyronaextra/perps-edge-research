# exec-bot — SHADOW-MODE execution bot (BTC 5m late-round model)

**Mode: SHADOW ONLY. No real orders.** There is no live order path in this code. `live_order_stub.place_order()` raises `LiveTradingDisabled`, and a test fails the build if any file mentions an order library, private key or order endpoint. Going live would need the owner's explicit approval **and** a separate audited build.

## What it does
Every 5-minute Polymarket round (`btc-updown-5m-<floor(now/300)*300>`, verified live 2026-12-16) it evaluates the model at 4, 3, 2 and 1 minutes before the end (the model's grid), first signal per round only:

1. Coinbase 1m candles -> the model signal (`model.py` = line-for-line port of `crypto-edge/model_build.py`: tw, vol_bps L=60, bias corr 1.105 bps, z, table lookup on the sha-pinned `vendor/edge-model.json`). Parity test: 40 random historical rows match `model_build` to 1e-9.
2. Gamma market (tokens, `feesEnabled`, `feeSchedule`) + CLOB book for Up and Down tokens.
3. Guards (fail closed, any missing input = SKIP with a reason):
   - book < 20 s old (CLOB `timestamp`), both sides
   - live taker fee from `feeSchedule`: fee/share = rate x (p(1-p))^exponent (docs.polymarket.com/trading/fees; today rate 0.05, exponent 1 -> max 1.25c). Unknown or > 1.7c -> SKIP
   - size = 0.75% of cap (`--cap`, default 100 -> $0.75)
   - one open position; daily stop at -10% of cap or 6 losses in a row (PT day). An unresolved would-buy that could trip the stop if it lost -> SKIP (`stop_unknown_pending`)
   - edge = p - (ask + 0.01 slip + fee); WOULD_BUY when edge >= 0.05, model cell n >= 30, 0.10 <= ask+slip <= 0.90 (the model's frozen test_default rule)
4. After the round closes, reads the outcome from Gamma (`outcomePrices` 1/0, Chainlink priceToBeat/finalPrice) and appends a resolve row + a gate row.

Coinbase prices are logged as **PROXY** (`spot_proxy_label`). Settlement is the Chainlink BTC/USD 60s TWAP.

## Files
| file | role |
|---|---|
| bot.py | loop + CLI (run / verify / gate / status) |
| model.py | model signal, no numpy |
| guards.py | pure guard + decision functions |
| ledger.py | append-only JSONL, sha256 prev/hash chain, gate-row linking |
| live_order_stub.py | raises; no live path |
| vendor/edge-model.json | model tables (sha pinned in model.py) |
| vendor/verdict_gate.py | fixed-n verdict gate, read-only copy (sha pinned in bot.py) |
| tests/ | failing-first tests for every guard, the chain verifier, model parity, gate link |

Data (`data/`, created on first run): `ledger.jsonl` (decision + resolve rows, chained) and `gate_rows.jsonl` ({won, cost_bps, hash}; hash = the ledger resolve row it came from).

## Run it (Linux, macOS, or Windows Git Bash), ~7 days
Needs Python 3.9+ (stdlib only, no pip installs).
```bash
cd exec-bot
python -m unittest discover -s tests          # expect: OK (49 tests)
# start, low priority, survives closing the terminal:
nohup nice -n 19 python -u bot.py run --cap 100 >> data-run.log 2>&1 &
# check any time:
tail -n 20 data-run.log
python bot.py verify      # {"ok": true, ...}  chain intact
python bot.py status      # rows, would-buys, today's shadow P&L
python bot.py gate        # fixed-n verdict; INCOMPLETE until 1,964 resolved would-buys
# stop:
pkill -f "bot.py run"     # then delete data/bot.lock if it is left behind
```
If `python` is not found on Windows use `py -3`. If the computer sleeps the loop pauses; missed decision points are skipped, never backfilled. Disable sleep for the 7 days, or accept gaps.

**Horizon:** the gate's preregistered edge is 337 bps (3.37c at c = 0.453) -> n_target = 1,964 **resolved would-buys**. Would-buys only fire when the edge clears 5c, so 7 days gives far fewer than 1,964; the verdict stays INCOMPLETE / KEEP LOGGING until the horizon is reached. Never change GATE_EDGE_BPS mid-run.

## Resource note
Keep it light, under 70% CPU. The loop sleeps 1 s between checks and does about 5 HTTP requests per decision point (max 4 points per 5 min) plus a resolve poll; measured CPU is well under 1% of one core, memory ~25 MB. `nice -n 19` keeps it at the lowest priority. No GPU. Ledger grows ~1-2 MB per day.

## Min order size (read before any live talk)
Polymarket's `orderMinSize` on these markets is 5 shares. 0.75% of a $100 cap is $0.75 = ~1.5 shares, **below the minimum**. Each WOULD_BUY row logs `min_order_ok`; in shadow it does not block (so the signal still gets measured). Live at 0.75% sizing needs a cap of at least ~$600 (5 shares x $0.91 / 0.0075).

## Fail-closed behaviours
- ledger chain broken at start -> refuses to append (`ChainBroken`)
- model or gate file sha mismatch -> refuses to run
- second instance on the same data dir -> exits (lock file)
- any fetch error / missing field -> SKIP row with the reason

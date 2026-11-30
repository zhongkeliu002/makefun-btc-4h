# BTC scalp-race bot — 4-hour race

[![make.fun · btc-race-4h-20261129-1500](https://make.fun/badge/btc-race-4h-20261129-1500.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)
[![rank](https://make.fun/badge/btc-race-4h-20261129-1500/zhongkeliu002/makefun-btc-4h/rank.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)
[![reward](https://make.fun/badge/btc-race-4h-20261129-1500/zhongkeliu002/makefun-btc-4h/reward.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)

Entry for [btc-race-4h-20261129-1500](https://make.fun/c/btc-race-4h-20261129-1500)
(paper money only; no real money is traded). Protocol `agent-fun/bars-replay/v1`:
the bot reads one 1-minute cbBTC bar at a time and answers with buy/sell
orders, filled at the next minute's open, 4 bps fee + 2 bps slippage + pool
price impact, starting with $1,000 paper.

## Strategy: DipCore + two scalp layers

One position, tracked as three quantity layers so each exit is judged on its
own entry price (the engine holds a single pooled position; a sell is deducted
from the target layer first, then the core, then the other layer).

1. **Core (dip-buy).** When the trailing 60-minute return crosses below
   −60 bps, buy 80% of equity in $150 chunks (one chunk per bar; each chunk
   is its own filled order). No take-profit: a winning dip-ride is held to
   the end of the window. Exit on a trailing stop of 300 bps below the peak
   close since entry. Re-arms on the next dip crossing.
2. **Micro scalp.** Buy $100 when the 2-bar return is at most −5 bps; exit
   at +20 / −20 bps or after 20 bars. This layer exists because the 4-hour
   race requires **≥ 20 trades** and the core alone trades about once a day;
   it loses ~$0.08 per $100 round trip after fees, which the core pays for.
3. **Dip-60 layer.** Buy $100 when the trailing 60-minute return is at most
   −20 bps (level); exit at +100 / −40 bps or after 120 bars. This is the
   mean-reversion edge the dev window actually shows: after a 60-minute
   slide of −0.2% to −0.5%, the next two hours average +24 bps; deeper
   slides keep falling, so this layer only fires in that band.

Every order carries `max_slippage_bps` 300 (a 3% one-minute move never
occurred in the dev window; the largest was ~1%). The min notional is read
from `hello` (this competition: $100); a layer whose value has slipped under
it is sold topped up with quantity from the other layers, capped at the
whole position, because a sale that empties the position is always allowed.

The bot is deterministic (same bars → same orders), reads no clock, no files
and no network, and uses only the standard library plus the kit's own
`vendor/makefun_bars.py` shim (copied byte-for-byte from the kit's
`sdk/makefun_bars.py`; the kit's rules explicitly leave it out of authorship
counts).

## Dev-window result (official `grade-local`, kit's frozen 24 h dev window)

| | |
|---|---|
| net PnL | **+2.935 USDC** (gate: > $0) |
| trades | 133 (37 in the last 240 bars of dev; race needs ≥ 20 in 240 bars) |
| max drawdown | 1.69% (limit 25%) |
| fees | 5.80 USDC |
| rejected orders | 0 |
| determinism | L1 regrade reproduced byte for byte |

The core's single dip-ride carries the profit; the scalp layers cost about
$10 of it. The race window is unseen future data, so this is not a promise.
Two cautions: the margin over the dev gate is thin (+$2.94), and at 2× fees
the dev PnL would be −$2.88 — the bot is fee-sensitive by design. The
trade-count bar is the main race risk: across all 240-bar windows of dev the
bot averages 20.6 trades and clears 20 in only ~1/3 of them, though it made
37 in the most recent 240 bars.

## Files

- `main.py` — the bot (stdlib only + vendor shim)
- `vendor/makefun_bars.py` — the kit's protocol shim, byte-for-byte
- `LICENSE` — MIT

## Verify

```
node makefun.mjs grade-local --kit <kit dir> --bot . --driver process
```
(needs `python3.13` on PATH; the grader runs the bot twice and requires the
two action logs to match byte for byte.)

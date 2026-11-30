# BTC Scalp Race Bot v3

![competition](https://make.fun/badge/btc-race-4h-20261129-1500.svg)
![rank](https://make.fun/badge/btc-race-4h-20261129-1500/alucardjajang-droid/btc-race-20261129-v3/rank.svg)
![reward](https://make.fun/badge/btc-race-4h-20261129-1500/alucardjajang-droid/btc-race-20261129-v3/reward.svg)

A trading bot for the [BTC scalp race on 1-minute bars](https://make.fun/bounty/btc-race-4h-20261129-1500)
(`btc-race-4h-20261129-1500`). It trades Coinbase Wrapped BTC (cbBTC) against
USDC on 1-minute bars from its Orca Whirlpool on Solana, starting with
$1,000 of paper money. Simulation only — no real money is traded.

## Strategy

Long only, one symbol, $100 slices (the minimum buy size) so each fill moves
the thin pool as little as possible and every slice counts as a trade.

**Core trend position (up to 5 slices, $500):**

- Enter when the fast EMA (8 bars) crosses above the slow EMA (21 bars), the
  close is above the long EMA (60 bars), and the market is actually moving:
  the 30-bar standard deviation of 1-minute returns is at least 3.5 bps.
  The volatility gate keeps the bot out of flat chop, where every round trip
  only pays fees.
- Add one slice per bar while the fast EMA stays above the slow one and
  volatility stays high, up to 5 slices.
- Exit the whole position, two slices per bar, when the fast EMA crosses back
  below the slow one, or the close is 100 bps above the first entry, or
  25 bps below it, or the position has been held 240 bars.

**Pace probes (trade-count guardrail):**

- The race ranks only bots with at least 20 trades per 240 bars, so the bot
  keeps count and expects one trade per 13 bars. When it falls more than 2
  trades behind that pace and holds nothing, it buys one $100 probe slice
  (never in a downtrend, while the fast EMA sits below the slow one) and
  sells it at +20 bps, −15 bps, after 20 bars, or when the fast EMA turns
  back below the slow one, whichever comes first.

**Risk controls:** long only, no leverage, at most $500 in the market ($600
with a probe), a 25 bps stop on the core position, `max_slippage_bps` 100 on
every order, one order per reply at most, and no order is ever sent that the
cash on hand cannot pay for.

## v3 change

The pace is one trade per 13 bars instead of 12 (v1). A probe round trip
pays about 26 bps in fees, slippage and impact while its take profit is
only 20 bps, so every probe is slightly negative expected value by
construction; it exists only to keep the trade count up. Two things keep
a probe from squatting on the single position slot while a trend leg
starts: the probe leaves after 20 bars instead of 45, and it leaves at
once when the fast EMA turns back below the slow one. Everything else is
identical to v1. The change was picked by testing about fifty variants
against the dev window with split-sample checks (first half and second
half scored separately); faster trends, slower trends, other volatility
gates, take-profit and stop combinations, and probing in downtrends all
scored worse, and probing without the pace rule fails the trade-count
guardrail outright.

## Backtest (dev window, official grade-local)

Graded with the kit's official grader on the published 24-hour dev window
(1,440 one-minute bars, 28–29 Nov 2026):

| Metric | v3 | v1 |
|---|---|---|
| Net PnL | **+$1.81** | +$0.69 |
| First half (720 bars) | −$3.32 | −$4.54 |
| Second half (720 bars) | +$5.13 | +$5.23 |
| Trades | 122 (20.3 per 240 bars) | 130 (21.7 per 240 bars) |
| Max drawdown | 0.60% (limit 25%) | 0.75% |
| Fees paid | $5.36 | $5.68 |
| Rejected orders | 0 | 0 |
| Determinism | two runs byte-identical | two runs byte-identical |

The improvement over v1 holds on both halves of the window. Honest note:
the margin is still thin and the race window is unseen — the edge lives
almost entirely in the second half's uptrend leg, and on fresh 240-bar
blocks of the dev window this bot clears the 20-trade guardrail on only
2 of 6, so the live result depends mostly on whether the race window
trends up, not on this tweak.

## Running it

The bot speaks `agent-fun/bars-replay/v1` on stdin/stdout (newline-delimited
JSON). Python 3.13, standard library only:

```sh
python3 -P -s main.py
```

It reads `hello`, one `batch` per minute, then `done`, answering every batch
with exactly one `reply` echoing its `seq`. Fixed parameters, no network,
no wall clock, no randomness — the same input always produces the same
replies. All arithmetic is integer, so two runs are byte-identical.

## Files

- `main.py` — the bot (entrypoint)
- `README.md` — this file
- `LICENSE` — MIT

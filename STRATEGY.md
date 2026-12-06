# STRATEGY.md — how this bot decides

## The problem, as the data presents it

The bot trades ETH, SOL and RAY quoted in BTC on 15-minute candles, starting
from 1 BTC, 0.3% fee per trade, every trade at least 20% of total holdings,
and the score is `final BTC × (1 − worst drawdown)`. On the practice window
(1–4 Dec 2026) all three assets rose 7–10% against BTC, but the path was
noisy: 49–53% of candles closed up, per-candle standard deviation 0.31–0.46%,
and lag-1 return autocorrelation slightly negative (−0.16 to +0.08). The
momentum baseline, which buys 20% on every up candle and sells everything on
every down candle, makes 440 trades and scores **0.621** — the whipsaw plus
the 0.6% round-trip fee destroys it even in a rising market. The lesson:
**at this timescale, direction per candle is noise; only the slow regime is
signal, and the drawdown term punishes every false exit.**

## The strategy: slow-regime trade, wide exits

Per asset, independently, with its own price history:

**Entry** (needs at least 8 closes of history, no entries in the last 8 steps
of the 288-step window, 24-step cooldown after an exit):

1. Close above the 48-period EMA (12 hours) — the asset is in an uptrend
   regime.
2. 12-period EMA above the 48-period EMA — trend alignment, not a single
   candle's spike.
3. Close above the close 8 periods ago — 2-hour momentum is positive.

When all three hold, the bot buys **20% of total holdings** (first tranche),
then a second **20%** only after the price confirms by rising 1% above the
(first) fill price while still above the trend EMA. Buys are capped by the
BTC actually free, so a buy the replay would reject for insufficient BTC is
never sent; the minimum trade size of 20% is always respected.

**Exit** — sell 100% of the position on the first of:

1. **Stop-loss:** close 5% below the (volume-weighted) entry price.
2. **Trailing stop:** close 5% below the highest close since entry.
3. **Trend break:** close 2% below the 48-period EMA.

The exits are deliberately wide. In the practice window the assets' own
pullbacks reached 1.8% (ETH), 3.6% (SOL) and 4.7% (RAY) while still rising
overall; a 3% stop fires on that noise, pays the round-trip fee and misses the
recovery. The 5% stops never fired in the practice window — they are disaster
insurance for the final window, not a profit mechanism. The 2% trend-break
exit is the earlier warning: a close that far below the 12-hour EMA means the
regime itself has turned.

**What the bot does not do:** no leverage, no shorting (the protocol has
none), no all-in sizing (at most ~40% of holdings per asset, ~80–90% invested
in total), no trading on high/low/volume (high/low are widened ratio
extremes, volume is always `"0"`), no entries in the final 2 hours (a late
buy would pay the round-trip fee for almost no time in the market).

## Internal bookkeeping

The bot keeps its own exact ledger in integer pBTC, using the same arithmetic
the replay uses (spend = floor(E × pct / 100), 0.3% fee, fills at the next
candle's open, sells capped at the position held). So it always knows its BTC
balance, each position's quantity and volume-weighted entry price, the peak
close since entry, and how much BTC is free for the next buy. Indicator math
(EMAs, returns) uses floats derived from the exact integer closes. Every
decision is a pure function of the lines seen so far — no randomness, no
clock, no network — so two runs on the same candles give identical decisions
(verified by the kit grader: the two runs reproduced).

## Practice-window results (official kit grader, `grade-local`)

| Entry | Score | Final BTC | Worst drawdown | Trades |
|---|---|---|---|---|
| This bot | **1.0567** | 1.0826 | 2.40% | 5 |
| Hold | 1.0000 | 1.0000 | 0.00% | 0 (no prize: needs ≥ 1 trade) |
| Momentum baseline | 0.6209 | 0.7880 | 21.20% | 440 |

The bot's 5 trades: ETH 20% (step 10), SOL 20% (step 11), RAY 20% (step 48)
+ 20% confirmation (step 71), ETH confirmation 20% (step 230). No exit ever
fired — in this window the strategy is effectively a staged, trend-filtered
buy-and-hold, which is exactly what the score rewards when the regime is up.

## Robustness checks (why these parameters, not tighter ones)

Parameters were chosen on the practice window and then checked, not tuned, on
three stress views:

- **Split halves** (first/second 36 h): 0.983 / 1.035 — the first half was
  flat, so the bot paid entry fees and gave back ~2%; the second half
  captured the rise.
- **Time-reversed window** (a synthetic steady down market): 0.92 with the
  staged entry + trend-break exit, vs 0.88 for a plain 30% buy-and-hold with
  a 5% stop. The stops and the staging are what limit the damage when the
  regime turns down.
- **Block bootstrap** (40 resampled 3-day windows from 6-hour blocks of joint
  returns): mean score 1.04, 10th percentile 0.96, 62% of windows above 1.0.
  The bootstrap inherits the practice window's positive drift, so it is an
  upside check only; the reversed window is the downside check.

Variants that were tried and rejected, with reasons:

- **EMA-crossover entries/exits (fast 8 / slow 24):** score 0.95 — the
  crossover fires on noise and the exits churn.
- **Exiting whenever price dips below the 48-EMA:** score 0.94, 40 trades —
  the same whipsaw problem, just slower.
- **3% stop / 3% trailing stop:** score 1.02 on the practice window, 0.91 on
  the reversed window — the tighter stop fires on normal pullbacks and costs
  more in the up market than it saves in the down market.
- **Single 30% tranche instead of staged 20% + 20%:** practice score 1.053
  vs 1.057 staged, reversed 0.88 vs 0.91 — staging costs almost nothing
  when the trend is real and halves the exposure when it is a false start.

## Risks, stated plainly

- The final window (11–14 Dec) is unseen. If alts fall hard against BTC from
  the first step, the bot will still buy the first bounce that satisfies the
  entry filter and can lose up to roughly the 5% stop plus fees before it
  exits; the reversed-window test puts that outcome near 0.92.
- The entry filter uses a 48-period EMA seeded on only 8 closes at the
  earliest entry, so the first entries rest on a weak trend estimate; the
  stops are the backstop for that.
- The strategy is long-only by construction (the protocol allows no shorts),
  so in a down market the best it can do is sit in BTC after its stops fire.

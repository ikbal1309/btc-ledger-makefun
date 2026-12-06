# BTC Ledger bot — slow-trend regime trading of ETH, SOL and RAY vs BTC

[![make.fun](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4.svg)](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)
[![rank](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4/ikbal1309/btc-ledger-makefun/rank.svg)](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)
[![reward](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4/ikbal1309/btc-ledger-makefun/reward.svg)](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)

Entry for the [make.fun bounty "BTC Ledger: Trade 3 Assets, Keep the Most BTC"](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4) (total prize $50: 1st $30, 2nd $14, 3rd $6; entries close 11 Dec 2026 12:00 UTC; final window 11–14 Dec 2026).

The bot starts with 1 BTC of paper money and trades ETH, SOL and RAY against
BTC on 15-minute candles, paying a 0.3% fee per trade. It is scored on final
BTC × (1 − worst drawdown) over 288 steps. See [STRATEGY.md](STRATEGY.md) for
how it decides.

## Practice-window result (1–4 Dec 2026, official kit grader)

| | Score (BTC) | Final BTC | Worst drawdown | Trades |
|---|---|---|---|---|
| **This bot** | **1.0567** | **1.0826** | **2.40%** | 5 |
| Hold baseline | 1.0000 | 1.0000 | 0.00% | 0 (no prize) |
| Momentum baseline | 0.6209 | 0.7880 | 21.20% | 440 |

Verified with the kit's own grader (`grade-local`, two runs reproduced
identically, 0 rejected lines, compliant).

## How it works (one paragraph)

15-minute candles are mostly noise — about half close up, half down, with
slightly negative autocorrelation — so chasing every candle bleeds the fee.
The bot instead trades the slow regime: it buys an asset only while the asset
is above its 48-period (12-hour) EMA with its 12-period EMA above that and
2-hour momentum positive, in two 20% tranches (the second only after a +1%
confirmation), and it exits only on a real break — a 5% stop-loss, a 5%
trailing stop, or a close 2% below the 48-period EMA. Full detail, parameter
choices and robustness checks: [STRATEGY.md](STRATEGY.md).

## Run it

```sh
python3 main.py < candles.ndjson   # one JSON decision per line on stdout
```

Python 3.13, standard library only, no network, deterministic. It reads the
`agent-fun/btc-ledger/v1` line protocol on stdin and answers each candle with
exactly one of `{"action":"hold"}`, `{"action":"buy","pct":N}` or
`{"action":"sell","pct":N}`.

## Grade it locally

```sh
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot . --driver process
```

## License

MIT — see [LICENSE](LICENSE).

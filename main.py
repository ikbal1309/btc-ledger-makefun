"""BTC Ledger bot: slow-trend regime trading of ETH, SOL and RAY against BTC.

Strategy (see STRATEGY.md for the full write-up)
-------------------------------------------------
The 15-minute candles are noisy: about half close up, half down, and a single
candle's direction has slightly negative autocorrelation, so chasing every
candle (like the momentum baseline) bleeds the 0.3% fee on every whipsaw. This
bot instead treats the window as a slow regime trade:

* Entry, per asset, once the asset is in an uptrend: its close is above its
  48-period EMA (12 hours), its 12-period EMA is above that 48-period EMA
  (trend alignment), and its close is above the close 8 periods ago (2-hour
  momentum is positive). Entries are staged: 20% of total holdings first,
  then a second 20% only after the price has confirmed by rising 1% above the
  first fill while still above the trend EMA. No new entries in the last
  8 steps of the window.
* Exit, per asset, on any of three independent breaks: a 5% stop-loss from the
  (volume-weighted) entry, a 5% trailing stop from the highest close since
  entry, or a confirmed trend break (close 2% below the 48-period EMA).
  After an exit the asset cools down for 24 steps before it may re-enter.
* The score is final BTC times (1 - worst drawdown), so exits are deliberately
  wide: in the practice window the assets' own pullbacks reached ~5%, and a
  tighter stop fires on noise and pays the round-trip fee for nothing.

The bot keeps its own exact ledger (integer pBTC, the same arithmetic the
replay uses) so it always knows its BTC balance, its positions, its entry
prices and how much BTC is free for the next buy. Indicator math uses floats
derived from the exact integer closes; every decision is a pure function of
the lines seen so far, so two runs on the same candles agree exactly.

Protocol (agent-fun/btc-ledger/v1): one JSON line in per closed 15-minute
candle, quoted in pBTC per whole unit, in the order ETH, SOL, RAY; exactly one
JSON decision line out per line in, flushed before the next line is read.
"""

import json
import sys

STEP_MS = 15 * 60_000
PBTC = 10 ** 12
FEE_BPS = 30
BPS = 10_000

UNIVERSE = ("ETH", "SOL", "RAY")

# The window is 288 fifteen-minute steps in both the practice and the final
# phase (competition.yaml / RULES.txt); entries stop 8 steps before the end so
# a late buy is never left paying the round-trip fee for two hours of drift.
TOTAL_STEPS = 288
NO_ENTRY_LAST = 8

# Strategy parameters (chosen on the practice window, then checked for
# robustness on split halves, a time-reversed window and block-bootstrap
# resamples; see STRATEGY.md).
MIN_HISTORY = 8          # closes needed before the first decision
TREND_PERIOD = 48        # 12-hour EMA: the regime filter
ALIGN_PERIOD = 12        # 3-hour EMA: must sit above the trend EMA
MOMENTUM_LOOKBACK = 8    # 2-hour return must be positive to enter
FIRST_PCT = 20           # first tranche, % of total holdings
SECOND_PCT = 20          # confirming tranche, % of total holdings
CONFIRM_GAIN = 0.01      # second tranche needs +1% over the entry
STOP_LOSS = 0.05         # exit: 5% below the (averaged) entry
TRAILING_STOP = 0.05     # exit: 5% below the highest close since entry
TREND_BREAK = 0.02       # exit: close 2% below the 48-period EMA
COOLDOWN_STEPS = 24      # steps after an exit before re-entry

HOLD = '{"action":"hold"}\n'


def after_fee(x):
    return (x * (BPS - FEE_BPS)) // BPS


def value_pbtc(qty, price):
    """pBTC that qty (10^-12 units) is worth at price (pBTC per whole unit)."""
    return (qty * price) // PBTC


class AssetState:
    """One asset's price history, position and pending order."""

    def __init__(self):
        self.closes = []        # float closes in BTC, oldest first
        self.qty = 0            # units held, in 10^-12 units (int)
        self.entry = 0.0        # volume-weighted entry price, BTC (float)
        self.peak = 0.0         # highest close since entry, BTC (float)
        self.pending = None     # (side, t, amount): buy amount is pBTC spend,
                                # sell amount is qty in 10^-12 units
        self.last_exit_step = -10 ** 9
        self.tranches = 0       # 0 flat, 1 first tranche in, 2 fully in

    def ema(self, period):
        k = 2.0 / (period + 1)
        e = self.closes[0]
        for v in self.closes[1:]:
            e += k * (v - e)
        return e


class Bot:
    def __init__(self):
        self.btc = PBTC                    # pBTC balance (int)
        self.assets = {a: AssetState() for a in UNIVERSE}
        self.step_index = -1               # increments on each new close time
        self.seen_t = None

    # -- exact internal ledger -------------------------------------------
    def equity(self):
        e = self.btc
        for a, st in self.assets.items():
            if st.qty > 0:
                e += value_pbtc(st.qty, int(st.closes[-1] * PBTC))
        return e

    def free_btc(self):
        waiting = sum(st.pending[2] for st in self.assets.values()
                      if st.pending is not None and st.pending[0] == "buy")
        return self.btc - waiting

    def settle_pending(self, asset, t, open_pbtc):
        """A pending order for this asset fills at this candle's open when this
        is the very next step after it was decided; otherwise it was rejected
        (the asset had no candle at the next step) and nothing changes."""
        st = self.assets[asset]
        p = st.pending
        st.pending = None
        if p is None or t != p[1] + STEP_MS:
            return
        side, _pt, amount = p
        if side == "buy":
            qty = (after_fee(amount) * PBTC) // open_pbtc
            if qty == 0:
                return
            self.btc -= amount
            open_btc = open_pbtc / PBTC
            if st.qty == 0:
                st.entry = open_btc
                st.peak = open_btc
            else:
                st.entry = (st.entry * st.qty + open_btc * qty) / (st.qty + qty)
                st.peak = max(st.peak, open_btc)
            st.qty += qty
            st.tranches = 1 if st.tranches == 0 else 2
        else:
            qty = amount
            gross = value_pbtc(qty, open_pbtc)
            self.btc += after_fee(gross)
            st.qty -= qty
            if st.qty <= 0:
                st.qty = 0
                st.tranches = 0
                st.last_exit_step = self.step_index

    # -- decisions --------------------------------------------------------
    def buy(self, asset, pct):
        """Issue a buy of pct% of total holdings, capped by free BTC."""
        st = self.assets[asset]
        e = self.equity()
        max_pct = (self.free_btc() * 100) // e
        pct = min(pct, max_pct)
        if pct < 20:
            return None
        spend = (e * pct) // 100
        st.pending = ("buy", st.last_t, spend)
        return '{"action":"buy","pct":%d}' % pct

    def sell_all(self, asset):
        st = self.assets[asset]
        st.pending = ("sell", st.last_t, st.qty)
        return '{"action":"sell","pct":100}'

    def decide(self, asset, t, open_pbtc, close_pbtc):
        st = self.assets[asset]
        st.last_t = t
        self.settle_pending(asset, t, open_pbtc)
        close = close_pbtc / PBTC
        st.closes.append(close)
        if st.qty > 0:
            st.peak = max(st.peak, close)

        if len(st.closes) < MIN_HISTORY:
            return HOLD

        trend = st.ema(TREND_PERIOD)
        e = self.equity()

        if st.qty > 0:
            ret = close / st.entry - 1.0
            dd = close / st.peak - 1.0
            if ret <= -STOP_LOSS or dd <= -TRAILING_STOP or close < trend * (1.0 - TREND_BREAK):
                return self.sell_all(asset)
            if (st.tranches == 1 and close > st.entry * (1.0 + CONFIRM_GAIN)
                    and close > trend):
                out = self.buy(asset, SECOND_PCT)
                if out is not None:
                    return out
            return HOLD

        # Flat: consider an entry.
        if self.step_index >= TOTAL_STEPS - NO_ENTRY_LAST:
            return HOLD
        if self.step_index - st.last_exit_step < COOLDOWN_STEPS:
            return HOLD
        align = st.ema(ALIGN_PERIOD)
        momentum_ok = (len(st.closes) > MOMENTUM_LOOKBACK
                       and close > st.closes[-1 - MOMENTUM_LOOKBACK])
        if close > trend and align > trend and momentum_ok:
            out = self.buy(asset, FIRST_PCT)
            if out is not None:
                return out
        return HOLD


def parse_line(line):
    """Return (asset, t, open, close) as ints, or None for an unreadable line."""
    try:
        c = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(c, dict):
        return None
    asset, t = c.get("asset"), c.get("t")
    open_, close = c.get("open"), c.get("close")
    if asset not in UNIVERSE or type(t) is not int:
        return None
    for v in (open_, close):
        if not (isinstance(v, str) and v.isascii() and v.isdigit() and len(v) <= 20):
            return None
    return asset, t, int(open_), int(close)


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        parsed = parse_line(line)
        if parsed is None:
            answer = HOLD
        else:
            asset, t, open_pbtc, close_pbtc = parsed
            if t != bot.seen_t:
                bot.seen_t = t
                bot.step_index += 1
            answer = bot.decide(asset, t, open_pbtc, close_pbtc)
        out.write(answer if answer.endswith("\n") else answer + "\n")
        out.flush()


main()

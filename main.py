"""
Triple-Screen Low-Volatility Trend Bot for BTC Ledger (agent-fun/btc-ledger/v1).

Strategy overview:
  1. Triple-Timeframe Broad Regime Filter:
     - Tracks ETH, SOL, and RAY quoted in pBTC on 15-minute candles.
     - Leading 3h thrust (12 bars): median return across the 3 assets >= +0.70%,
       with unanimous positive breadth (minimum 3h return >= +0.10%).
     - Medium 6h confirmation (24 bars): median return >= +0.40%.
     - Macro 14h filter (56 bars): median return >= 0.00% and asset closes above its
       56-bar EMA with non-negative 56-bar return.
  2. Drawdown-Minimizing Inverse-Variance Allocation:
     - Among qualifying uptrending assets, selects up to 2 lowest-volatility assets
       (EWMA realized volatility, alpha = 0.08) and allocates up to 99% of equity
       using inverse-variance weights (1 / vol^2), directly targeting
       Score = Final BTC * (1 - Worst Drawdown).
  3. Trend-Conditional Trailing Stop & Bear Circuit Breaker:
     - Trailing stop from peak close since entry: 3.8% while the broad 6h trend is
       strong (median 6h return >= +1.5%), tightening to 2.4% otherwise.
     - Asset trend reversal exit: asset 6h return < -0.6% and close < 56-bar EMA.
     - Broad bear circuit breaker: median 6h return < -1.2% and median 3h return < -0.6%.
     - 10-bar cooldown per asset after any exit to avoid fee-burning whipsaws.
  4. Minimum-Bar Safeguard:
     - If no trade has filled by step 287 (the penultimate step of a 288-step window),
       places a minimal 20% buy in the lowest-volatility asset to satisfy the
       competition's >= 1 filled trade requirement.

Deterministic, Python 3.13 standard library only, no network, no clock, no randomness.
"""

import json
import math
import sys

SCALE = 10**12
STEP_MS = 15 * 60_000
FEE_NUM = 9970
FEE_DEN = 10000
ASSETS = ("ETH", "SOL", "RAY")
HOLD = {"action": "hold"}

# Strategy parameters
MID_LB = 12             # 3 hours (12 x 15m)
LONG_LB = 24            # 6 hours (24 x 15m)
MACRO_LB = 56           # 14 hours (56 x 15m)
SLOW_EMA_SPAN = 56      # 14-hour EMA
VOL_ALPHA = 0.08        # EWMA variance decay (~24-bar span)

ENTRY_MID_TH = 0.007    # +0.70% median 3h thrust
ENTRY_LONG_TH = 0.004   # +0.40% median 6h confirmation
MACRO_MIN_TH = 0.000    # >= 0.00% macro 14h filter
UNAM_MID_TH = 0.001     # +0.10% minimum 3h return across all 3 assets
ASSET_MIN_RET = 0.002   # +0.20% minimum 6h return for bought asset

ASSET_EXIT_RET = -0.006 # -0.60% asset 6h trend reversal threshold
BEAR_LONG_TH = -0.012   # -1.20% broad 6h bear circuit breaker
BEAR_MID_TH = -0.006    # -0.60% broad 3h bear circuit breaker
TIGHT_STOP = 0.024      # 2.4% trailing stop in normal/weak regimes
WIDE_STOP = 0.038       # 3.8% trailing stop during strong uptrends
STRONG_TREND_TH = 0.015 # +1.50% median 6h return defines strong uptrend

COOLDOWN_BARS = 10      # 2.5-hour cooldown after exit
TOP_K = 2               # Maximum concurrent positions
MAX_TOTAL_PCT = 99      # Target maximum invested equity percent
FALLBACK_STEP = 287     # Penultimate step of 288-step window for >=1 trade guard


def _valid_u64_str(s):
    return isinstance(s, str) and s.isascii() and s.isdigit() and 1 <= len(s) <= 20


def _median3(vals):
    s = sorted(vals)
    return s[len(s) // 2]


def _ret_n(xs, n):
    if len(xs) <= n:
        return 0.0
    base = xs[-1 - n]
    if base <= 0:
        return 0.0
    return (xs[-1] - base) / base


class TripleScreenBot:
    def __init__(self):
        self.btc = SCALE
        self.qty = {a: 0 for a in ASSETS}
        self.latest_close = {}
        # pending entries: list of (asset, side, val, decided_t)
        self.pending = []
        self.last_t = None
        self.step_idx = 0
        self.trades_filled = 0

        self.closes = {a: [] for a in ASSETS}
        self.slow_ema = {}
        self.ema_var = {a: 1e-6 for a in ASSETS}
        self.peak_since_entry = {a: 0 for a in ASSETS}
        self.cooldown = {a: 0 for a in ASSETS}

    def _process_fills(self, asset, t, op):
        if self.last_t != t:
            self.last_t = t
            self.step_idx += 1

        remaining = []
        for p_asset, side, val, decided_t in self.pending:
            if p_asset == asset:
                if t == decided_t + STEP_MS:
                    if side == "buy" and val <= self.btc and op > 0:
                        q = ((val * FEE_NUM) // FEE_DEN) * SCALE // op
                        if q > 0:
                            old_q = self.qty[asset]
                            self.btc -= val
                            self.qty[asset] += q
                            self.trades_filled += 1
                            if old_q == 0:
                                self.peak_since_entry[asset] = op
                            elif op > self.peak_since_entry[asset]:
                                self.peak_since_entry[asset] = op
                    elif side == "sell":
                        q = min(val, self.qty[asset])
                        if q > 0:
                            proceeds = ((q * op) // SCALE) * FEE_NUM // FEE_DEN
                            self.qty[asset] -= q
                            self.btc += proceeds
                            self.trades_filled += 1
                            if self.qty[asset] == 0:
                                self.peak_since_entry[asset] = 0
            else:
                if t <= decided_t + STEP_MS:
                    remaining.append((p_asset, side, val, decided_t))
        self.pending = remaining

    def _equity(self):
        total = self.btc
        for x, cl in self.latest_close.items():
            q = self.qty.get(x, 0)
            if q > 0:
                total += (q * cl) // SCALE
        return total

    def _avail_btc(self):
        pending_buys = sum(val for _, side, val, _ in self.pending if side == "buy")
        return max(0, self.btc - pending_buys)

    def _vol(self, a):
        return math.sqrt(max(self.ema_var[a], 1e-10))

    def _update_indicators(self, a, cl):
        cs = self.closes[a]
        if cs:
            prev = cs[-1]
            if prev > 0:
                r = (cl - prev) / prev
                self.ema_var[a] = VOL_ALPHA * (r * r) + (1.0 - VOL_ALPHA) * self.ema_var[a]
        cs.append(cl)
        if a not in self.slow_ema:
            self.slow_ema[a] = float(cl)
        else:
            alpha = 2.0 / (SLOW_EMA_SPAN + 1.0)
            self.slow_ema[a] = alpha * float(cl) + (1.0 - alpha) * self.slow_ema[a]

    def _submit(self, a, t, dec):
        act = dec.get("action")
        if act == "buy":
            pct = dec.get("pct", 0)
            E = self._equity()
            avail = self._avail_btc()
            while pct >= 20 and (E * pct) // 100 > avail:
                pct -= 1
            if 20 <= pct <= 100:
                spend = (E * pct) // 100
                if spend > 0 and spend <= avail:
                    self.pending.append((a, "buy", spend, t))
                    return {"action": "buy", "pct": pct}
            return HOLD
        if act == "sell":
            pct = dec.get("pct", 0)
            if 20 <= pct <= 100 and self.qty.get(a, 0) > 0:
                E = self._equity()
                cl = self.latest_close[a]
                if cl > 0:
                    target_val = (E * pct) // 100
                    q_sell = min(self.qty[a], (target_val * SCALE) // cl)
                    if q_sell > 0:
                        self.pending.append((a, "sell", q_sell, t))
                        return {"action": "sell", "pct": pct}
            return HOLD
        return HOLD

    def on_line(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD

        a = c.get("asset")
        t = c.get("t")
        open_s, close_s = c.get("open"), c.get("close")
        if not isinstance(a, str) or type(t) is not int:
            return HOLD
        if not (_valid_u64_str(open_s) and _valid_u64_str(close_s)):
            return HOLD
        if a not in self.qty:
            return HOLD

        op = int(open_s)
        cl = int(close_s)
        self._process_fills(a, t, op)
        self.latest_close[a] = cl
        self._update_indicators(a, cl)

        if self.qty[a] > 0 and cl > self.peak_since_entry[a]:
            self.peak_since_entry[a] = cl
        if self.cooldown[a] > 0:
            self.cooldown[a] -= 1

        dec = self._decide(a, cl)
        return self._submit(a, t, dec)

    def _decide(self, a, cl):
        # Minimum-bar safeguard: guarantee >= 1 filled trade if 0 trades occurred by penultimate step
        if (
            self.step_idx == FALLBACK_STEP
            and self.trades_filled == 0
            and not any(side == "buy" for _, side, _, _ in self.pending)
        ):
            lowest_vol_asset = min(ASSETS, key=self._vol)
            if a == lowest_vol_asset:
                return {"action": "buy", "pct": 20}

        if any(len(self.closes[x]) <= MACRO_LB for x in ASSETS):
            return HOLD

        rets_mid = {x: _ret_n(self.closes[x], MID_LB) for x in ASSETS}
        rets_long = {x: _ret_n(self.closes[x], LONG_LB) for x in ASSETS}
        rets_macro = {x: _ret_n(self.closes[x], MACRO_LB) for x in ASSETS}
        med_mid = _median3(list(rets_mid.values()))
        med_long = _median3(list(rets_long.values()))
        med_macro = _median3(list(rets_macro.values()))
        es = self.slow_ema[a]

        # 1. Exit logic for held position
        if self.qty[a] > 0:
            peak = self.peak_since_entry[a]
            dd = (peak - cl) / peak if peak > 0 else 0.0
            eff_stop = WIDE_STOP if med_long >= STRONG_TREND_TH else TIGHT_STOP
            asset_break = rets_long[a] < ASSET_EXIT_RET and cl < es
            broad_bear = med_long < BEAR_LONG_TH and med_mid < BEAR_MID_TH
            if dd >= eff_stop or asset_break or broad_bear:
                self.cooldown[a] = COOLDOWN_BARS
                return {"action": "sell", "pct": 100}
            return HOLD

        if self.cooldown[a] > 0:
            return HOLD

        n_held = sum(1 for x in ASSETS if self.qty[x] > 0) + sum(
            1 for _, side, _, _ in self.pending if side == "buy"
        )
        if n_held >= TOP_K:
            return HOLD

        # 2. Entry logic: Triple-Timeframe Broad Regime + Unanimous Breadth
        if (
            min(rets_mid.values()) >= UNAM_MID_TH
            and med_macro >= MACRO_MIN_TH
            and med_mid >= ENTRY_MID_TH
            and med_long >= ENTRY_LONG_TH
            and cl > es
            and rets_long[a] >= ASSET_MIN_RET
            and rets_mid[a] > 0.0
            and rets_macro[a] >= MACRO_MIN_TH
        ):
            qual = []
            for x in ASSETS:
                if (
                    self.closes[x][-1] > self.slow_ema[x]
                    and rets_long[x] >= ASSET_MIN_RET
                    and rets_mid[x] > 0.0
                    and rets_macro[x] >= MACRO_MIN_TH
                ):
                    qual.append((self._vol(x), x))
            qual.sort()
            chosen = qual[:TOP_K]
            if a not in [x for _, x in chosen]:
                return HOLD

            E = self._equity()
            if E <= 0:
                return HOLD
            avail_pct = int((self._avail_btc() * 100) // E)
            if TOP_K == 1 or len(chosen) == 1:
                target = MAX_TOTAL_PCT
            else:
                inv_sum = sum(1.0 / (v * v) for v, _ in chosen)
                my_v = [v for v, x in chosen if x == a][0]
                target = int(round(MAX_TOTAL_PCT * (1.0 / (my_v * my_v)) / inv_sum))
                target = max(20, min(80, target))

            pct = min(target, avail_pct)
            if pct >= 20:
                return {"action": "buy", "pct": pct}
        return HOLD


def main():
    bot = TripleScreenBot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        dec = bot.on_line(line)
        out.write(json.dumps(dec, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()

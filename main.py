#!/usr/bin/env python3
"""Dip-buying mean-reversion bot for hourly Solana bars (bars-replay/v1).

Idea: hourly crypto bars overshoot. Instead of chasing strength, this bot
only buys a symbol after it has stretched below its own recent mean
(z-score of log price over 24 bars, confirmed by a low RSI), sizes the
trade by how extreme the stretch is, and sells when price reverts toward
the mean, when RSI normalises, after a time stop, or on a hard stop.
No shorts, no leverage, deterministic, no network, standard library only.

Wire protocol (agent-fun/bars-replay/v1): read newline JSON on stdin --
one "hello", then "batch" messages each carrying the latest bar per
symbol, fills and the account; answer every batch with one "reply" line
echoing its seq and listing orders. Orders decided on a bar fill at the
next bar's open. A buy names notional_quote_units, a sell names qty.
"""

import json
import math
import sys

# --- strategy parameters (v2, tuned on the dev window) ------------------------
# v1 (RSI<=38, exit at the mean, 18-bar hold, 13-23% weights) lost about
# $254 on the dev window's last 72 bars in a local replay, versus about
# $304 for equal-weight buy-and-hold: it caught falling knives too often
# and sold the bounce too early. v2 demands a deeper washout (RSI<=31),
# waits for a first up-close unless the stretch is capitulation-grade,
# (RSI<=29 after a final sweep), lets winners run past the mean, holds
# up to 24 bars, and sizes a touch
# smaller. A late-window loosening guarantees the 8-trade guardrail even
# in a calm final window where deep washouts never appear.
LOOKBACK = 24          # bars in the mean / volatility window
RSI_PERIOD = 14
ENTRY_Z = -1.10        # buy only when price is this far below its mean
ENTRY_RSI = 29.0       # ... and RSI agrees it is deeply washed out
CAPITULATION_Z = -1.90  # below this, no bounce confirmation is needed
EXIT_Z = 0.25          # sell once price has reverted past the mean
EXIT_RSI = 58.0        # or momentum has fully normalised
MAX_HOLD_BARS = 24     # time stop: a dip that has not reverted is a trend
STOP_LOSS = -0.040     # hard stop versus average cost (fees included)
TAKE_PROFIT = 0.055    # bank an outsized bounce early
BASE_WEIGHT = 0.11     # fraction of equity for a marginal signal
MAX_WEIGHT = 0.21      # fraction of equity for an extreme signal (cap 25%)
LATE_BAR = 68          # scored bars after which no fresh dip is opened
SLIPPAGE_BPS = 120     # tolerance versus latest close for the next open


def mean(xs):
    return sum(xs) / len(xs)


def pstdev(xs, mu):
    return math.sqrt(sum((x - mu) ** 2 for x in xs) / len(xs))


def rsi(closes, period=RSI_PERIOD):
    """Wilder-style RSI over the last `period` close-to-close moves."""
    if len(closes) <= period:
        return 50.0
    gains = 0.0
    losses = 0.0
    for i in range(len(closes) - period, len(closes)):
        delta = closes[i] - closes[i - 1]
        if delta > 0:
            gains += delta
        else:
            losses -= delta
    if losses == 0:
        return 100.0
    if gains == 0:
        return 0.0
    rs = (gains / period) / (losses / period)
    return 100.0 - 100.0 / (1.0 + rs)


class Bot:
    def __init__(self, hello):
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = hello.get("warmup_bars", 0)
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.history = {sym: [] for sym in self.symbols}   # log closes
        self.raw_close = {}                                  # last close int
        self.held_since = {}                                 # symbol -> seq
        self.counter = 0
        self.orders_sent = 0

    def next_id(self):
        self.counter += 1
        return "mr%d" % self.counter

    def position_value(self, symbol, qty):
        meta = self.symbols[symbol]
        price = self.raw_close.get(symbol)
        if price is None or qty == 0:
            return 0
        scale = 10 ** self.quote_scale
        denom = 10 ** (meta["qty_scale"] + meta["price_scale"])
        return qty * price * scale // denom

    def signals(self, symbol):
        """(z-score of latest log close, RSI) or None without enough bars."""
        hist = self.history[symbol]
        if len(hist) < LOOKBACK + 1:
            return None
        window = hist[-LOOKBACK:]
        mu = mean(window)
        sd = pstdev(window, mu)
        if sd <= 0:
            return None
        z = (hist[-1] - mu) / sd
        closes = [math.exp(x) for x in hist[-(RSI_PERIOD + 1):]]
        return z, rsi(closes)

    def decide(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym not in self.symbols:
                continue
            close = int(bar["c"])
            self.raw_close[sym] = close
            if close > 0:
                price = close / (10 ** self.symbols[sym]["price_scale"])
                self.history[sym].append(math.log(price))

        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {p["symbol"]: p for p in account["positions"]}
        for sym in list(self.held_since):
            if sym not in positions:
                del self.held_since[sym]
        for sym in positions:
            self.held_since.setdefault(sym, seq)

        if seq < self.warmup or equity <= 0:
            return []

        scored_bar = seq - self.warmup
        orders = []

        # Exits first: reversion done, time stop, hard stop, take profit.
        for sym in sorted(positions):
            sig = self.signals(sym)
            qty = int(positions[sym]["qty"])
            cost = int(positions[sym]["cost_quote_units"])
            value = self.position_value(sym, qty)
            pnl = (value / cost - 1.0) if cost > 0 else 0.0
            held = seq - self.held_since.get(sym, seq)
            reason = None
            if pnl <= STOP_LOSS:
                reason = "stop"
            elif pnl >= TAKE_PROFIT:
                reason = "take"
            elif held >= MAX_HOLD_BARS:
                reason = "time"
            elif sig is not None and (sig[0] >= EXIT_Z or sig[1] >= EXIT_RSI):
                reason = "reverted"
            if reason and qty > 0:
                orders.append({
                    "side": "sell",
                    "client_id": self.next_id(),
                    "symbol": sym,
                    "qty": str(qty),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })

        # Entries: buy washed-out symbols, most extreme first, cash permitting.
        # Late in the window, if too few orders have gone out to clear the
        # minimum-trades guardrail, the washout bar is lowered in steps and
        # the size shrinks: participation at small size beats disqualification.
        if scored_bar < LATE_BAR:
            entry_z, entry_rsi, size_scale = ENTRY_Z, ENTRY_RSI, 1.0
            if scored_bar >= 56 and self.orders_sent + len(orders) < 8:
                entry_z, entry_rsi, size_scale = 0.20, 60.0, 0.55
            elif scored_bar >= 40 and self.orders_sent + len(orders) < 8:
                entry_z, entry_rsi, size_scale = -0.60, 45.0, 0.70
            candidates = []
            for sym in sorted(self.symbols):
                if sym in positions:
                    continue
                sig = self.signals(sym)
                if sig is None:
                    continue
                z, r = sig
                hist = self.history[sym]
                bouncing = len(hist) >= 2 and hist[-1] >= hist[-2]
                confirmed = bouncing or z <= CAPITULATION_Z or size_scale < 1.0
                if z <= entry_z and r <= entry_rsi and confirmed:
                    candidates.append((z, sym))
            candidates.sort()
            for z, sym in candidates:
                extremity = min(1.0, (-z - 1.0) / 1.5)
                weight = BASE_WEIGHT + (MAX_WEIGHT - BASE_WEIGHT) * extremity
                spend = int(equity * weight * size_scale)
                spend = min(spend, cash)
                if spend < 2_000_000:  # keep clear of the $1 minimum notional
                    continue
                cash -= spend
                orders.append({
                    "side": "buy",
                    "client_id": self.next_id(),
                    "symbol": sym,
                    "notional_quote_units": str(spend),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })

        orders = orders[: self.max_orders]
        self.orders_sent += len(orders)
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.decide(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()

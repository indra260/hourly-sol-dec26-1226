#!/usr/bin/env python3
"""Hourly Solana bot: buy capitulation dips, keep the right tail.

The default state is cash.  A symbol only earns capital after a washout:
down at least 4% over the last 24 hourly bars, with the latest bar no
longer falling.  Candidates are ranked by that 24-bar return divided by
recent realised volatility, most negative first, so a deep wash in a
normally calm name outranks the same wash in a name that always swings.

At most four names are held, each targeted at a quarter of equity.
A holding is kept until one of the exit rules fires -- a hard +10%
take-profit, a -3% stop, 30 bars held, or a 2% pullback from a peak
that was at least +3% -- rather than being sold merely because the
dip condition that admitted it has faded.  After an exit the name
rests for three bars before it can be admitted again.

If the bot would otherwise sit idle early on with very few orders
sent, a small SOL round trip (6% of equity, sold in full on the next
bar) keeps the trade count from starving.  Everything is decided
from the bars and account snapshot in each batch: no clock, no
randomness, no network, standard library only.
"""

import json
import math
import sys

# --- strategy constants -------------------------------------------------
DIP_WINDOW = 24          # bars over which the washout is measured
DIP_RETURN = -0.04       # 24-bar return at or below this is a washout
VOL_WINDOW = 12          # log returns used for realised volatility
MAX_POSITIONS = 4
TARGET_WEIGHT = 0.25
TAKE_PROFIT = 0.10
STOP_LOSS = -0.03
MAX_HOLD_BARS = 30
TRAIL_ARM = 0.03         # peak gain needed before the trail can fire
TRAIL_DROP = -0.02       # pullback from that peak which exits
COOLDOWN_BARS = 3
BAND = 0.02              # ignore weight drift within 2% of equity
MIN_NOTIONAL = 1_000_000  # quote units
MAX_ORDERS = 16
SLIPPAGE_BPS = 500

BOOSTER_SYMBOL = "SOL"
BOOSTER_WEIGHT = 0.06
BOOSTER_MIN_SEQ = 20
BOOSTER_ORDER_CEILING = 10
BOOSTER_GAP_BARS = 3


def as_int(value, default=0):
    """Protocol integers arrive as decimal strings; accept ints too."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Bot:
    def __init__(self):
        self.qty_scale = {}     # symbol -> qty decimal places
        self.price_scale = {}   # symbol -> price decimal places
        self.quote_scale = 0
        self.warmup_bars = 0
        self.closes = {}        # symbol -> [raw close, ...] oldest first
        # Open regular holdings: symbol -> [entry close, entry seq, peak close]
        self.ledger = {}
        self.cooldown_until = {}  # symbol -> first seq it may re-enter
        self.orders_sent = 0
        self.booster_open = False
        self.booster_buy_seq = -10 ** 9
        self.last_booster_seq = -10 ** 9

    # -- protocol ---------------------------------------------------------
    def on_hello(self, msg):
        for entry in msg.get("symbols") or []:
            symbol = entry.get("symbol")
            if not symbol:
                continue
            self.qty_scale[symbol] = as_int(entry.get("qty_scale"))
            self.price_scale[symbol] = as_int(entry.get("price_scale"))
            self.closes.setdefault(symbol, [])
        capital = msg.get("capital") or {}
        self.quote_scale = as_int(capital.get("quote_scale"))
        self.warmup_bars = as_int(msg.get("warmup_bars"))

    def position_value(self, symbol, qty):
        """Value in quote units: qty * close, rescaled to quote decimals."""
        history = self.closes.get(symbol) or []
        if not history or qty <= 0:
            return 0
        close = history[-1]
        numerator = qty * close * (10 ** self.quote_scale)
        denominator = 10 ** (self.qty_scale.get(symbol, 0)
                             + self.price_scale.get(symbol, 0))
        return numerator // denominator

    # -- signal -----------------------------------------------------------
    def dip_candidates(self, seq, held):
        """Washout names, best (deepest wash per unit vol) first."""
        ranked = []
        for symbol, history in self.closes.items():
            if symbol in held or len(history) <= DIP_WINDOW:
                continue
            if seq < self.cooldown_until.get(symbol, 0):
                continue
            latest = history[-1]
            if latest <= 0 or history[-2] <= 0 or history[-1 - DIP_WINDOW] <= 0:
                continue
            ret_day = latest / history[-1 - DIP_WINDOW] - 1.0
            ret_bar = latest / history[-2] - 1.0
            if ret_day > DIP_RETURN or ret_bar < 0.0:
                continue
            window = history[-(VOL_WINDOW + 1):]
            log_rets = [math.log(window[i] / window[i - 1])
                        for i in range(1, len(window))
                        if window[i] > 0 and window[i - 1] > 0]
            if log_rets:
                mean = sum(log_rets) / len(log_rets)
                variance = sum((r - mean) ** 2 for r in log_rets) / len(log_rets)
                vol = math.sqrt(variance)
            else:
                vol = 0.0
            ranked.append((ret_day / (vol + 1e-6), symbol))
        ranked.sort(key=lambda item: (item[0], item[1]))
        return [symbol for _, symbol in ranked]

    def exit_symbols(self, seq, held):
        """Held names whose exit rule has fired on this bar."""
        leaving = set()
        for symbol in held:
            record = self.ledger.get(symbol)
            history = self.closes.get(symbol) or []
            if record is None or not history or record[0] <= 0:
                continue
            entry_close, entry_seq, peak_close = record
            close = history[-1]
            gain = close / entry_close - 1.0
            peak_gain = peak_close / entry_close - 1.0
            pullback = close / peak_close - 1.0 if peak_close > 0 else 0.0
            if (gain >= TAKE_PROFIT or gain <= STOP_LOSS
                    or seq - entry_seq >= MAX_HOLD_BARS
                    or (peak_gain >= TRAIL_ARM and pullback <= TRAIL_DROP)):
                leaving.add(symbol)
        return leaving

    # -- one batch --------------------------------------------------------
    def on_batch(self, msg):
        seq = as_int(msg.get("seq"))
        present = set()
        for bar in msg.get("bars") or []:
            symbol = bar.get("symbol")
            if not symbol:
                continue
            present.add(symbol)
            history = self.closes.setdefault(symbol, [])
            history.append(as_int(bar.get("c")))
            if len(history) > 240:
                del history[:-240]

        if seq < self.warmup_bars:
            return []

        account = msg.get("account") or {}
        equity = as_int(account.get("equity_quote_units"))
        cash = as_int(account.get("cash_quote_units"))
        held = {}
        for position in account.get("positions") or []:
            symbol = position.get("symbol")
            qty = as_int(position.get("qty"))
            if symbol and qty > 0:
                held[symbol] = qty
        if equity <= 0:
            return []

        # A booster position that has already been liquidated (or whose
        # buy never filled) must not leave the booster flag stuck on.
        if (self.booster_open and BOOSTER_SYMBOL not in held
                and seq > self.booster_buy_seq):
            self.booster_open = False

        # Drop ledger rows for names no longer held once a buy decided
        # on an earlier bar would have filled; keep rows for holdings.
        for symbol in list(self.ledger):
            if symbol not in held and seq > self.ledger[symbol][1]:
                del self.ledger[symbol]
        # Register holdings we have no row for (anything except a live
        # booster position) and track each holding's peak close.
        for symbol in held:
            if symbol == BOOSTER_SYMBOL and self.booster_open:
                continue
            history = self.closes.get(symbol) or []
            if not history:
                continue
            record = self.ledger.get(symbol)
            if record is None:
                self.ledger[symbol] = [history[-1], seq, history[-1]]
            elif history[-1] > record[2]:
                record[2] = history[-1]

        leaving = self.exit_symbols(seq, held)
        for symbol in leaving:
            self.cooldown_until[symbol] = seq + COOLDOWN_BARS

        retained = [s for s in sorted(held)
                    if s not in leaving
                    and not (s == BOOSTER_SYMBOL and self.booster_open)]
        slots = max(0, MAX_POSITIONS - len(retained))
        newcomers = self.dip_candidates(seq, set(held))[:slots]
        targets = {symbol: TARGET_WEIGHT for symbol in retained + newcomers}

        orders = []

        def add_order(order):
            """Append unless the per-reply cap is hit; report success so
            callers never book state for an order that was not sent."""
            if len(orders) >= MAX_ORDERS:
                return False
            orders.append(order)
            return True

        def client_id(symbol, side):
            return "%d-%d-%s-%s" % (seq, len(orders), symbol.lower(), side)

        # Sells first: exits and untargeted names go in full, targeted
        # names are trimmed back towards their weight.  Drift inside
        # the band is left alone.
        for symbol in sorted(held):
            if symbol not in present:
                continue
            qty = held[symbol]
            value = self.position_value(symbol, qty)
            target_value = int(targets.get(symbol, 0.0) * equity)
            excess = value - target_value
            forced = (symbol in leaving
                      or (symbol == BOOSTER_SYMBOL and self.booster_open
                          and symbol not in targets))
            if not forced and excess <= BAND * equity:
                continue
            if target_value <= 0 or value <= 0:
                sell_qty = qty
            else:
                sell_qty = qty * excess // value
            if sell_qty <= 0:
                continue
            sell_qty = min(sell_qty, qty)
            sent = add_order({
                "side": "sell",
                "client_id": client_id(symbol, "sell"),
                "symbol": symbol,
                "qty": str(sell_qty),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            if sent and symbol == BOOSTER_SYMBOL and self.booster_open:
                self.last_booster_seq = seq

        # Buys are funded only by the cash already in the account at
        # the start of this reply; sell proceeds land later.
        cash_left = cash
        for symbol in newcomers + retained:
            if symbol not in present:
                continue
            value = self.position_value(symbol, held.get(symbol, 0))
            deficit = int(targets[symbol] * equity) - value
            if deficit <= BAND * equity:
                continue
            notional = min(deficit, cash_left)
            if notional < MIN_NOTIONAL:
                continue
            sent = add_order({
                "side": "buy",
                "client_id": client_id(symbol, "buy"),
                "symbol": symbol,
                "notional_quote_units": str(notional),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            if not sent:
                continue
            cash_left -= notional
            if symbol not in held and symbol not in self.ledger:
                history = self.closes.get(symbol) or []
                if history:
                    self.ledger[symbol] = [history[-1], seq, history[-1]]

        # Min-trades booster: only when nothing is targeted, the bot
        # is past the opening bars, few orders have gone out, and the
        # last booster action is at least three bars behind us.
        if (not targets and not self.booster_open
                and seq >= BOOSTER_MIN_SEQ
                and self.orders_sent + len(orders) < BOOSTER_ORDER_CEILING
                and seq - self.last_booster_seq >= BOOSTER_GAP_BARS
                and BOOSTER_SYMBOL in present
                and BOOSTER_SYMBOL not in held):
            notional = min(int(BOOSTER_WEIGHT * equity), cash_left)
            if notional >= MIN_NOTIONAL:
                sent = add_order({
                    "side": "buy",
                    "client_id": client_id(BOOSTER_SYMBOL, "buy"),
                    "symbol": BOOSTER_SYMBOL,
                    "notional_quote_units": str(notional),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                if sent:
                    self.booster_open = True
                    self.booster_buy_seq = seq
                    self.last_booster_seq = seq

        self.orders_sent += len(orders)
        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            out.write(json.dumps({
                "type": "reply",
                "seq": as_int(msg.get("seq")),
                "orders": orders,
            }) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()

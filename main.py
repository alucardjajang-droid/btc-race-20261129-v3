"""BTC scalp race bot v3: a long-only trend scalper on 1-minute cbBTC bars.

The bot reads one closed 1-minute bar of Coinbase Wrapped BTC (cbBTC)
against USDC at a time and answers with at most one order per bar. It
starts with 1,000 USDC of paper money and never shorts, never uses
leverage, and never holds more than $600 in the market.

Two ideas share the work. A core trend position of up to five $100
slices rides a trend leg: it enters when the fast EMA crosses above
the slow EMA while the close sits above the long EMA and the market is
moving, adds a slice a bar while the trend and the movement last, and
leaves two slices a bar when the trend turns, the target or the stop
is hit, or the leg has run 240 bars. A pace probe keeps the trade
count above the race's bar: one trade per 13 bars is expected, so when
the bot falls more than two trades behind that pace and holds nothing,
it buys one $100 probe slice and sells it at a small gain, a small
loss, after 20 bars, or when the fast EMA turns back below the slow
one. A probe round trip pays about 26 bps in fees,
slippage and impact against a 20 bps take profit, so probes lose a
little by design; they exist only to buy the trade count, and the
short hold and the turn-down exit keep a probe from squatting on the
one position slot while a trend leg starts.

Everything is integer arithmetic, so two runs on the same bars send
the same orders byte for byte. No network, no wall clock, no
randomness, no files: only the standard library.
"""

import json
import math
import sys

SYMBOL = "CBBTC"

# --- strategy constants -------------------------------------------------
FAST_LEN = 8            # fast EMA length in bars
SLOW_LEN = 21           # slow EMA length in bars
LONG_LEN = 60           # long EMA length in bars
VOL_WINDOW = 30         # one-minute returns counted for the volatility gate
VOL_MIN_TENTHS = 35     # 3.5 bps, in tenths of a basis point
MIN_HISTORY = 61        # bars of closes before the first order
SLICE_USD = 100         # one slice spends this many USDC
MAX_SLICES = 5          # a core position holds at most this many slices
CORE_TAKE_BPS = 100     # the core leaves at +100 bps from its first entry
CORE_STOP_BPS = 25      # the core leaves at -25 bps from its first entry
CORE_MAX_HOLD = 240     # the core leaves after this many bars
EXIT_PER_BAR = 2        # slices sold per bar while leaving a position
PACE_BARS = 13          # one trade is expected per this many bars
PACE_DEFICIT = 2        # a probe fires when further behind than this
PROBE_TAKE_BPS = 20     # a probe leaves at +20 bps
PROBE_STOP_BPS = 15     # a probe leaves at -15 bps
PROBE_MAX_HOLD = 20     # a probe leaves after this many bars
MAX_SLIPPAGE_BPS = 100
BPS = 10_000


def _ema_step(ema, close, length):
    """One integer EMA step, with alpha 2 / (length + 1)."""
    return (close * 2 + ema * (length - 1)) // (length + 1)


class Bot:
    """The whole bot: wire state, indicators and the strategy."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.warmup_bars = hello.get("warmup_bars", 0)
        self.slice_notional = SLICE_USD * 10 ** self.quote_scale
        self.seq = -1
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.ema_long = None
        self.prev_fast = None
        self.prev_slow = None
        self.returns = []          # last VOL_WINDOW returns, tenths of a bp
        self.vol = None            # current volatility, tenths of a bp
        self.slices = []           # confirmed slices, oldest first
        self.pending = None        # the one order awaiting its fill
        self.exiting_core = False
        self.trades = 0
        self._order_no = 0

    # -- indicator updates ------------------------------------------------
    def _note_close(self, close):
        """Fold a new close into the EMAs and the volatility window."""
        if self.ema_fast is None:
            self.ema_fast = close
            self.ema_slow = close
            self.ema_long = close
            self.prev_fast = close
            self.prev_slow = close
        else:
            self.prev_fast = self.ema_fast
            self.prev_slow = self.ema_slow
            self.ema_fast = _ema_step(self.ema_fast, close, FAST_LEN)
            self.ema_slow = _ema_step(self.ema_slow, close, SLOW_LEN)
            self.ema_long = _ema_step(self.ema_long, close, LONG_LEN)
        if self.closes:
            prev = self.closes[-1]
            ret = (close - prev) * 100000 // prev
            self.returns.append(ret)
            if len(self.returns) > VOL_WINDOW:
                del self.returns[0]
            if len(self.returns) == VOL_WINDOW:
                mean = sum(self.returns) // VOL_WINDOW
                var = sum((r - mean) * (r - mean) for r in self.returns) // VOL_WINDOW
                self.vol = math.isqrt(var)
        self.closes.append(close)

    @property
    def _cross_up(self):
        """True on the bar the fast EMA crosses above the slow one."""
        return (self.prev_fast is not None
                and self.prev_fast <= self.prev_slow
                and self.ema_fast > self.ema_slow)

    @property
    def _cross_down(self):
        """True on the bar the fast EMA crosses below the slow one."""
        return (self.prev_fast is not None
                and self.prev_fast >= self.prev_slow
                and self.ema_fast < self.ema_slow)

    def _vol_ok(self):
        """True when the market is moving enough to pay for a round trip."""
        return self.vol is not None and self.vol >= VOL_MIN_TENTHS

    def _deficit(self):
        """How many trades the bot is behind its expected pace."""
        tradeable = self.seq + 1 - self.warmup_bars
        if tradeable <= 0:
            return 0
        return tradeable // PACE_BARS - self.trades

    # -- fills --------------------------------------------------------------
    def _apply_fills(self, fills):
        """Fold this batch's fills into the slices and the trade count."""
        for fill in fills or []:
            if self.pending is None or fill.get("client_id") != self.pending["client_id"]:
                continue
            if fill.get("status") == "filled":
                self.trades += 1
                if self.pending["side"] == "buy":
                    self.slices.append({
                        "kind": self.pending["kind"],
                        "qty": int(fill["qty"]),
                        "entry": self.pending["entry"],
                        "born": self.pending["born"],
                    })
                else:
                    for gone in self.pending["slices"]:
                        for i, held in enumerate(self.slices):
                            if held is gone:
                                del self.slices[i]
                                break
            self.pending = None

    # -- decisions ------------------------------------------------------------
    def _decide(self):
        """The one order for this bar, or None."""
        if self.seq < self.warmup_bars:
            return None
        if len(self.closes) < MIN_HISTORY:
            return None
        close = self.closes[-1]
        core = [s for s in self.slices if s["kind"] == "core"]
        probe = [s for s in self.slices if s["kind"] == "probe"]
        if self.exiting_core:
            if core:
                return self._sell(core[:EXIT_PER_BAR])
            self.exiting_core = False
        if probe:
            first = probe[0]
            if (close * BPS >= first["entry"] * (BPS + PROBE_TAKE_BPS)
                    or close * BPS <= first["entry"] * (BPS - PROBE_STOP_BPS)
                    or self.seq - first["born"] >= PROBE_MAX_HOLD
                    or self._cross_down):
                return self._sell([first])
            return None
        if core:
            first = core[0]
            if (self._cross_down
                    or close * BPS >= first["entry"] * (BPS + CORE_TAKE_BPS)
                    or close * BPS <= first["entry"] * (BPS - CORE_STOP_BPS)
                    or self.seq - first["born"] >= CORE_MAX_HOLD):
                self.exiting_core = True
                return self._sell(core[:EXIT_PER_BAR])
            if (self.ema_fast > self.ema_slow and self._vol_ok()
                    and len(core) < MAX_SLICES
                    and self._can_afford()):
                return self._buy("core")
            return None
        if (self._cross_up and close > self.ema_long and self._vol_ok()
                and self._can_afford()):
            return self._buy("core")
        if self._deficit() > PACE_DEFICIT and self.ema_fast >= self.ema_slow:
            if self._can_afford():
                return self._buy("probe")
        return None

    def _can_afford(self):
        """True when the cash covers one slice plus its fee, with room."""
        return self.cash >= self.slice_notional + self.slice_notional // 250

    # -- orders ---------------------------------------------------------------
    def _next_id(self):
        self._order_no += 1
        return "o%d" % self._order_no

    def _buy(self, kind):
        """One $100 buy, remembered until its fill arrives."""
        order = {
            "side": "buy",
            "client_id": self._next_id(),
            "symbol": SYMBOL,
            "notional_quote_units": str(self.slice_notional),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }
        self.pending = {
            "side": "buy",
            "client_id": order["client_id"],
            "kind": kind,
            "entry": self.closes[-1],
            "born": self.seq,
        }
        return order

    def _sell(self, slices):
        """Sell the given slices, remembered until the fill arrives."""
        order = {
            "side": "sell",
            "client_id": self._next_id(),
            "symbol": SYMBOL,
            "qty": str(sum(s["qty"] for s in slices)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }
        self.pending = {
            "side": "sell",
            "client_id": order["client_id"],
            "slices": list(slices),
        }
        return order

    # -- batches ---------------------------------------------------------------
    def on_batch(self, batch):
        """Answer one batch with exactly one reply."""
        self.seq = batch["seq"]
        self._apply_fills(batch.get("fills"))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        held = sum(int(p["qty"]) for p in account.get("positions", []))
        if held == 0 and self.slices:
            self.slices = []
            self.exiting_core = False
        order = None
        for bar in batch.get("bars", []):
            if bar.get("symbol", SYMBOL) == SYMBOL:
                self._note_close(int(bar["c"]))
                order = self._decide()
                break
        return {"type": "reply", "seq": batch["seq"], "orders": [order] if order else []}


def _reply_text(seq, orders):
    return json.dumps({"type": "reply", "seq": seq, "orders": orders},
                      separators=(",", ":"))


def main():
    """Speak agent-fun/bars-replay/v1 on stdin/stdout until done."""
    bot = None
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line.decode("utf-8"))
        except ValueError:
            print("bot: input is not JSON", file=sys.stderr)
            return 1
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            if bot is not None:
                print("bot: second hello", file=sys.stderr)
                return 1
            if msg.get("protocol") != "agent-fun/bars-replay/v1":
                print("bot: unknown protocol", file=sys.stderr)
                return 1
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                print("bot: batch before hello", file=sys.stderr)
                return 1
            reply = bot.on_batch(msg)
            sys.stdout.write(_reply_text(reply["seq"], reply["orders"]) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return 0
        else:
            print("bot: unknown message type", file=sys.stderr)
            return 1
    print("bot: input ended before done", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())

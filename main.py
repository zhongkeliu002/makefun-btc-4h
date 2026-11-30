# SPDX-License-Identifier: MIT
"""BTC paper-trading bot for the make.fun 4-hour race (protocol agent-fun/bars-replay/v1).

It trades on a "DipCore plus two scalp layers" idea, tuned against the kit's frozen 24-hour dev window. Every decision looks only at the bars the harness has delivered so far; the bot is deterministic (the same bars always give the same orders), consults no clock, reads no files, touches no network, and leans on nothing beyond the standard library and the kit's own vendor shim.

Layers (one position, cbBTC, tracked as three quantity layers so each exit can
be judged on its own entry price; the engine holds a single pooled position,
so a sell is deducted from the target layer first, then the core, then the
other layer):

1. Core (dip-buy): when the trailing 60-minute return crosses below -60 bps,
   buy 80% of equity, in $150 chunks (one chunk per bar; each chunk is its own
   filled order). Exit on a trailing stop of 300 bps below the peak close
   since entry; there is no take-profit, so a winning dip-ride is held to the
   end of the window unless the trailing stop fires. Re-arms on the next dip
   crossing.
2. Micro scalp: buy $100 when the 2-bar return is at most -5 bps; exit at
   +20 bps, -20 bps, or after 20 bars, whichever comes first.
3. Dip-60 layer: buy $100 when the trailing 60-minute return is at most
   -20 bps (level, not crossing); exit at +100 bps, -40 bps, or after 120
   bars. This is the mean-reversion edge the dev window actually shows:
   after a 60-minute slide of -0.2% to -0.5%, the next two hours average
   +24 bps; deeper slides keep falling, so this layer only fires in that band.

Why the micro scalp exists: the 4-hour race requires at least 20 trades, and
the core alone trades about once per day. The micro scalp supplies the trade
count; it loses roughly $0.08 per $100 round trip after fees, which the core
pays for. Every order carries max_slippage_bps 300 (a 3% one-minute move has
never occurred in the dev window; the largest was ~1%).

Min-notional guard: this competition requires every buy to be at least $100
and every partial sell to be worth at least $100. A layer whose value has
slipped under $100 is therefore sold topped up with quantity from the other
layers (capped at the whole position); a sale that empties the position is
always allowed. The min notional is read from hello, not hardcoded.

Dev-window result (local replay of the kit's frozen 24h dev window with the
harness engine's exact fill math): net PnL +$2.93, 133 trades, max drawdown
1.7%. The core's single dip-ride carries the profit; the scalp layers cost
about $10 of it. The race window is unseen future data, so this is not a
promise: drawdown is the safety margin (limit 25%).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
MAX_SLIPPAGE_BPS = 300
CORE_MIN_BUY_USDC = 100_000_000  # $100: a core chunk is never smaller than this

# --- strategy parameters (this variant: 4-hour race) ---
PARAMS = dict(
    dip=60,            # core entry: trailing-60m return <= -dip bps (crossing)
    stop=300,          # core trailing stop, bps below peak close since entry
    tp=None,           # core take-profit, bps vs blended average cost (None: hold)
    core_frac=0.8,     # core size as a fraction of equity
    chunk_usd=150,     # core buy/sell chunk size, USDC
    f_dip=5,           # micro scalp entry: 2-bar return <= -f_dip bps
    f_w=2,             # micro scalp lookback, bars
    f_tp=20,           # micro scalp take-profit, bps vs its entry price
    f_sl=20,           # micro scalp stop-loss, bps
    f_hold=20,         # micro scalp max hold, bars
    f_size_usd=100,    # micro scalp size, USDC
    g_dip=20,          # dip-60 layer entry: trailing-60m return <= -g_dip bps
    g_w=60,            # dip-60 layer lookback, bars
    g_tp=100,          # dip-60 layer take-profit, bps vs its entry price
    g_sl=40,           # dip-60 layer stop-loss, bps
    g_hold=120,        # dip-60 layer max hold, bars
    g_size_usd=100,    # dip-60 layer size, USDC
)


class Layer:
    """One quantity layer: how much of the position it owns and at what price."""

    __slots__ = ("qty", "entry")

    def __init__(self):
        self.qty = 0
        self.entry = None


class Bot:
    def __init__(self, params):
        p = params
        self.dip, self.stop, self.tp = p["dip"], p["stop"], p["tp"]
        self.core_frac = p["core_frac"]
        self.chunk = p["chunk_usd"] * 1_000_000
        self.f_dip, self.f_w = p["f_dip"], p["f_w"]
        self.f_tp, self.f_sl, self.f_hold = p["f_tp"], p["f_sl"], p["f_hold"]
        self.f_size = p["f_size_usd"] * 1_000_000
        self.g_dip, self.g_w = p["g_dip"], p["g_w"]
        self.g_tp, self.g_sl, self.g_hold = p["g_tp"], p["g_sl"], p["g_hold"]
        self.g_size = p["g_size_usd"] * 1_000_000
        self.min_notional = 100_000_000  # replaced from hello["fees"]
        self.closes = []
        self.core = Layer()
        self.micro = Layer()
        self.dip60 = Layer()
        self.micro_idx = None
        self.dip60_idx = None
        self.peak = None
        self.prev_r60 = None
        self.core_buy_left = 0
        self.pending = {}  # client_id -> (layer_name, side)

    # -- helpers ---------------------------------------------------------
    def _value(self, qty, price):
        # quote units of qty at price: qty_scale 8, price_scale 5, quote_scale 6
        return qty * price * 10 ** 6 // 10 ** 13

    def _deduct(self, layer, n):
        take = min(n, layer.qty)
        layer.qty -= take
        if layer.qty == 0:
            layer.entry = None
        return n - take

    def _layer_of(self, name):
        return {"core": self.core, "micro": self.micro, "dip60": self.dip60}.get(name)

    def _layer_exit_qty(self, close, layer, entry_idx, idx, tp, sl, hold, total_qty):
        if layer.qty == 0 or layer.entry is None or entry_idx is None:
            return None
        pnl = (close - layer.entry) * 10000 // layer.entry
        if pnl >= tp or pnl <= -sl or idx - entry_idx >= hold:
            q = layer.qty
            v = self._value(q, close)
            if v < self.min_notional:
                need = (self.min_notional + 5_000_000 - v) * 10 ** 13 // (close * 10 ** 6)
                q = min(q + need, total_qty)
            return q if q > 0 else None
        return None

    # -- fills -----------------------------------------------------------
    def apply_fills(self, fills):
        for f in fills or []:
            cid = f.get("client_id")
            entry = self.pending.pop(cid, None)
            if entry is None or f.get("status") != "filled":
                continue
            layer_name, side = entry
            if side == "buy":
                tgt = self._layer_of(layer_name)
                if tgt is None:
                    continue
                price = int(f["price"])
                qty = int(f["qty"])
                if tgt.entry is None:
                    tgt.entry = price
                else:
                    tgt.entry = (tgt.entry * tgt.qty + price * qty) // (tgt.qty + qty)
                tgt.qty += qty
                if layer_name == "core":
                    self.core_buy_left -= int(f["notional_quote_units"])
                elif layer_name == "micro":
                    self.micro_idx = len(self.closes) - 1
                else:
                    self.dip60_idx = len(self.closes) - 1
            else:  # sell: deduct target first, then core, then the other layer
                rest = int(f["qty"])
                tgt = self._layer_of(layer_name)
                if tgt is not None:
                    rest = self._deduct(tgt, rest)
                if rest > 0:
                    rest = self._deduct(self.core, rest)
                if rest > 0:
                    rest = self._deduct(self.micro, rest)
                if rest > 0:
                    rest = self._deduct(self.dip60, rest)
                if self.core.qty == 0:
                    self.peak = None

    # -- decision --------------------------------------------------------
    def decide(self, idx, close, cash, qty, cost, equity):
        # core exit: one chunk per bar, judged on the blended average cost
        if self.core.qty > 0:
            avg = cost * 10 ** 13 // (qty * 10 ** 6) if qty else None
            self.peak = close if self.peak is None else max(self.peak, close)
            pnl = (close - avg) * 10000 // avg if avg else 0
            if (self.tp is not None and pnl >= self.tp) or \
                    close * 10000 <= self.peak * (10000 - self.stop):
                qchunk = min(self.core.qty, self.chunk * 10 ** 13 // (close * 10 ** 6))
                if qchunk <= 0:
                    qchunk = self.core.qty
                return ("sell", "core", qchunk)
        # micro scalp exit
        q = self._layer_exit_qty(close, self.micro, self.micro_idx, idx,
                                 self.f_tp, self.f_sl, self.f_hold, qty)
        if q is not None:
            return ("sell", "micro", q)
        # dip-60 layer exit
        q = self._layer_exit_qty(close, self.dip60, self.dip60_idx, idx,
                                 self.g_tp, self.g_sl, self.g_hold, qty)
        if q is not None:
            return ("sell", "dip60", q)
        # core entry: trailing-60m return crossing below -dip
        if self.core.qty == 0 and self.core_buy_left <= 0 and len(self.closes) > 60:
            r60 = (close - self.closes[-61]) * 10000 // self.closes[-61]
            cross = self.prev_r60 is not None and self.prev_r60 > -self.dip and r60 <= -self.dip
            self.prev_r60 = r60
            if cross:
                amt = min(int(equity * self.core_frac), cash)
                if amt >= CORE_MIN_BUY_USDC:
                    self.core_buy_left = amt
                    self.peak = None
        elif len(self.closes) > 60:
            r60 = (close - self.closes[-61]) * 10000 // self.closes[-61]
            self.prev_r60 = r60
        if self.core_buy_left > 0:
            amt = min(self.core_buy_left, self.chunk, cash)
            if amt >= CORE_MIN_BUY_USDC:
                return ("buy", "core", amt)
            self.core_buy_left = 0
        # micro scalp entry
        if self.micro.qty == 0 and cash >= self.f_size and len(self.closes) > self.f_w:
            ref = self.closes[-1 - self.f_w]
            if close * 10000 <= ref * (10000 - self.f_dip):
                return ("buy", "micro", min(self.f_size, cash))
        # dip-60 layer entry (level, not crossing)
        if self.dip60.qty == 0 and cash >= self.g_size and len(self.closes) > self.g_w:
            r60 = (close - self.closes[-1 - self.g_w]) * 10000 // self.closes[-1 - self.g_w]
            if r60 <= -self.g_dip:
                return ("buy", "dip60", min(self.g_size, cash))
        return None

    def on_batch(self, state, batch):
        self.apply_fills(batch.get("fills"))
        # defensive reconciliation: the tracked layers must sum to the position
        pos = state.positions.get(SYMBOL)
        qty = pos.qty if pos else 0
        cost = pos.cost if pos else 0
        tracked = self.core.qty + self.micro.qty + self.dip60.qty
        if tracked != qty:
            self.core.qty = max(0, qty - self.micro.qty - self.dip60.qty)
            if self.core.qty == 0:
                self.core.entry = None
                self.peak = None
        close = state.close(SYMBOL)
        if close is None:
            return []
        self.closes.append(close)
        order = self.decide(state.seq, close, state.cash, qty, cost, state.equity)
        if order is None:
            return []
        side, layer, amount = order
        cid = state.client_id()
        self.pending[cid] = (layer, side)
        if side == "buy":
            return [{"side": "buy", "client_id": cid, "symbol": SYMBOL,
                     "notional_quote_units": amount, "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return [{"side": "sell", "client_id": cid, "symbol": SYMBOL,
                 "qty": amount, "max_slippage_bps": MAX_SLIPPAGE_BPS}]


def on_hello(state):
    bot.min_notional = int(state.hello["fees"]["min_notional_quote_units"])


bot = Bot(PARAMS)
makefun_bars.run(bot.on_batch, on_hello=on_hello)

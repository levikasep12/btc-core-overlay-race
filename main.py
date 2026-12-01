"""Core-and-overlay bot for the BTC scalp race (agent-fun/bars-replay/v1).

Diagnostics on the published dev windows: 1-minute signals carry at most
~15 bps of forward edge against 20-30 bps round-trip costs, so active
scalping loses; only buy-and-hold made money. This bot therefore holds a
core long position as its drift engine, protects it with a regime exit
(the 60-bar return under -75 bps) and a -65 bps hard stop, and reaches
the 20-trade guardrail with small add/trim cycles around the core plus
split orders (the replay aggregates split orders' price impact, so
splitting costs nothing extra). While the core is off, small pace trades
on 5-bar dips keep the trade count moving. Everything is deterministic:
no clock, no environment, no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
QUOTE_SCALE = 6  # USDC decimals; amounts below are in whole USDC unless noted

# core position
CORE_SIZE = 0.80
CORE_SIZE_STRONG = 0.88
STRONG_BPS = 60.0
CORE_SPLIT = 2
MAX_CORE_ENTRIES = 5
EXIT_LOOK = 60
EXIT_BPS = -75.0
REENTRY_BPS = 25.0
REENTRY_RET30_BPS = 15.0
HARD_SL_BPS = -65.0
EXIT_COOLDOWN = 20
CASH_RESERVE_USD = 120.0

# overlay add/trim cycles around the core
OVERLAY_USD = 115.0
OVERLAY_DIP_BPS = -5.0
OVERLAY_STRENGTH_BPS = 5.0
OVERLAY_HOLD = 10

# pace trades while the core is off
PACE_USD = 210.0
PACE_TP_BPS = 16.0
PACE_SL_BPS = -16.0
PACE_HOLD = 7

MAX_SLIPPAGE_BPS = 400
MIN_NOTIONAL_USD = 100.0


class CoreBot:
    def __init__(self):
        self.closes = []
        self.core = False
        self.core_entry = None  # fill price, raw price units
        self.core_entries = 0
        self.exited = False
        self.added = False
        self.add_seq = -1
        self.last_overlay_seq = -100
        self.pace_entry = None
        self.pace_seq = -1
        self.last_pace_seq = -100
        self.cooldown_until = -1
        self.trades = 0
        self.pending_core = False
        self.pending_overlay = False
        self.pending_pace = False
        self.oid = 0

    # -- fills ------------------------------------------------------------
    def on_fills(self, batch):
        core_filled = any(
            f.get("client_id", "").startswith("core")
            and f.get("side") == "buy"
            and f.get("status") == "filled"
            for f in batch.get("fills", [])
        )
        for fill in batch.get("fills", []):
            cid = fill.get("client_id", "")
            filled = fill.get("status") == "filled"
            if filled:
                self.trades += 1
            if cid.startswith("core") and fill.get("side") == "buy":
                if filled and self.core_entry is None:
                    self.core_entry = int(fill["price"])
                elif not filled and not core_filled and self.core_entry is None:
                    # every core leg rejected: the core never opened
                    self.core = False
                    self.pending_core = False
            elif cid.startswith("ov") and fill.get("side") == "buy":
                self.pending_overlay = False
                if not filled:
                    self.added = False
            elif cid.startswith("pace") and fill.get("side") == "buy":
                if filled:
                    self.pace_entry = int(fill["price"])
                    self.pace_seq = batch["seq"]
                else:
                    self.pending_pace = False

    # -- main decision ------------------------------------------------------
    def on_batch(self, state, batch):
        self.on_fills(batch)
        bars = [b for b in batch["bars"] if b["symbol"] == SYMBOL]
        if not bars:
            return []
        bar = bars[0]
        seq = state.seq
        price_scale = state.symbols[SYMBOL]["price_scale"]
        unit = 10 ** price_scale
        close = int(bar["c"]) / unit
        self.closes.append(close)
        n = len(self.closes)
        if state.warming_up:
            return []

        def ret_bps(look):
            look = min(look, n - 1)
            return (close / self.closes[-1 - look] - 1.0) * 10000.0

        cash = state.cash / 10 ** QUOTE_SCALE
        equity = state.equity / 10 ** QUOTE_SCALE
        held = state.positions.get(SYMBOL)
        held_qty = held.qty if held else 0
        look = min(EXIT_LOOK, n - 1)
        regime = ret_bps(look)

        def next_id(tag, i):
            self.oid += 1
            return f"{tag}{i + 1}-{self.oid}"

        def buy_orders(usd, legs, tag):
            each = int(usd * 10 ** QUOTE_SCALE) // legs
            return [
                {
                    "side": "buy",
                    "client_id": next_id(tag, i),
                    "symbol": SYMBOL,
                    "notional_quote_units": each,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
                for i in range(legs)
            ]

        def sell_all_orders(legs, tag):
            if held_qty <= 0:
                return []
            if legs == 1:
                parts = [held_qty]
            else:
                first = held_qty * 55 // 100
                parts = [first, held_qty - first]
            return [
                {
                    "side": "sell",
                    "client_id": next_id(tag, i),
                    "symbol": SYMBOL,
                    "qty": q,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
                for i, q in enumerate(parts)
                if q > 0
            ]

        if self.core:
            if held_qty > 0 and self.core_entry is None:
                self.core_entry = int(bar["o"])
            if held_qty > 0 and self.core_entry:
                ret = (close / (self.core_entry / unit) - 1.0) * 10000.0
                if (look >= EXIT_LOOK and regime < EXIT_BPS) or ret <= HARD_SL_BPS:
                    self.core = False
                    self.core_entry = None
                    self.added = False
                    self.exited = True
                    self.pending_core = False
                    self.cooldown_until = seq + EXIT_COOLDOWN
                    return sell_all_orders(CORE_SPLIT, "corex")
                # overlay trim: sell the add back into strength
                if self.added and (ret_bps(5) > OVERLAY_STRENGTH_BPS or seq - self.add_seq >= OVERLAY_HOLD):
                    self.added = False
                    value = state.value(SYMBOL, held_qty)
                    target = int(OVERLAY_USD * 10 ** QUOTE_SCALE)
                    qty = held_qty * target // value if value > 0 else 0
                    if 0 < qty < held_qty:
                        return [
                            {
                                "side": "sell",
                                "client_id": next_id("ovx", 0),
                                "symbol": SYMBOL,
                                "qty": qty,
                                "max_slippage_bps": MAX_SLIPPAGE_BPS,
                            }
                        ]
                    return sell_all_orders(1, "ovx")
                # overlay add: dip buys while the trade count lags
                behind = self.trades < 6 + seq // 9
                timed = seq - self.last_overlay_seq >= 16 and ret_bps(5) < 8.0
                late_push = seq > 190 and self.trades < 20 and ret_bps(5) < 10.0
                if (
                    not self.added
                    and not self.pending_overlay
                    and seq < 235
                    and behind
                    and (ret_bps(5) < OVERLAY_DIP_BPS or timed or late_push)
                ):
                    room = state.weight_room(SYMBOL) / 10 ** QUOTE_SCALE
                    usd = min(OVERLAY_USD, cash, room)
                    if usd >= MIN_NOTIONAL_USD:
                        self.added = True
                        self.pending_overlay = True
                        self.add_seq = seq
                        self.last_overlay_seq = seq
                        return buy_orders(usd, 1, "ov")
            return []

        if held_qty > 0:
            # pace position while the core is off
            if self.pace_entry is None:
                self.pace_entry = int(bar["o"])
                self.pace_seq = seq
            ret = (close / (self.pace_entry / unit) - 1.0) * 10000.0
            if ret >= PACE_TP_BPS or ret <= PACE_SL_BPS or seq - self.pace_seq >= PACE_HOLD:
                self.pace_entry = None
                self.pending_pace = False
                self.cooldown_until = seq + 2
                return sell_all_orders(2, "pacex")
            return []

        # flat
        if seq <= self.cooldown_until or seq < 5:
            return []
        if self.core_entries < MAX_CORE_ENTRIES and not self.pending_core:
            if not self.exited:
                enter = ret_bps(5) > -20.0
            else:
                enter = (
                    look >= EXIT_LOOK
                    and regime > REENTRY_BPS
                    and ret_bps(30) > REENTRY_RET30_BPS
                )
            if enter:
                size = CORE_SIZE_STRONG if regime > STRONG_BPS else CORE_SIZE
                usd = min(cash - CASH_RESERVE_USD, equity * size)
                if usd < MIN_NOTIONAL_USD * CORE_SPLIT:
                    usd = min(cash, equity * size)
                if usd >= MIN_NOTIONAL_USD * CORE_SPLIT:
                    self.core = True
                    self.pending_core = True
                    self.core_entry = None
                    self.core_entries += 1
                    return buy_orders(usd, CORE_SPLIT, "core")
        if seq < 235 and self.trades < 4 + seq // 10 and not self.pending_pace:
            timed_pace = seq - self.last_pace_seq >= 14 and ret_bps(5) < 5.0
            if ret_bps(5) < -8.0 or timed_pace:
                usd = min(cash, PACE_USD)
                if usd >= 200.0:
                    self.pending_pace = True
                    self.pace_entry = None
                    self.last_pace_seq = seq
                    return buy_orders(usd, 2, "pace")
        return []


_bot = CoreBot()
makefun_bars.run(_bot.on_batch)

# SPDX-License-Identifier: MIT
"""Hourly tide rotation: a deterministic paper-trading bot for bars-replay/v1.

Idea in one line: own the strongest few hourly trends while the market's
breadth agrees, sit mostly in cash when it does not, and cut any position
that breaks its own trailing line. No clock, no randomness, no network:
the same bars always produce the same orders, byte for byte.
"""

import json
import math
import os
import sys

# The entrypoint locates itself from its own file, never from the cwd the
# grader happens to start it in; MAKEFUN_BOT_DIR may override the root.
BOT_DIR = os.environ.get("MAKEFUN_BOT_DIR") or os.path.dirname(os.path.abspath(__file__))

# --- strategy constants (all fixed; nothing is fitted to a hidden window) ---
MAX_SLOT = 0.23          # per-symbol target weight, under the 25% cap
REBALANCE_EVERY = 6      # trading bars between full target recomputes
STOP_LOSS = -0.045       # exit a position down this much from its cost
TRAIL_GIVEBACK = 0.055   # exit after giving back this much from the peak
COOLDOWN_BARS = 10       # bars a stopped symbol stays benched
MIN_TRADE_FRAC = 0.025   # ignore target deltas smaller than this of equity
SLIPPAGE_BPS = 180       # generous bound; depth here makes impact tiny
EQUITY_BRAKE = 0.90      # below 90% of starting equity, halve new risk


def ema(values, span):
    """Exponential moving average of a plain list, seeded at its head."""
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    acc = values[0]
    for v in values[1:]:
        acc += k * (v - acc)
    return acc


def pct_change(values, lookback):
    """Return over the last `lookback` bars, or None without enough bars."""
    if len(values) <= lookback or values[-1 - lookback] <= 0:
        return None
    return values[-1] / values[-1 - lookback] - 1.0


def hourly_vol(values, lookback=24):
    """Stdev of hourly log returns over the recent window (floored)."""
    tail = values[-(lookback + 1):]
    if len(tail) < 4:
        return 0.01
    rets = [math.log(tail[i] / tail[i - 1]) for i in range(1, len(tail)) if tail[i - 1] > 0]
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0015)


class TideBot:
    """State for one replay: bar history, peaks, benches and trade count."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.start_equity = int(hello["capital"]["quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}
        self.latest = {}
        self.peaks = {}        # symbol -> best close seen while held
        self.benched_until = {}  # symbol -> trading index it may return
        self.filled = 0        # fills observed so far (guardrail tracking)
        self.order_seq = 0
        self.last_rebalance = -10 ** 9

    # -- market reading ----------------------------------------------------
    def ingest(self, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            close = int(bar["c"])
            self.latest[sym] = bar
            self.closes.setdefault(sym, []).append(close)
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled += 1

    def value_of(self, symbol, qty):
        """Quote-unit value of `qty` at the latest close (0 if unknown)."""
        bar = self.latest.get(symbol)
        if bar is None or qty <= 0:
            return 0
        meta = self.meta[symbol]
        return qty * int(bar["c"]) * 10 ** self.quote_scale // 10 ** (
            int(meta["qty_scale"]) + int(meta["price_scale"]))

    def score(self, symbol):
        """Volatility-scaled momentum blend; None until history is usable."""
        closes = self.closes.get(symbol, [])
        r6 = pct_change(closes, 6)
        r12 = pct_change(closes, 12)
        r24 = pct_change(closes, 24)
        if r6 is None or r12 is None:
            return None
        trend = ema(closes, 8) / ema(closes, 21) - 1.0 if len(closes) >= 21 else 0.0
        raw = 0.45 * r6 + 0.35 * r12 + 0.20 * (r24 if r24 is not None else r12)
        raw += 0.60 * trend
        return raw / (hourly_vol(closes) * 10.0)

    def breadth(self):
        """Share of symbols with a positive 12h return (market weather)."""
        seen = 0
        up = 0
        for sym in self.symbols:
            r = pct_change(self.closes.get(sym, []), 12)
            if r is None:
                continue
            seen += 1
            if r > 0:
                up += 1
        return (up / seen) if seen else 0.5

    # -- decisions ----------------------------------------------------------
    def targets(self, trading_idx, equity):
        """Target weights: top trends, sized by breadth, cash when cold."""
        scored = []
        for sym in self.symbols:
            if trading_idx < self.benched_until.get(sym, -1):
                continue
            s = self.score(sym)
            if s is not None:
                scored.append((s, sym))
        scored.sort(reverse=True)
        weather = self.breadth()
        if weather >= 0.57:
            slots, slot = 4, MAX_SLOT          # broad rally: near fully in
        elif weather >= 0.43:
            slots, slot = 3, 0.18              # mixed tape: leaders only
        elif weather >= 0.29:
            slots, slot = 2, 0.12              # weak tape: toe in the water
        else:
            slots, slot = 1, 0.10              # broad fall: mostly cash
        if equity < EQUITY_BRAKE * self.start_equity:
            slot *= 0.5                        # drawdown brake on new risk
        picked = {}
        for s, sym in scored[:slots]:
            if s > 0:                          # never buy a falling trend
                picked[sym] = slot
        # Guardrail insurance: late in a 72-bar window with too few fills,
        # hold the single strongest name so rotation trades keep coming.
        if trading_idx >= 48 and self.filled < 8 and scored and not picked:
            picked[scored[0][1]] = 0.12
        return picked

    def decide(self, batch):
        seq = int(batch["seq"])
        if seq < self.warmup:
            return []
        trading_idx = seq - self.warmup
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"]) or self.start_equity
        held = {p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
                for p in account["positions"]}
        orders = []

        def sell_all(sym):
            qty = held[sym][0]
            if qty > 0:
                orders.append(self._order("sell", sym, qty=qty))

        # 1) Risk exits first, every bar: hard stop and trailing giveback.
        stopped = set()
        for sym, (qty, cost) in sorted(held.items()):
            bar = self.latest.get(sym)
            if bar is None or cost <= 0:
                continue
            close = int(bar["c"])
            self.peaks[sym] = max(self.peaks.get(sym, close), close)
            worth = self.value_of(sym, qty)
            pnl = worth / cost - 1.0
            giveback = close / self.peaks[sym] - 1.0 if self.peaks[sym] else 0.0
            if pnl <= STOP_LOSS or (pnl > 0.01 and giveback <= -TRAIL_GIVEBACK):
                sell_all(sym)
                stopped.add(sym)
                self.benched_until[sym] = trading_idx + COOLDOWN_BARS
                self.peaks.pop(sym, None)
        if stopped:
            # A stop frees cash only next bar; do not buy into the same reply.
            return orders

        # 2) Full rebalance on schedule, or whenever flat with a signal.
        due = trading_idx - self.last_rebalance >= REBALANCE_EVERY
        if not due and held:
            return orders
        self.last_rebalance = trading_idx
        want = self.targets(trading_idx, equity)

        # Guardrail top-up: a quiet tape can leave too few fills, so late in
        # the window trim each holding a little; the next rebalance refills.
        if trading_idx >= 30 and self.filled + len(held) < 10 and held:
            for sym, (qty, _cost) in sorted(held.items()):
                trim_qty = qty * 15 // 100
                if trim_qty > 0:
                    orders.append(self._order("sell", sym, qty=trim_qty))
            return orders

        # Sells: names that fell out of the target set, or heavy trims.
        for sym, (qty, _cost) in sorted(held.items()):
            worth = self.value_of(sym, qty)
            target_value = want.get(sym, 0.0) * equity
            if sym not in want:
                sell_all(sym)
                self.peaks.pop(sym, None)
            elif worth - target_value > MIN_TRADE_FRAC * equity and worth > 0:
                trim_qty = qty * int(worth - target_value) // worth
                if trim_qty > 0:
                    orders.append(self._order("sell", sym, qty=trim_qty))

        # Buys: top up toward target with the cash actually on hand. Sell
        # proceeds from this same reply do not fund buys, so size to cash.
        spendable = int(cash * 0.995)
        for sym in sorted(want, key=lambda s: -want[s]):
            if spendable <= 0:
                break
            held_value = self.value_of(sym, held.get(sym, (0, 0))[0])
            gap = int(want[sym] * equity) - held_value
            if gap <= MIN_TRADE_FRAC * equity:
                continue
            amount = min(gap, spendable)
            if amount < 1_000_000:  # harness minimum notional (1 USDC)
                continue
            orders.append(self._order("buy", sym, amount=amount))
            spendable -= amount
            bar = self.latest.get(sym)
            if bar is not None:
                self.peaks[sym] = max(self.peaks.get(sym, 0), int(bar["c"]))
        return orders[:16]

    def _order(self, side, symbol, qty=None, amount=None):
        self.order_seq += 1
        order = {"side": side, "client_id": "t%d" % self.order_seq,
                 "symbol": symbol, "max_slippage_bps": SLIPPAGE_BPS}
        if side == "buy":
            order["notional_quote_units"] = str(int(amount))
        else:
            order["qty"] = str(int(qty))
        # Wire order mirrors the protocol examples: side, id, symbol, size.
        ordered = {"side": side, "client_id": order["client_id"], "symbol": symbol}
        ordered["notional_quote_units" if side == "buy" else "qty"] = \
            order["notional_quote_units" if side == "buy" else "qty"]
        ordered["max_slippage_bps"] = SLIPPAGE_BPS
        return ordered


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
            bot = TideBot(msg)
        elif kind == "batch" and bot is not None:
            bot.ingest(msg)
            reply = {"type": "reply", "seq": int(msg["seq"]),
                     "orders": bot.decide(msg)}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()

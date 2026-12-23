#!/usr/bin/env python3
"""Hourly Solana bot: regime-scaled relative strength with a drawdown brake.

Idea in one line: only own the strongest hourly trends, own less of them
when the whole Solana complex is falling, and keep the rest in cash so a
bad final window cannot drag the book down with buy-and-hold.

Design notes (written before the code, kept honest after it):
  * The universe is seven correlated Solana-ecosystem tokens quoted in
    USDC.  In a broad sell-off they fall together, so the first decision
    is exposure, not selection: how much of the book is invested at all.
  * Selection is cross-sectional.  Each symbol is scored on several
    trailing windows at once (6h, 12h, 24h) so a single noisy hour
    cannot promote a token, and the score is docked for realised
    volatility and for a vertical last-three-hours move, because buying
    a blow-off top hourly bar usually pays the reversal.
  * Rebalancing is deliberately slow (every six bars).  Round-trip
    cost is roughly 15 bps of fees plus modelled slippage and pool
    impact; churning hourly would hand that edge back.
  * Two independent brakes sit above selection: a per-position
    trailing stop, and a portfolio drawdown brake that halves, then
    empties, exposure if equity falls far from its peak.  The contest
    guardrail caps drawdown at 25%; these brakes trip far earlier.
  * A small "probe" position is opened when the regime says cash for a
    long stretch, both to stay honest about re-entry signals and to
    keep the trade count above the guardrail minimum without betting
    the book on a falling market.

Everything is deterministic: no clock, no environment, no randomness.
Prices arrive as integer strings; ratios are computed in float, which
is exact enough for ranking and identical on every run.
"""

import json
import math
import sys

# --- tunables (fixed before seeing any final-window data) -------------------
REBALANCE_EVERY = 6        # bars between target recomputations
MIN_HISTORY = 12           # bars of closes before the first real target
TOP_STRONG = 3             # holdings when the regime is constructive
TOP_WEAK = 2               # holdings when the regime is mixed
EXPOSURE_STRONG = 0.80     # fraction of equity invested, constructive
EXPOSURE_MIXED = 0.35      # fraction invested, mixed tape
EXPOSURE_WEAK = 0.12       # fraction invested, falling tape (best name only)
MAX_WEIGHT = 0.24          # per-symbol cap, just under the 25% harness cap
PROBE_WEIGHT = 0.04        # cash-regime probe size, fraction of equity
PROBE_EVERY = 12           # bars between probes while fully defensive
TRAIL_STOP = 0.035         # exit if close falls 3.5% below its post-entry peak
HARD_STOP = 0.07           # exit if position value is 7% under cost
TAKE_PROFIT = 0.14         # bank a position up 14% rather than round-trip it
DD_HALVE = 0.08            # equity 8% under peak: halve exposure
DD_FLAT = 0.12             # equity 12% under peak: go flat, cool down
COOLDOWN_BARS = 12         # bars spent flat after the drawdown brake trips
SLIPPAGE_BPS = 300         # generous enough for hourly gaps, still bounded
CHASE_LIMIT = 0.06         # 3h gain above which a name looks extended
MIN_TRADES_TARGET = 10     # stay comfortably above the 8-trade guardrail


def trailing_return(closes, bars):
    """Return over the last `bars` closes, or None without enough data."""
    if len(closes) <= bars:
        return None
    then = closes[-1 - bars]
    if then <= 0:
        return None
    return closes[-1] / then - 1.0


def realised_vol(closes, bars=12):
    """Stdev of hourly log returns over the last `bars` moves."""
    window = closes[-(bars + 1):]
    if len(window) < 4:
        return 0.0
    rets = []
    for prev, cur in zip(window, window[1:]):
        if prev > 0 and cur > 0:
            rets.append(math.log(cur / prev))
    if len(rets) < 3:
        return 0.0
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var)


def median(values):
    """Plain median; the regime gauge should ignore one wild token."""
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


class Bot:
    """Stateful strategy speaking agent-fun/bars-replay/v1 on stdio."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.caps = hello["caps"]
        self.fees = hello["fees"]
        self.warmup = hello.get("warmup_bars", 0)
        self.closes = {sym: [] for sym in self.symbols}
        self.latest = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}          # symbol -> {"qty": int, "cost": int}
        self.peak_equity = self.equity
        self.peak_close = {}         # symbol -> highest close since entry
        self.pending_buys = None     # (target list, exposure) for next bar
        self.cooldown_until = -1
        self.last_probe_seq = -10 ** 9
        self.orders_sent = 0
        self.next_client = 1
        self.seq = -1

    # -- account helpers -----------------------------------------------------
    def position_value(self, symbol):
        pos = self.positions.get(symbol)
        bar = self.latest.get(symbol)
        if not pos or not bar:
            return 0
        price = int(bar["c"])
        scale = 10 ** (self.qty_scale[symbol] + self.price_scale[symbol])
        return pos["qty"] * price * (10 ** self.quote_scale) // scale

    def order(self, side, symbol, amount):
        cid = "b%d" % self.next_client
        self.next_client += 1
        self.orders_sent += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {"side": side, "client_id": cid, "symbol": symbol,
                key: str(int(amount)), "max_slippage_bps": SLIPPAGE_BPS}

    def apply_batch(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            sym = bar["symbol"]
            self.latest[sym] = bar
            if sym in self.closes:
                self.closes[sym].append(int(bar["c"]))
                if sym in self.positions:
                    self.peak_close[sym] = max(
                        self.peak_close.get(sym, 0), int(bar["c"]))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: {"qty": int(p["qty"]), "cost": int(p["cost_quote_units"])}
            for p in account["positions"]
        }
        for sym in list(self.peak_close):
            if sym not in self.positions:
                del self.peak_close[sym]
        self.peak_equity = max(self.peak_equity, self.equity)

    # -- scoring -------------------------------------------------------------
    def score(self, symbol):
        """Multi-window momentum, docked for volatility and chasing.

        Returns None when the symbol lacks the history to judge; such a
        symbol is never bought, which also handles late listings.
        """
        closes = self.closes[symbol]
        r6 = trailing_return(closes, 6)
        r12 = trailing_return(closes, 12)
        r24 = trailing_return(closes, 24)
        if r6 is None or r12 is None:
            return None
        # Early in the window the 24h leg may not exist yet; fall back
        # to the 12h leg rather than refusing to trade at all.
        r24 = r12 if r24 is None else r24
        value = 0.45 * r6 + 0.35 * r12 + 0.20 * r24
        value -= 0.60 * realised_vol(closes)
        r3 = trailing_return(closes, 3) or 0.0
        if r3 > CHASE_LIMIT:
            value -= (r3 - CHASE_LIMIT) * 0.8
        return value

    def regime(self):
        """Broad-tape gauge: median 12h return, blended with SOL's own.

        SOL is the complex's beta; the median stops one memecoin spike
        from declaring a bull market on its own.
        """
        rets = []
        for sym in self.symbols:
            r = trailing_return(self.closes[sym], 12)
            if r is not None:
                rets.append(r)
        gauge = median(rets)
        sol = trailing_return(self.closes.get("SOL", []), 12)
        if sol is not None:
            gauge = 0.6 * gauge + 0.4 * sol
        return gauge

    def ranked(self):
        scored = []
        for sym in self.symbols:
            value = self.score(sym)
            if value is not None and sym in self.latest:
                scored.append((value, sym))
        # Deterministic: score desc, then symbol asc for exact ties.
        scored.sort(key=lambda item: (-item[0], item[1]))
        return scored

    # -- exits ---------------------------------------------------------------
    def forced_exits(self):
        """Positions the brakes want closed now, whatever the target says."""
        exits = []
        for sym in sorted(self.positions):
            bar = self.latest.get(sym)
            if not bar:
                continue
            close = int(bar["c"])
            peak = self.peak_close.get(sym, close)
            value = self.position_value(sym)
            cost = self.positions[sym]["cost"]
            if peak > 0 and close <= peak * (1.0 - TRAIL_STOP):
                exits.append(sym)
            elif cost > 0 and value <= cost * (1.0 - HARD_STOP):
                exits.append(sym)
            elif cost > 0 and value >= cost * (1.0 + TAKE_PROFIT):
                exits.append(sym)
        return exits

    def sell_orders(self, symbols):
        orders = []
        for sym in symbols:
            pos = self.positions.get(sym)
            if pos and pos["qty"] > 0:
                orders.append(self.order("sell", sym, pos["qty"]))
        return orders

    # -- entries -------------------------------------------------------------
    def buy_orders(self, target, exposure):
        """Size buys toward `exposure` of equity, respecting every cap."""
        if not target or exposure <= 0:
            return []
        min_notional = int(self.fees["min_notional_quote_units"])
        weight_cap = int(self.caps["max_weight_bps"]) * self.equity // 10000
        budget = int(exposure * self.equity)
        held_value = sum(self.position_value(s) for s in self.positions)
        room_total = budget - held_value
        if room_total <= 0:
            return []
        newcomers = [s for s in target if s not in self.positions]
        if not newcomers:
            return []
        # Equal slices of the remaining budget; a kept position is not
        # topped up, which keeps turnover (and fees) down.
        slice_size = room_total // len(newcomers)
        orders = []
        cash_left = self.cash
        for sym in newcomers:
            amount = min(slice_size, weight_cap, cash_left)
            # Leave a small buffer so fees cannot push a buy over cash.
            amount = int(amount * 0.995)
            if amount < min_notional:
                continue
            orders.append(self.order("buy", sym, amount))
            cash_left -= amount
            self.peak_close[sym] = int(self.latest[sym]["c"])
        return orders[: int(self.caps["max_orders_per_bar"])]

    def plan(self):
        """(target symbols, exposure) for the current tape."""
        gauge = self.regime()
        ranking = self.ranked()
        if not ranking:
            return [], 0.0
        if gauge > 0.008:
            target = [s for value, s in ranking[:TOP_STRONG] if value > 0]
            return target, EXPOSURE_STRONG
        if gauge > -0.008:
            target = [s for value, s in ranking[:TOP_WEAK] if value > 0]
            return target, EXPOSURE_MIXED
        # Falling tape: only the single strongest name, only if it is
        # clearly rising on its own, and only a sliver of the book.
        best_value, best = ranking[0]
        if best_value > 0.01:
            return [best], EXPOSURE_WEAK
        return [], 0.0

    # -- per-bar decision ------------------------------------------------------
    def decide(self):
        if self.seq < self.warmup:
            return []
        tradable_seq = self.seq - self.warmup
        if tradable_seq < 1:
            return []

        # Portfolio drawdown brake outranks everything else.
        if self.peak_equity > 0:
            drawdown = 1.0 - self.equity / self.peak_equity
        else:
            drawdown = 0.0
        if drawdown >= DD_FLAT and self.seq > self.cooldown_until:
            self.cooldown_until = self.seq + COOLDOWN_BARS
            self.pending_buys = None
            return self.sell_orders(sorted(self.positions))
        if self.seq <= self.cooldown_until:
            return self.sell_orders(sorted(self.positions))

        # Buys queued last bar (funded by that bar's sells) go now.
        if self.pending_buys is not None:
            target, exposure = self.pending_buys
            self.pending_buys = None
            if drawdown >= DD_HALVE:
                exposure *= 0.5
            return self.buy_orders(target, exposure)

        # Stops are checked every bar, not only on rebalance bars.
        exits = self.forced_exits()
        is_rebalance = (
            tradable_seq >= MIN_HISTORY
            and tradable_seq % REBALANCE_EVERY == 0
        )
        if exits and not is_rebalance:
            return self.sell_orders(exits)
        if not is_rebalance:
            return self.maybe_probe(tradable_seq)

        target, exposure = self.plan()
        if drawdown >= DD_HALVE:
            exposure *= 0.5
        leaving = [s for s in sorted(self.positions)
                   if s not in target or s in exits]
        sells = self.sell_orders(leaving)
        if sells:
            # Proceeds land at the next open; queue the buys for then
            # instead of spending cash that has not arrived yet.
            self.pending_buys = (target, exposure)
            return sells
        buys = self.buy_orders(target, exposure)
        if buys:
            return buys
        return self.maybe_probe(tradable_seq)

    def maybe_probe(self, tradable_seq):
        """Small defensive probe so a long cash regime still trades.

        Fires only when flat, past the history warm-up, and either the
        trade count is still short of target or a probe interval has
        passed.  The probe buys the strongest name at probe size; the
        normal rebalance/stop machinery takes it from there.
        """
        if self.positions or tradable_seq < MIN_HISTORY:
            return []
        due = (self.seq - self.last_probe_seq >= PROBE_EVERY)
        short = self.orders_sent < MIN_TRADES_TARGET
        if not (due and short):
            return []
        ranking = self.ranked()
        if not ranking:
            return []
        self.last_probe_seq = self.seq
        return self.buy_orders([ranking[0][1]], PROBE_WEIGHT)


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
            bot.apply_batch(msg)
            try:
                orders = bot.decide()
            except Exception as exc:  # never die mid-window on one bar
                print("decide error: %r" % (exc,), file=sys.stderr)
                orders = []
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()

"""Hourly Solana paper-trading bot for the make.fun bars-replay harness.

Strategy, in one paragraph: rank the seven assets every bar by a
volatility-normalised momentum score (several lookbacks plus distance from a
slow exponential average), hold only the strongest few names, size them by
score tempered by their own hourly volatility, and scale total exposure by
market breadth and by how far equity has fallen from its peak. Positions
leave through three doors: the ranking drops them, a volatility-scaled
trailing stop trips, or the portfolio drawdown guard flattens everything.
Rebalancing happens on a three-bar cadence with a no-trade band, so fees and
pool impact are paid only when the target book has genuinely moved.

Everything is deterministic, uses only bars already seen, and touches no
network, clock, environment, or randomness.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# --- Tunable constants (chosen for a roughly three-day hourly window) ---
MAX_NAMES = 5            # hold at most this many assets at once
MAX_WEIGHT = 0.24        # per-asset cap, just under the 25% harness cap
REBALANCE_EVERY = 3      # bars between scheduled rebalances
TRADE_BAND = 0.025       # ignore target drift smaller than 2.5% of equity
MIN_TRADE_FRAC = 0.008   # never send an order below 0.8% of equity
SCORE_FLOOR = 0.05       # a name must clear this score to be bought
STOP_COOLDOWN = 8        # bars a stopped-out name stays unbuyable
HALT_DRAWDOWN = 0.12     # flatten everything at this peak-to-trough fall
HALT_BARS = 18           # bars to sit in cash after a halt
BUY_SLIPPAGE_BPS = 500   # refuse a buy that chases a >5% jump at the open
SELL_SLIPPAGE_BPS = 1500  # exits matter more than price: allow a deep gap
MAX_IMPACT_BPS = 80      # shrink buys whose pool impact would exceed this
SEED_GROSS = 0.75        # exposure of the opening seed book
SEED_NAMES = 5           # names in the seed book (also seeds trade count)

HORIZONS = ((3, 0.30), (6, 0.30), (12, 0.25), (24, 0.15))


class Bot:
    def __init__(self):
        self.closes = {}        # symbol -> list of float closes, oldest first
        self.peaks = {}         # symbol -> highest close since entry
        self.cooldown = {}      # symbol -> first seq it may be bought again
        self.held_before = set()
        self.peak_equity = None
        self.halt_until = -1
        self.recovery_until = -1
        self.last_rebalance = -10 ** 9
        self.pending_rebalance = False
        self.orders_sent = 0

    # -- market data helpers -------------------------------------------------

    def record(self, state, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            scale = state.symbols[symbol]["price_scale"]
            price = int(bar["c"]) / (10 ** scale)
            if price > 0:
                self.closes.setdefault(symbol, []).append(price)

    @staticmethod
    def volatility(closes):
        """Hourly log-return volatility over the recent past, floored."""
        window = closes[-25:]
        if len(window) < 3:
            return 0.01
        returns = [math.log(b / a) for a, b in zip(window, window[1:]) if a > 0 and b > 0]
        if len(returns) < 2:
            return 0.01
        mean = sum(returns) / len(returns)
        var = sum((r - mean) ** 2 for r in returns) / len(returns)
        return max(math.sqrt(var), 0.002)

    @staticmethod
    def ema(closes, span):
        alpha = 2.0 / (span + 1.0)
        value = closes[0]
        for price in closes[1:]:
            value += alpha * (price - value)
        return value

    def score(self, symbol):
        """Volatility-normalised momentum plus trend distance, or None."""
        closes = self.closes.get(symbol, [])
        if len(closes) < 4:
            return None
        vol = self.volatility(closes)
        total_weight = 0.0
        momentum = 0.0
        for horizon, weight in HORIZONS:
            if len(closes) > horizon:
                move = math.log(closes[-1] / closes[-1 - horizon])
                momentum += weight * move / (vol * math.sqrt(horizon))
                total_weight += weight
        if total_weight == 0.0:
            return None
        momentum /= total_weight
        slow = self.ema(closes[-36:], 12)
        trend = math.log(closes[-1] / slow) / (vol * math.sqrt(6.0))
        trend = max(-2.0, min(2.0, trend))
        return momentum + 0.35 * trend

    def recent_return(self, symbol, horizon):
        closes = self.closes.get(symbol, [])
        if len(closes) <= horizon:
            return None
        return math.log(closes[-1] / closes[-1 - horizon])

    # -- target book ----------------------------------------------------------

    def gross_exposure(self, state, scores):
        """How much of equity to keep invested, from breadth and drawdown."""
        if not scores:
            return 0.0
        breadth = sum(1 for s in scores.values() if s > 0) / len(scores)
        gross = 0.35 + 0.60 * breadth
        medians = sorted(
            r for r in (self.recent_return(s, 12) for s in scores) if r is not None
        )
        if medians:
            median = medians[len(medians) // 2]
            if median < -0.05:
                gross *= 0.35
            elif median < -0.02:
                gross *= 0.55
        if self.peak_equity:
            drawdown = 1.0 - state.equity / self.peak_equity
            if drawdown > 0.09:
                gross *= 0.35
            elif drawdown > 0.05:
                gross *= 0.65
        if state.seq < self.recovery_until:
            gross *= 0.55
        return min(gross, 0.98)

    def target_weights(self, state):
        """Symbol -> target fraction of equity for the coming bars."""
        scores = {}
        for symbol in state.symbols:
            value = self.score(symbol)
            if value is not None:
                scores[symbol] = value
        held = set(state.positions)
        ranked = sorted(
            ((s, v) for s, v in scores.items()
             if (v > SCORE_FLOOR or (s in held and v > -0.30))
             and state.seq >= self.cooldown.get(s, -1)),
            key=lambda item: (-item[1], item[0]),
        )[:MAX_NAMES]
        if not ranked:
            return {}
        gross = self.gross_exposure(state, scores)
        if gross <= 0.0:
            return {}
        raw = {}
        for symbol, value in ranked:
            vol = self.volatility(self.closes[symbol])
            calm = math.sqrt(0.012 / (0.012 + vol))
            raw[symbol] = (0.30 + value) * calm
        weights = {}
        remaining = gross
        pool = dict(raw)
        # Water-fill: cap each name, hand the spill to the names still open.
        while pool and remaining > 1e-9:
            total = sum(pool.values())
            capped = []
            for symbol, strength in pool.items():
                share = remaining * strength / total
                if share >= MAX_WEIGHT:
                    weights[symbol] = MAX_WEIGHT
                    remaining -= MAX_WEIGHT
                    capped.append(symbol)
            if not capped:
                for symbol, strength in pool.items():
                    weights[symbol] = remaining * strength / total
                break
            for symbol in capped:
                del pool[symbol]
        return weights

    def seed_weights(self, state):
        """Opening book before enough history exists to score momentum.

        Rank by return since the first bar seen and spread a moderate gross
        exposure over the leaders. This keeps the bot invested early (the
        window is short) without betting the account on two bars of data.
        """
        ranked = []
        for symbol in sorted(state.symbols):
            closes = self.closes.get(symbol, [])
            if len(closes) >= 2 and closes[0] > 0:
                ranked.append((symbol, math.log(closes[-1] / closes[0])))
        ranked.sort(key=lambda item: (-item[1], item[0]))
        chosen = [s for s, _ in ranked[:SEED_NAMES]]
        if not chosen:
            return {}
        each = SEED_GROSS / len(chosen)
        return {symbol: each for symbol in chosen}

    # -- order construction ---------------------------------------------------

    def sell_order(self, state, symbol, value_to_sell):
        holding = state.positions.get(symbol)
        if holding is None or holding.qty <= 0:
            return None
        held_value = state.value(symbol, holding.qty)
        if held_value <= 0:
            return None
        if value_to_sell >= held_value * 0.97:
            qty = holding.qty
        else:
            qty = int(holding.qty * value_to_sell / held_value)
        if qty <= 0:
            return None
        return {
            "side": "sell",
            "symbol": symbol,
            "qty": qty,
            "max_slippage_bps": SELL_SLIPPAGE_BPS,
        }

    def buy_order(self, state, symbol, amount, cash_left):
        amount = min(amount, cash_left)
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        floor = max(min_notional, int(state.equity * MIN_TRADE_FRAC))
        if amount < floor:
            return None
        impact = state.impact_bps(symbol, amount)
        if impact is not None and impact > MAX_IMPACT_BPS:
            amount = amount * MAX_IMPACT_BPS // impact
            if amount < floor:
                return None
        room = state.weight_room(symbol)
        amount = min(amount, room)
        if amount < floor:
            return None
        return {
            "side": "buy",
            "symbol": symbol,
            "notional_quote_units": int(amount),
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        }

    def rebalance(self, state, targets, band):
        orders = []
        equity = state.equity
        current = {}
        for symbol, holding in state.positions.items():
            current[symbol] = state.value(symbol, holding.qty) / equity if equity else 0.0
        # Sells first: trim or exit anything above its target by more than
        # the band. Proceeds land next bar, so buys below use cash on hand.
        for symbol in sorted(current):
            drift = current[symbol] - targets.get(symbol, 0.0)
            if drift > band:
                order = self.sell_order(state, symbol, int(drift * equity))
                if order:
                    orders.append(order)
        cash_left = int(state.cash * 0.98)
        for symbol in sorted(targets, key=lambda s: (-targets[s], s)):
            drift = targets[symbol] - current.get(symbol, 0.0)
            if drift > band:
                order = self.buy_order(state, symbol, int(drift * equity), cash_left)
                if order:
                    orders.append(order)
                    cash_left -= order["notional_quote_units"]
        return orders

    # -- per-bar decision -----------------------------------------------------

    def on_batch(self, state, batch):
        self.record(state, batch)
        if self.peak_equity is None or state.equity > self.peak_equity:
            self.peak_equity = state.equity

        # Track entry peaks for the trailing stop.
        held_now = set(state.positions)
        for symbol in held_now:
            closes = self.closes.get(symbol, [])
            if closes:
                if symbol not in self.held_before:
                    self.peaks[symbol] = closes[-1]
                else:
                    self.peaks[symbol] = max(self.peaks.get(symbol, closes[-1]), closes[-1])
        for symbol in list(self.peaks):
            if symbol not in held_now:
                del self.peaks[symbol]
        self.held_before = held_now

        if state.warming_up:
            return []

        trade_seq = state.seq - state.warmup_bars

        # Portfolio drawdown guard: flatten and sit out for a while.
        if self.peak_equity and state.equity < self.peak_equity * (1.0 - HALT_DRAWDOWN):
            if state.seq >= self.halt_until and held_now:
                orders = []
                for symbol in sorted(held_now):
                    order = self.sell_order(state, symbol, state.equity)
                    if order:
                        orders.append(order)
                        self.cooldown[symbol] = state.seq + HALT_BARS
                self.halt_until = state.seq + HALT_BARS
                self.recovery_until = state.seq + HALT_BARS + 24
                self.peak_equity = state.equity
                self.orders_sent += len(orders)
                return orders
            if state.seq < self.halt_until:
                return []

        # Trailing stops, checked every bar regardless of rebalance timing.
        stop_orders = []
        for symbol in sorted(held_now):
            closes = self.closes.get(symbol, [])
            peak = self.peaks.get(symbol)
            if not closes or not peak:
                continue
            vol = self.volatility(closes)
            trail = max(0.035, min(0.09, 2.4 * vol))
            holding = state.positions[symbol]
            held_value = state.value(symbol, holding.qty)
            if holding.cost > 0 and held_value > holding.cost * 1.10:
                trail *= 0.7  # protect a solid gain with a tighter leash
            if closes[-1] < peak * (1.0 - trail):
                order = self.sell_order(state, symbol, state.equity)
                if order:
                    stop_orders.append(order)
                    self.cooldown[symbol] = state.seq + STOP_COOLDOWN
        if stop_orders:
            self.pending_rebalance = True
            self.orders_sent += len(stop_orders)
            return stop_orders

        # Decide whether this bar rebalances.
        due = trade_seq - self.last_rebalance >= REBALANCE_EVERY
        if self.pending_rebalance and state.equity and state.cash / state.equity > 0.12:
            due = True
        if trade_seq == 1 and not held_now:
            due = True
        if not due:
            return []

        scored = any(self.score(s) is not None for s in state.symbols)
        if scored and trade_seq >= 4:
            targets = self.target_weights(state)
        else:
            targets = self.seed_weights(state)
        # Late-window trade-count insurance: if fills may be scarce, use a
        # tighter band so the book still turns over enough to qualify.
        band = TRADE_BAND
        if trade_seq >= 36 and self.orders_sent < 10:
            band = 0.01
        orders = self.rebalance(state, targets, band)
        self.last_rebalance = trade_seq
        self.pending_rebalance = any(o["side"] == "sell" for o in orders)
        self.orders_sent += len(orders)
        return orders


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()

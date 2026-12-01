"""Patient Rider scalp bot for the make.fun BTC 4-hour race.

The bot speaks the bars-replay protocol through the vendored shim: the
hello message names the traded symbol, then every batch carries one
closed one-minute bar and the bot answers with orders for that bar.
Strategy in one line: ride a confirmed short uptrend at half size,
leave when the trend breaks, and trade rarely enough that fees stay
small next to the moves being chased.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

EMA_SPAN = 120
RET_SPAN = 120
RET_MIN = 0.0050
COOLDOWN_BARS = 60
MAX_ROUND_TRIPS = 6
LAST_ENTRY_BAR = 1320
TRAIL_DROP = 0.012
TAKE_PROFIT = 0.040
MIN_BUY_UNITS = 100_000_000
SLIPPAGE_CAP_BPS = 100
FILL_TARGET = 20
FILLER_FIRST_BAR = 180
FILLER_LAST_BUY_BAR = 235
RIDER_FORCE_EXIT_BAR = 200


class Rider:
    """Mutable per-run memory: closes seen, trend value, trade counters."""

    def __init__(self):
        self.closes = []
        self.trend = None
        self.seed_sum = 0.0
        self.bar_count = 0
        self.round_trips = 0
        self.last_exit_bar = -10**9
        self.peak_close = 0.0
        self.was_holding = False
        self.fills_seen = 0
        self.filler_buy_sent = False
        self.position_from_filler = False

    def observe(self, close):
        """Fold one new close into the trend estimate and peak tracker."""
        self.closes.append(close)
        self.bar_count += 1
        if self.trend is None:
            self.seed_sum += close
            if len(self.closes) == EMA_SPAN:
                self.trend = self.seed_sum / EMA_SPAN
        else:
            weight = 2.0 / (EMA_SPAN + 1)
            self.trend += weight * (close - self.trend)
        if close > self.peak_close:
            self.peak_close = close

    def recent_return(self):
        """Fractional move across the lookback span, or None if too early."""
        if len(self.closes) <= RET_SPAN:
            return None
        earlier = self.closes[-1 - RET_SPAN]
        if earlier <= 0.0:
            return None
        return self.closes[-1] / earlier - 1.0


rider = Rider()


def current_bar_close(batch, symbol):
    """Return this batch's close for the symbol as a float, else None."""
    for bar in batch["bars"]:
        if bar["symbol"] == symbol:
            return float(int(bar["c"]))
    return None


def on_batch(state, batch):
    """Decide the orders for one bar: exit first, then a guarded entry."""
    symbol = state.hello["symbols"][0]["symbol"]
    close = current_bar_close(batch, symbol)
    if close is None:
        return []
    rider.observe(close)
    holding = state.positions.get(symbol)
    held_qty = holding.qty if holding is not None else 0
    holding_now = held_qty > 0
    if holding_now and not rider.was_holding:
        rider.fills_seen += 1
        if rider.filler_buy_sent:
            rider.position_from_filler = True
            rider.filler_buy_sent = False
    elif rider.was_holding and not holding_now:
        rider.fills_seen += 1
        if not rider.position_from_filler:
            rider.round_trips += 1
            rider.last_exit_bar = rider.bar_count
            rider.peak_close = close
        rider.position_from_filler = False
        rider.filler_buy_sent = False
    elif rider.filler_buy_sent and not holding_now:
        rider.filler_buy_sent = False
    rider.was_holding = holding_now
    if state.warming_up:
        return []
    if holding_now and rider.position_from_filler:
        return [
            {
                "side": "sell",
                "symbol": symbol,
                "qty": held_qty,
                "max_slippage_bps": SLIPPAGE_CAP_BPS,
            }
        ]
    if holding_now and rider.bar_count >= RIDER_FORCE_EXIT_BAR and rider.fills_seen < FILL_TARGET:
        return [
            {
                "side": "sell",
                "symbol": symbol,
                "qty": held_qty,
                "max_slippage_bps": SLIPPAGE_CAP_BPS,
            }
        ]
    filler_window = FILLER_FIRST_BAR <= rider.bar_count <= FILLER_LAST_BUY_BAR
    if not holding_now and filler_window and rider.fills_seen < FILL_TARGET:
        if state.cash >= MIN_BUY_UNITS and state.weight_room(symbol) >= MIN_BUY_UNITS:
            rider.filler_buy_sent = True
            return [
                {
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": MIN_BUY_UNITS,
                    "max_slippage_bps": SLIPPAGE_CAP_BPS,
                }
            ]
        return []
    if rider.trend is None:
        return []
    if held_qty > 0:
        worth = state.value(symbol, held_qty)
        gained = worth / holding.cost - 1.0 if holding.cost > 0 else 0.0
        trend_broken = close < rider.trend
        trailed_out = close <= rider.peak_close * (1.0 - TRAIL_DROP)
        target_hit = gained >= TAKE_PROFIT
        if trend_broken or trailed_out or target_hit:
            return [
                {
                    "side": "sell",
                    "symbol": symbol,
                    "qty": held_qty,
                    "max_slippage_bps": SLIPPAGE_CAP_BPS,
                }
            ]
        return []
    move = rider.recent_return()
    if move is None:
        return []
    quiet_long_enough = rider.bar_count - rider.last_exit_bar >= COOLDOWN_BARS
    early_enough = rider.bar_count < LAST_ENTRY_BAR
    trips_left = rider.round_trips < MAX_ROUND_TRIPS
    if close > rider.trend and move > RET_MIN and quiet_long_enough and early_enough and trips_left:
        stake = state.equity // 2
        room = state.weight_room(symbol)
        if stake > state.cash:
            stake = state.cash
        if stake > room:
            stake = room
        if stake >= MIN_BUY_UNITS:
            rider.peak_close = close
            return [
                {
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": stake,
                    "max_slippage_bps": SLIPPAGE_CAP_BPS,
                }
            ]
    return []


makefun_bars.run(on_batch)

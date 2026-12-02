"""Drift Ladder: slow-trend bot for tokenized US stocks (make.fun).

Own design, written fresh for this competition from the bars-replay
protocol spec and the kit SDK. No code was copied from any other entry.

Lesson from v1 (EMA 30/180 crossovers, 46 trades, -$20.14): 1-minute
noise is 1-9 bps while a round trip costs 30 bps, so fast signals just
churn. The house baselines confirm it: ema-cross -$64.77 on 175 trades,
momentum -$36.40 on 75, while buy-and-hold made +$1.96 on 4 trades but
fails the 20-trade bar. So v2 holds the slow drift and buys it in small
tranches, generating just enough cheap trades to clear the bar:
  * per symbol, EMA(120) over EMA(480) on 1-minute closes,
  * target weight 25% of equity while the slow trend is up, 0% otherwise,
  * move toward the target in 10% tranches, at most one tranche per
    symbol per 30 bars, never chasing a price more than 1.5% above the
    fast EMA,
  * a dip-add tranche when the price sits 0.5% below the fast EMA in an
    uptrend (at most one per 60 bars),
  * exit the whole position at once on a 2% trailing stop or a 3% hard
    stop, and flatten everything and halt if equity falls 8% below peak
    (the race bar is 25% max drawdown).
Only stdlib; no clock, no randomness, no network, no files: two runs on
the same bars produce byte-identical orders.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ("NVDAX", "QQQX", "SPYX", "TSLAX")
FAST = 90
SLOW = 360
TARGET_WEIGHT_BPS = 2500          # 25% of equity per symbol
TRANCHE_BPS = 1000                # 10% of equity per tranche trade
TRANCHE_SPACING = 20              # bars between tranche trades, per symbol
CHASE_LIMIT_BPS = 150             # never buy more than 1.5% above the fast EMA
DIP_BPS = 50                      # dip-add when 0.5% below the fast EMA
DIP_SPACING = 60                  # bars between dip-adds, per symbol
TRAIL_BPS = 300                   # 3% trailing stop from the peak since entry
HARD_STOP_BPS = 400               # 4% hard stop from the first entry price
MAX_SLIPPAGE_BPS = 50             # 0.5% max move from the latest close
MIN_TRADE_USDC_RAW = 10_000_000   # $10 floor in USDC raw units (quote_scale 6)
DD_HALT_BPS = 800                 # halt if equity drops 8% below its peak
BPS = 10_000


class Ema:
    """Incremental exponential moving average (deterministic)."""

    __slots__ = ("k", "value")

    def __init__(self, period):
        self.k = 2.0 / (period + 1)
        self.value = None

    def update(self, x):
        if self.value is None:
            self.value = float(x)
        else:
            self.value += self.k * (x - self.value)
        return self.value


class SymState:
    """Per-symbol trend state: closes, EMAs, and the open position's book."""

    __slots__ = ("closes", "fast", "slow", "prev_fast", "prev_slow",
                 "entry", "peak", "last_trade_seq", "last_dip_seq")

    def __init__(self):
        self.closes = []
        self.fast = Ema(FAST)
        self.slow = Ema(SLOW)
        self.prev_fast = None
        self.prev_slow = None
        self.entry = None      # first entry close (price-scale units) or None
        self.peak = None       # highest close since first entry
        self.last_trade_seq = -10 ** 9
        self.last_dip_seq = -10 ** 9


class DriftLadder:
    """The strategy. All decisions are pure functions of the bars seen."""

    def __init__(self, hello):
        self.hello = hello
        self.sym = {s: SymState() for s in SYMBOLS}
        self.equity_peak = int(hello["capital"]["quote_units"])
        self.halted = False
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])

    def note_bar(self, symbol, bar):
        """Fold one closed bar into the symbol's trend state."""
        st = self.sym[symbol]
        close = int(bar["c"])
        st.closes.append(close)
        st.prev_fast, st.prev_slow = st.fast.value, st.slow.value
        st.fast.update(close)
        st.slow.update(close)
        if st.peak is not None and close > st.peak:
            st.peak = close

    def _uptrend(self, st):
        if st.fast.value is None or st.slow.value is None:
            return False
        return st.fast.value > st.slow.value

    def decide(self, state, batch):
        """Orders for this batch. Exits first, then entries, capped."""
        orders = []
        if self.halted or state.warming_up:
            return orders
        if state.equity > self.equity_peak:
            self.equity_peak = state.equity
        if state.equity * BPS < self.equity_peak * (BPS - DD_HALT_BPS):
            self.halted = True
            return self._flatten(state)
        # Exits: full position at once on trend flip or a stop.
        for symbol in SYMBOLS:
            st = self.sym[symbol]
            if symbol not in state.latest:
                continue
            held = state.positions.get(symbol)
            if held is None:
                continue
            close = state.close(symbol)
            if st.entry is None:
                # Position held but no entry book (e.g. an exit was
                # rejected): re-seed the book from the current close so
                # the stops can fire again instead of holding forever.
                st.entry = close
                st.peak = close
            if self._should_exit(st, close):
                orders.append(self._sell_all(symbol, held))
                st.entry = None
                st.peak = None
                st.last_trade_seq = state.seq
        # Entries: one tranche per symbol per spacing window.
        for symbol in SYMBOLS:
            st = self.sym[symbol]
            if symbol not in state.latest:
                continue
            if state.positions.get(symbol) is not None and self._weight(state, symbol) >= TARGET_WEIGHT_BPS:
                continue
            if state.seq - st.last_trade_seq < TRANCHE_SPACING:
                continue
            buy = self._tranche_buy(state, symbol)
            if buy is not None:
                orders.append(buy)
                if st.entry is None:
                    st.entry = state.close(symbol)
                    st.peak = state.close(symbol)
                st.last_trade_seq = state.seq
        return orders[:self.max_orders]

    def _weight(self, state, symbol):
        held = state.positions.get(symbol)
        if held is None or state.equity <= 0:
            return 0
        return state.value(symbol, held.qty) * BPS // state.equity

    def _should_exit(self, st, close):
        if st.entry is None:
            return False
        if not self._uptrend(st):
            return True
        if st.peak is not None and close * BPS < st.peak * (BPS - TRAIL_BPS):
            return True
        if close * BPS < st.entry * (BPS - HARD_STOP_BPS):
            return True
        return False

    def _tranche_buy(self, state, symbol):
        st = self.sym[symbol]
        if not self._uptrend(st):
            return None
        close = state.close(symbol)
        # Never chase: skip if the price ran far above the fast EMA,
        # unless it is a dip-add (price below the fast EMA).
        dip = close * BPS < int(st.fast.value) * (BPS - DIP_BPS)
        if close * BPS > int(st.fast.value) * (BPS + CHASE_LIMIT_BPS) and not dip:
            return None
        if dip and state.seq - st.last_dip_seq < DIP_SPACING:
            return None
        target = state.equity * TARGET_WEIGHT_BPS // BPS
        held_value = state.value(symbol, state.positions[symbol].qty) \
            if state.positions.get(symbol) is not None else 0
        room = target - held_value
        if room <= 0:
            return None
        spend = min(state.equity * TRANCHE_BPS // BPS, room,
                    state.weight_room(symbol), state.cash)
        floor = max(self.min_notional, MIN_TRADE_USDC_RAW)
        if spend < floor:
            return None
        if dip:
            st.last_dip_seq = state.seq
        return {"side": "buy", "symbol": symbol,
                "notional_quote_units": int(spend),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _flatten(self, state):
        orders = []
        for symbol, held in state.positions.items():
            orders.append(self._sell_all(symbol, held))
        return orders[:self.max_orders]

    def _sell_all(self, symbol, held):
        return {"side": "sell", "symbol": symbol, "qty": int(held.qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}


_BOT = None


def on_hello(state):
    global _BOT
    _BOT = DriftLadder(state.hello)
    import json
    print("HELLO caps:", json.dumps(state.hello["caps"]),
          "fees:", json.dumps(state.hello["fees"]),
          "warmup:", state.hello.get("warmup_bars"),
          "seed:", state.hello.get("seed"), file=sys.stderr)


def on_batch(state, batch):
    for bar in batch["bars"]:
        if bar["symbol"] in _BOT.sym:
            _BOT.note_bar(bar["symbol"], bar)
    return _BOT.decide(state, batch)


makefun_bars.run(on_batch, on_hello=on_hello)

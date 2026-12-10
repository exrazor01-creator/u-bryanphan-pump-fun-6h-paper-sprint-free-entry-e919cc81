"""Pump.fun 6h paper sprint bot: acceleration-confirmed VWAP breakout.

A curve that is about to run does not drift up smoothly: its tape suddenly
gets busy. Trade count in the last 60 slots jumps well above the count of
the 60 slots before it, while buyers keep paying up. This bot buys that
burst while it is still pushing new highs, and never buys the pullback
after it.

Entry, all on the curve's own trade tape (a curve becomes a candidate
once its tape holds 48 trades; the VWAP then averages up to 64):
  * price at least 8% above the volume-weighted average price of the last
    64 trades, while at or within 1% of the highest trade price of the
    last 300 slots;
  * trade acceleration of at least 1.4x (trades in the last 60 slots
    versus the 60 slots before them);
  * buy flow dominant: at least 80% of the last 32 trades' SOL is buys,
    from at least 5 distinct buyers, with net flow of at least 1.0 SOL;
  * curve young: 10 to 3600 slots since creation, holding 0.3 to 70 SOL
    of real reserves;
  * skip curves already 2.0x over their first tape trade.

Sizing scales with acceleration, 0.02 SOL for a just-passing 1.4x burst
up to 0.10 SOL for a 4.0x or stronger burst, always capped by the
harness's 1%-of-real-reserves order cap and by free cash.

Exits scale out: sell half the tokens at +15%, half of what is left at
+35%, the rest rides under a trailing stop (armed once the peak reaches
+12%, exits on a 6% giveback). Hard stop at -3%. Also exits on a 1.0+
SOL whale sell, when the tape goes quiet for 150 slots, or after 3600
slots held. One entry per curve, never re-entered.

Pure Python standard library. No clock, no randomness, no network, no
environment reads: every decision is a function of the batches the
harness sends, so the two graded executions produce byte-identical
action logs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot

LAMPORTS_PER_SOL = 1_000_000_000

# --- entry gates -----------------------------------------------------------
VWAP_TRADES = 64          # trades averaged into the VWAP
MIN_TAPE_TRADES = 48      # trades a tape must hold before it can trigger
FLOW_TRADES = 32          # trades averaged into the flow picture
TAPE_KEEP = 256           # trades kept per curve (oldest trimmed away)
BREAKOUT_ABOVE_VWAP = 1.08
NEAR_HIGH = 0.99          # price must sit within 1% of the recent high
HIGH_LOOKBACK_SLOTS = 300
ACCEL_FAST_SLOTS = 60
ACCEL_SLOW_SLOTS = 60
MIN_ACCEL = 1.4
ACCEL_FULL = 4.0          # acceleration at which sizing reaches its max
MIN_BUY_SHARE = 0.80
MIN_BUYERS = 5
MIN_NET_FLOW_SOL = 1.0
MIN_AGE_SLOTS = 10
MAX_AGE_SLOTS = 3600
MIN_REAL_SOL = 0.3
MAX_REAL_SOL = 70.0
MAX_RUNUP_VS_FIRST = 2.0

# --- sizing ----------------------------------------------------------------
MIN_STAKE_SOL = 0.02
MAX_STAKE_SOL = 0.10

# --- exits -----------------------------------------------------------------
SCALE_OUT_1 = 1.15        # sell half the tokens here
SCALE_OUT_2 = 1.35        # sell half of the rest here
TRAIL_ARM = 1.12          # peak must reach this before the trail arms
TRAIL_GIVEBACK = 0.06     # exit when price falls this far under the peak
HARD_STOP = 0.97          # exit everything at -3%
WHALE_SELL_SOL = 1.0
QUIET_SLOTS = 150
MAX_HOLD_SLOTS = 3600

SLIPPAGE_BPS = 500


def _price_from_reserves(quote_lamports, token_units):
    """SOL per token as a float; 0.0 when there is nothing to price."""
    if token_units <= 0:
        return 0.0
    return quote_lamports / token_units


class Tape:
    """The rolling trade record of one bonding curve.

    Parallel lists, oldest first, trimmed to TAPE_KEEP entries. The first
    trade's price is kept forever: it is the run-up reference even after
    the tape itself has been trimmed.
    """

    __slots__ = (
        "slots",
        "prices",
        "sols",
        "tokens",
        "buys",
        "users",
        "first_price",
        "birth_slot",
        "last_slot",
        "whale_slot",
    )

    def __init__(self):
        self.slots = []
        self.prices = []
        self.sols = []
        self.tokens = []
        self.buys = []
        self.users = []
        self.first_price = None
        self.birth_slot = None
        self.last_slot = None
        self.whale_slot = None

    def __len__(self):
        return len(self.slots)

    def add(self, slot, price, sol, tokens, is_buy, user):
        if self.first_price is None:
            self.first_price = price
        if self.birth_slot is None:
            self.birth_slot = slot
        self.slots.append(slot)
        self.prices.append(price)
        self.sols.append(sol)
        self.tokens.append(tokens)
        self.buys.append(is_buy)
        self.users.append(user)
        self.last_slot = slot
        if not is_buy and sol >= WHALE_SELL_SOL * LAMPORTS_PER_SOL:
            self.whale_slot = slot
        if len(self.slots) > TAPE_KEEP:
            cut = len(self.slots) - TAPE_KEEP
            self.slots = self.slots[cut:]
            self.prices = self.prices[cut:]
            self.sols = self.sols[cut:]
            self.tokens = self.tokens[cut:]
            self.buys = self.buys[cut:]
            self.users = self.users[cut:]

    def vwap(self, count):
        """Volume-weighted average trade price over the last `count` trades."""
        sols = self.sols[-count:]
        tokens = self.tokens[-count:]
        total_tokens = sum(tokens)
        if total_tokens <= 0:
            return 0.0
        return sum(sols) / total_tokens

    def flow(self, count):
        """Buy SOL, total SOL, net SOL and distinct buyers over the last trades."""
        sols = self.sols[-count:]
        buys = self.buys[-count:]
        users = self.users[-count:]
        buy_sol = 0
        total_sol = 0
        buyers = set()
        for sol, is_buy, user in zip(sols, buys, users):
            total_sol += sol
            if is_buy:
                buy_sol += sol
                buyers.add(user)
        return buy_sol, total_sol, 2 * buy_sol - total_sol, len(buyers)

    def high_since(self, now, lookback_slots):
        """Highest trade price in the last `lookback_slots` slots."""
        floor = now - lookback_slots
        best = 0.0
        for slot, price in zip(self.slots, self.prices):
            if slot > floor and price > best:
                best = price
        return best

    def count_since(self, now, lookback_slots):
        """Trades in the last `lookback_slots` slots."""
        floor = now - lookback_slots
        count = 0
        for slot in reversed(self.slots):
            if slot <= floor:
                break
            count += 1
        return count

    def count_between(self, now, near_slots, far_slots):
        """Trades in the window (now-far_slots, now-near_slots]."""
        low = now - far_slots
        high = now - near_slots
        count = 0
        for slot in reversed(self.slots):
            if slot <= low:
                break
            if slot <= high:
                count += 1
        return count

    def acceleration(self, now):
        """Recent trade rate over the earlier trade rate.

        Trades in the last ACCEL_FAST_SLOTS slots, per slot, divided by
        trades in the ACCEL_SLOW_SLOTS slots before them, per slot. A
        curve with no earlier trades scores its recent count, capped.
        """
        fast = self.count_since(now, ACCEL_FAST_SLOTS)
        slow = self.count_between(now, ACCEL_FAST_SLOTS, ACCEL_FAST_SLOTS + ACCEL_SLOW_SLOTS)
        if slow <= 0:
            return min(float(fast), ACCEL_FULL)
        rate = (fast / ACCEL_FAST_SLOTS) / (slow / ACCEL_SLOW_SLOTS)
        return min(rate, ACCEL_FULL)


class Book:
    """What the bot remembers about one open position."""

    __slots__ = ("entry_price", "peak_price", "entry_slot", "sold_first", "sold_second")

    def __init__(self, entry_price, entry_slot):
        self.entry_price = entry_price
        self.peak_price = entry_price
        self.entry_slot = entry_slot
        self.sold_first = False
        self.sold_second = False


def stake_for(accel):
    """Stake in lamports, growing with acceleration from 0.02 to 0.10 SOL."""
    span = ACCEL_FULL - MIN_ACCEL
    share = (accel - MIN_ACCEL) / span
    if share < 0.0:
        share = 0.0
    if share > 1.0:
        share = 1.0
    stake_sol = MIN_STAKE_SOL + (MAX_STAKE_SOL - MIN_STAKE_SOL) * share
    return int(stake_sol * LAMPORTS_PER_SOL)


class Engine:
    """One run of the strategy: tapes, books and the entered set."""

    def __init__(self):
        self.tapes = {}
        self.books = {}
        self.entered = set()
        self.touched = {}

    # -- folding the harness's batches --------------------------------------
    def note_events(self, batch):
        """Record this batch's events on the curves' tapes.

        Only the mints that traded this batch can have changed their
        entry picture, so they are remembered (in arrival order) as the
        entry candidates for this batch.
        """
        self.touched = {}
        for event in batch["events"]:
            kind = event["event"]
            mint = event["mint"]
            if kind == "TradeEvent":
                tape = self.tapes.get(mint)
                if tape is None:
                    tape = self.tapes[mint] = Tape()
                price = _price_from_reserves(
                    int(event["virtual_sol_reserves"]),
                    int(event["virtual_token_reserves"]),
                )
                tape.add(
                    int(event["slot"]),
                    price,
                    int(event["sol_amount"]),
                    int(event["token_amount"]),
                    bool(event["is_buy"]),
                    event["user"],
                )
                self.touched[mint] = True
            elif kind == "CreateEvent":
                tape = self.tapes.get(mint)
                if tape is None:
                    tape = self.tapes[mint] = Tape()
                if tape.birth_slot is None:
                    tape.birth_slot = int(event["slot"])

    # -- exits ---------------------------------------------------------------
    def exits(self, state, orders):
        """Decide sells for every open position. Returns the sell orders."""
        now = state.slot
        cap = state.hello["caps"]["max_orders_per_batch"]
        pending_sells = set()
        for pending in state.pending.values():
            if pending.order["side"] == "sell":
                pending_sells.add(pending.order["mint"])
        for mint, holding in state.positions.items():
            if len(orders) >= cap:
                break
            if mint in pending_sells:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.virtual_token_reserves <= 0:
                continue
            tokens = holding.token_amount
            if tokens <= 0:
                continue
            book = self.books.get(mint)
            if book is None:
                entry_price = holding.cost_lamports / tokens
                book = self.books[mint] = Book(entry_price, now)
            price = _price_from_reserves(
                curve.virtual_quote_reserves, curve.virtual_token_reserves
            )
            if price <= 0.0:
                continue
            if price > book.peak_price:
                book.peak_price = price
            tape = self.tapes.get(mint)

            full_exit = False
            if price <= book.entry_price * HARD_STOP:
                full_exit = True
            elif (
                book.peak_price >= book.entry_price * TRAIL_ARM
                and price <= book.peak_price * (1.0 - TRAIL_GIVEBACK)
            ):
                full_exit = True
            elif (
                tape is not None
                and tape.whale_slot is not None
                and tape.whale_slot >= book.entry_slot
            ):
                full_exit = True
            elif tape is not None and now - tape.last_slot >= QUIET_SLOTS:
                full_exit = True
            elif now - book.entry_slot >= MAX_HOLD_SLOTS:
                full_exit = True
            if full_exit:
                orders.append(
                    {
                        "side": "sell",
                        "mint": mint,
                        "token_amount": tokens,
                        "max_slippage_bps": SLIPPAGE_BPS,
                    }
                )
                continue
            if not book.sold_first and price >= book.entry_price * SCALE_OUT_1:
                half = tokens // 2
                if half > 0:
                    orders.append(
                        {
                            "side": "sell",
                            "mint": mint,
                            "token_amount": half,
                            "max_slippage_bps": SLIPPAGE_BPS,
                        }
                    )
                    book.sold_first = True
            elif not book.sold_second and price >= book.entry_price * SCALE_OUT_2:
                half = tokens // 2
                if half > 0:
                    orders.append(
                        {
                            "side": "sell",
                            "mint": mint,
                            "token_amount": half,
                            "max_slippage_bps": SLIPPAGE_BPS,
                        }
                    )
                    book.sold_second = True
        for mint in list(self.books):
            if mint not in state.positions:
                del self.books[mint]
        return orders

    # -- entries -------------------------------------------------------------
    def entries(self, state, orders):
        """Decide buys among the curves that traded this batch."""
        now = state.slot
        cap = state.hello["caps"]["max_orders_per_batch"]
        max_open = state.hello["caps"]["max_open_positions"]
        committed = state.committed_position_count()
        pending_buys = set()
        for pending in state.pending.values():
            if pending.order["side"] == "buy":
                pending_buys.add(pending.order["mint"])
        free_cash = state.free_cash_lamports()
        fee = state.tx_fee_lamports()
        spent = 0
        for mint in self.touched:
            if len(orders) >= cap:
                break
            if committed >= max_open:
                break
            if mint in self.entered or mint in state.positions:
                continue
            if mint in pending_buys:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            tape = self.tapes.get(mint)
            if tape is None or len(tape) < MIN_TAPE_TRADES:
                continue
            if tape.first_price is None or tape.first_price <= 0.0:
                continue
            birth = tape.birth_slot
            if birth is None and curve.created_slot is not None:
                birth = curve.created_slot
            if birth is None:
                continue
            age = now - birth
            if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
                continue
            real_sol = curve.real_quote_reserves / LAMPORTS_PER_SOL
            if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
                continue
            if curve.virtual_token_reserves <= 0:
                continue
            price = _price_from_reserves(
                curve.virtual_quote_reserves, curve.virtual_token_reserves
            )
            if price <= 0.0:
                continue
            if price >= MAX_RUNUP_VS_FIRST * tape.first_price:
                continue
            vwap = tape.vwap(VWAP_TRADES)
            if vwap <= 0.0 or price < BREAKOUT_ABOVE_VWAP * vwap:
                continue
            recent_high = tape.high_since(now, HIGH_LOOKBACK_SLOTS)
            if recent_high <= 0.0 or price < NEAR_HIGH * recent_high:
                continue
            accel = tape.acceleration(now)
            if accel < MIN_ACCEL:
                continue
            buy_sol, total_sol, net_sol, buyers = tape.flow(FLOW_TRADES)
            if total_sol <= 0 or buy_sol < MIN_BUY_SHARE * total_sol:
                continue
            if buyers < MIN_BUYERS:
                continue
            if net_sol < MIN_NET_FLOW_SOL * LAMPORTS_PER_SOL:
                continue
            stake = stake_for(accel)
            reserve_cap = state.max_buy_lamports(mint)
            if reserve_cap > 0:
                stake = min(stake, reserve_cap)
            room = free_cash - spent - 3 * fee
            stake = min(stake, room)
            if stake < int(MIN_STAKE_SOL * LAMPORTS_PER_SOL):
                continue
            orders.append(
                {
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": stake,
                    "max_slippage_bps": SLIPPAGE_BPS,
                }
            )
            self.entered.add(mint)
            committed += 1
            spent += stake + fee
        return orders


ENGINE = None


def on_hello(state):
    global ENGINE
    ENGINE = Engine()


def on_batch(state, batch):
    ENGINE.note_events(batch)
    orders = []
    ENGINE.exits(state, orders)
    ENGINE.entries(state, orders)
    return orders


def on_done(state, done):
    cash_sol = state.cash / LAMPORTS_PER_SOL
    held = len(state.positions)
    print(
        "done: cash %.4f SOL, %d open positions, %d curves entered"
        % (cash_sol, held, len(ENGINE.entered)),
        file=sys.stderr,
    )


makefun_bot.run(on_batch, on_hello=on_hello, on_done=on_done)

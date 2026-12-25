"""Tidepool Ladder: a crowd-dip pyramid bot for the pumpfun-replay harness.

The hello message fixes the caps and fees; after that every batch carries
the slot's events, marks and fills, and this bot answers each batch with
a list of orders for that slot.  The idea is simple and mechanical:

* Watch every bonding curve from its first trade.  A curve becomes
  interesting only once a real crowd has shown up and is still
  arriving (distinct buyers, several of them brand new), real SOL
  reserves are deep and near their peak, the price has pulled back
  from a recent peak, and buy flow already dominates the last few
  hundred slots -- a proven coin whose dip is being bought, not a
  falling knife being caught.
* Enter near the per-order cap, then ladder more orders in only
  pyramid-style into strength: each new rung needs price stepping up
  from the last rung and the position in profit.  Never average down;
  losers stay at their first small rung.
* Bank profits in tiers as the position's value climbs over its cost,
  trail the remainder once it has run, cut mechanically at a tight
  stop, and leave stale or quiet curves on a slot timer so the five
  position slots keep rotating.

Everything is deterministic: no clock, no randomness, no environment.
State is rebuilt purely from the hello and the batches that follow it.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Slot clock: roughly 16-17k slots per hour on this chain, so the
# six-hour final window spans about 100k slots.  All ages below are in
# slots; a position is meant to live tens of minutes, not hours, so
# that five slots rotate through far more than the 20 round trips the
# guardrails demand.

# --- entry gate: what counts as a proven curve in a dip -------------------
MIN_BUYERS = 15            # distinct buyer wallets seen on the curve
MIN_REAL_SOL = 10.0        # real quote reserves, lower bound
MAX_REAL_SOL = 90.0        # above this the curve is nearly graduated
MIN_PEAK_REAL_SOL = 12.0   # the crowd once pushed reserves at least here
DIP_MIN = 0.06             # price at least this far below its peak
DIP_MAX = 0.35             # deeper than this is a collapse, not a dip
MIN_TRADES = 40
RECENT_SLOTS = 350         # window for the buy/sell flow check
MIN_RECENT_BUY_SHARE = 0.78
PEAK_MAX_AGE_SLOTS = 5000  # a peak older than this is stale history
RESERVE_FLOOR_FRAC = 0.80  # reserves still at least this share of peak

# --- sizing / ladder -------------------------------------------------------
POSITION_TARGET_FRAC = 0.45   # of estimated equity, per mint
EXPOSURE_CAP_FRAC = 0.95      # of estimated equity, all mints together
ADD_GAP_SLOTS = 8            # minimum slots between ladder rungs
ADD_MIN_STEP = 1.04          # price must step up this much per new rung
CAP_USE_FRAC = 0.85           # stay under the order cap as reserves move
CASH_KEEP_LAMPORTS = SOL // 7
# Two slots of latency on a bonding curve can move price a long way;
# tight slippage just turns dip entries into rejected orders.
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 3000

# --- exits -----------------------------------------------------------------
STOP_RATIO = 0.92          # value/cost at or below this: cut, no averaging down
BROKEN_PEAK_FRAC = 0.55    # price below this share of peak and losing: cut
TIER1_RATIO, TIER1_SELL = 1.22, 0.50
TIER2_RATIO, TIER2_SELL = 1.45, 0.50
MOON_RATIO, MOON_SELL = 2.2, 0.60
TRAIL_ARM_RATIO = 1.12     # trailing exit arms once value/cost reaches this
TRAIL_KEEP_FRAC = 0.90     # sell all if ratio falls to this share of its peak
STALE_AGE_SLOTS = 2200     # older than this and barely green: leave
STALE_MIN_RATIO = 1.10
MAX_AGE_SLOTS = 4500      # hard time stop whatever the ratio
QUIET_SLOTS = 1500         # no trades on the curve for this long: leave
REENTRY_COOLDOWN_SLOTS = 300

# --- window shape ----------------------------------------------------------
# Guardrail insurance: if round trips are behind schedule well into the
# window, loosen the gate so the 20-mint minimum is never in doubt.
LOOSEN_AFTER_SLOTS = 85000
LOOSE_MIN_BUYERS = 15
LOOSE_MIN_REAL_SOL = 10.0
LOOSE_DIP_MIN = 0.06
# Crowd velocity: distinct wallets whose first buy on this curve is
# recent.  A dip with fresh wallets still arriving is a different
# animal from a dip where the same crowd is leaving.
MIN_RECENT_BUYERS = 8
RECENT_BUYER_SLOTS = 1500


class CurveWatch:
    """Per-mint memory built from the batch event stream."""

    __slots__ = (
        "buyers", "buyer_first", "peak_price", "peak_slot", "peak_real", "last_price",
        "last_slot", "first_slot", "trades", "recent",
    )

    def __init__(self, slot):
        self.buyers = set()
        self.buyer_first = {}
        self.peak_price = 0.0
        self.peak_slot = slot
        self.peak_real = 0
        self.last_price = 0.0
        self.last_slot = slot
        self.first_slot = slot
        self.trades = 0
        self.recent = deque()  # (slot, is_buy, sol_lamports)


class PositionMeta:
    """Ladder bookkeeping for one held mint."""

    __slots__ = (
        "entry_slot", "last_buy_slot", "last_buy_price", "rungs",
        "peak_ratio", "banked_tier1", "banked_tier2", "banked_moon", "loose",
    )

    def __init__(self, slot, price):
        self.entry_slot = slot
        self.last_buy_slot = slot
        self.last_buy_price = price
        self.rungs = 1
        self.peak_ratio = 1.0
        self.banked_tier1 = False
        self.banked_tier2 = False
        self.banked_moon = False
        self.loose = False


watches = {}          # mint -> CurveWatch
metas = {}            # mint -> PositionMeta
cooldown_until = {}   # mint -> slot
bought_mints = set()
sold_mints = set()
first_slot = None


def _int_field(event, *names):
    for name in names:
        value = event.get(name)
        if value is not None:
            return int(value)
    return 0


def _price(virtual_quote, virtual_token):
    if virtual_token <= 0:
        return 0.0
    return virtual_quote / virtual_token


def observe_batch(state, batch):
    """Fold this batch's events into the per-mint watches."""
    slot = batch["slot"]
    touched = []
    for event in batch["events"]:
        mint = event["mint"]
        watch = watches.get(mint)
        if watch is None:
            watch = CurveWatch(slot)
            watches[mint] = watch
        kind = event["event"]
        if kind == "TradeEvent":
            vq = _int_field(event, "virtual_quote_reserves", "virtual_sol_reserves")
            vt = _int_field(event, "virtual_token_reserves")
            real = _int_field(event, "real_quote_reserves", "real_sol_reserves")
            price = _price(vq, vt)
            watch.trades += 1
            watch.last_slot = slot
            if price > 0:
                watch.last_price = price
                if price > watch.peak_price:
                    watch.peak_price = price
                    watch.peak_slot = slot
            if real > watch.peak_real:
                watch.peak_real = real
            sol_amount = _int_field(event, "sol_amount", "quote_amount")
            is_buy = bool(event.get("is_buy"))
            if is_buy and event.get("user"):
                if event["user"] not in watch.buyers:
                    watch.buyers.add(event["user"])
                    watch.buyer_first[event["user"]] = slot
            watch.recent.append((slot, is_buy, sol_amount))
            while watch.recent and watch.recent[0][0] < slot - RECENT_SLOTS:
                watch.recent.popleft()
            touched.append(mint)
        elif kind == "CreateEvent":
            vq = _int_field(event, "virtual_quote_reserves", "virtual_sol_reserves")
            vt = _int_field(event, "virtual_token_reserves")
            price = _price(vq, vt)
            if price > 0 and watch.last_price == 0.0:
                watch.last_price = price
                watch.peak_price = price
                watch.peak_slot = slot
    return touched


def recent_buy_share(watch):
    buy = 0
    sell = 0
    for _slot, is_buy, amount in watch.recent:
        if is_buy:
            buy += amount
        else:
            sell += amount
    total = buy + sell
    if total <= 0:
        return 0.0
    return buy / total


def position_value(state, mint, holding):
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0:
        return holding.cost_lamports
    return int(holding.token_amount * curve.virtual_quote_reserves
               / curve.virtual_token_reserves)


def estimated_equity(state):
    equity = state.cash
    for mint, holding in state.positions.items():
        equity += position_value(state, mint, holding)
    return max(equity, 1)


def dip_of(watch):
    if watch.peak_price <= 0 or watch.last_price <= 0:
        return 0.0
    return 1.0 - watch.last_price / watch.peak_price


def gate_passes(watch, slot, loose, real):
    """Is this curve a crowd-proven dip worth a fresh ladder?

    ``real`` is the curve's current real quote reserves in lamports,
    read by the caller from the batch state.
    """
    min_buyers = LOOSE_MIN_BUYERS if loose else MIN_BUYERS
    min_real = (LOOSE_MIN_REAL_SOL if loose else MIN_REAL_SOL) * SOL
    dip_min = LOOSE_DIP_MIN if loose else DIP_MIN
    if len(watch.buyers) < min_buyers:
        return False
    if real < min_real or real > MAX_REAL_SOL * SOL:
        return False
    if watch.peak_real < MIN_PEAK_REAL_SOL * SOL and not loose:
        return False
    floor = 0.60 if loose else RESERVE_FLOOR_FRAC
    if real < floor * watch.peak_real:
        return False
    if watch.trades < MIN_TRADES:
        return False
    if slot - watch.peak_slot > (12000 if loose else PEAK_MAX_AGE_SLOTS):
        return False
    dip = dip_of(watch)
    if dip < dip_min or dip > DIP_MAX:
        return False
    if recent_buy_share(watch) < (0.60 if loose else MIN_RECENT_BUY_SHARE):
        return False
    if MIN_RECENT_BUYERS:
        fresh = sum(
            1 for first in watch.buyer_first.values()
            if slot - first <= RECENT_BUYER_SLOTS
        )
        if fresh < (3 if loose else MIN_RECENT_BUYERS):
            return False
    return True


def sell_order(mint, tokens):
    sold_mints.add(mint)
    return {
        "side": "sell",
        "mint": mint,
        "token_amount": max(int(tokens), 1),
        "max_slippage_bps": SELL_SLIPPAGE_BPS,
    }


def exit_orders(state, slot, pending_mints):
    """Tiered banking, trailing, and mechanical cuts for held mints."""
    orders = []
    for mint in sorted(state.positions):
        if mint in pending_mints:
            continue
        holding = state.positions[mint]
        watch = watches.get(mint)
        meta = metas.get(mint)
        if meta is None:
            meta = PositionMeta(slot, watch.last_price if watch else 0.0)
            metas[mint] = meta
        curve = state.curves.get(mint)
        if curve is not None and curve.complete:
            continue
        value = position_value(state, mint, holding)
        ratio = value / holding.cost_lamports if holding.cost_lamports else 1.0
        if ratio > meta.peak_ratio:
            meta.peak_ratio = ratio
        age = slot - meta.entry_slot
        quiet = watch is not None and slot - watch.last_slot > QUIET_SLOTS
        broken = (
            watch is not None
            and watch.peak_price > 0
            and watch.last_price < BROKEN_PEAK_FRAC * watch.peak_price
            and ratio < 0.85
        )
        cut = (
            (ratio <= STOP_RATIO)
            or broken
            or age > MAX_AGE_SLOTS
            or (age > STALE_AGE_SLOTS and ratio < STALE_MIN_RATIO)
            or quiet
            or (
                meta.peak_ratio >= TRAIL_ARM_RATIO
                and ratio <= meta.peak_ratio * TRAIL_KEEP_FRAC
            )
        )
        if cut:
            orders.append(sell_order(mint, holding.token_amount))
            cooldown_until[mint] = slot + REENTRY_COOLDOWN_SLOTS
            metas.pop(mint, None)
            continue
        # Bank in tiers on the way up; the rest keeps riding the ladder.
        if ratio >= MOON_RATIO and not meta.banked_moon:
            meta.banked_moon = True
            meta.banked_tier1 = meta.banked_tier2 = True
            orders.append(sell_order(mint, holding.token_amount * MOON_SELL))
        elif ratio >= TIER2_RATIO and not meta.banked_tier2:
            meta.banked_tier2 = True
            meta.banked_tier1 = True
            orders.append(sell_order(mint, holding.token_amount * TIER2_SELL))
        elif ratio >= TIER1_RATIO and not meta.banked_tier1:
            meta.banked_tier1 = True
            orders.append(sell_order(mint, holding.token_amount * TIER1_SELL))
    return orders


def buy_orders(state, batch, touched, pending_mints, orders_so_far):
    """Ladder adds for held mints, then fresh entries from this batch."""
    slot = batch["slot"]
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    equity = estimated_equity(state)
    orders = []
    spent = 0

    def try_buy(mint, amount):
        nonlocal free, spent
        if len(orders) + orders_so_far >= max_orders:
            return False
        if amount <= 0 or free - amount - tx < CASH_KEEP_LAMPORTS:
            return False
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": int(amount),
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        free -= amount + tx
        spent += amount
        bought_mints.add(mint)
        return True

    exposure = sum(
        position_value(state, m, h) for m, h in state.positions.items()
    )
    exposure_room = int(equity * EXPOSURE_CAP_FRAC) - exposure

    # 1) Ladder rungs on positions already held.
    for mint in sorted(state.positions):
        if mint in pending_mints or exposure_room <= 0:
            continue
        meta = metas.get(mint)
        watch = watches.get(mint)
        if meta is None or watch is None or watch.last_price <= 0:
            continue
        if meta.loose:
            continue  # guardrail filler: never ladder it up
        holding = state.positions[mint]
        if holding.cost_lamports >= equity * POSITION_TARGET_FRAC:
            continue
        if slot - meta.last_buy_slot < ADD_GAP_SLOTS:
            continue
        dip = dip_of(watch)
        if dip > DIP_MAX + 0.08:
            continue  # falling knife territory; exits handle it
        value_now = position_value(state, mint, holding)
        ratio_now = (
            value_now / holding.cost_lamports if holding.cost_lamports else 1.0
        )
        # Pyramid up, never average down: a new rung is earned only by
        # the bounce actually happening -- price above the last rung
        # and the position in profit.  Losers stay at their first,
        # small rung and meet the tight stop; winners grow.
        if watch.last_price < meta.last_buy_price * ADD_MIN_STEP:
            continue
        if ratio_now < 1.03:
            continue
        amount = min(int(state.max_buy_lamports(mint) * CAP_USE_FRAC), exposure_room)
        if amount < SOL // 50:
            continue
        if try_buy(mint, amount):
            meta.rungs += 1
            meta.last_buy_slot = slot
            meta.last_buy_price = watch.last_price
            exposure_room -= amount

    # 2) Fresh ladders, best crowd-dip candidates first.
    committed = state.committed_position_count()
    # Positions we are about to exit still count this batch; be safe.
    slots_open = caps["max_open_positions"] - committed
    if slots_open <= 0:
        return orders
    round_trips = len(bought_mints & sold_mints)
    loose = (
        first_slot is not None
        and slot - first_slot > LOOSEN_AFTER_SLOTS
        and round_trips < 20
    )
    candidates = []
    seen = set()
    for mint in touched:
        if mint in seen or mint in state.positions or mint in pending_mints:
            continue
        seen.add(mint)
        if cooldown_until.get(mint, 0) > slot:
            continue
        watch = watches[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if not gate_passes(watch, slot, loose, curve.real_quote_reserves):
            continue
        # Rank: breadth of crowd first, then depth of dip, then reserves.
        score = (len(watch.buyers), dip_of(watch), curve.real_quote_reserves)
        candidates.append((score, mint))
    candidates.sort(key=lambda item: (tuple(-v for v in item[0]), item[1]))
    for _score, mint in candidates:
        if slots_open <= 0 or exposure_room <= 0:
            break
        watch = watches[mint]
        amount = min(int(state.max_buy_lamports(mint) * CAP_USE_FRAC), exposure_room)
        if loose:
            # Guardrail filler trades stay tiny: they exist to reach
            # the round-trip count, not to bet the bankroll.
            amount = min(amount, SOL // 16)
        if amount < SOL // 20:  # keep round trips well over the 0.01 floor
            continue
        if try_buy(mint, amount):
            metas[mint] = PositionMeta(slot, watch.last_price)
            metas[mint].loose = loose
            slots_open -= 1
            exposure_room -= amount
    return orders


def prune_watches(state, slot):
    """Drop watches for curves long quiet and not held, to bound memory."""
    if slot % 2000 != 0:
        return
    stale = [
        mint for mint, watch in watches.items()
        if mint not in state.positions and slot - watch.last_slot > 20000
    ]
    for mint in stale:
        del watches[mint]


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    touched = observe_batch(state, batch)
    # Drop metas for mints no longer held (flattened or completed).
    for mint in list(metas):
        if mint not in state.positions and mint not in bought_mints:
            del metas[mint]
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    orders = exit_orders(state, slot, pending_mints)
    orders.extend(buy_orders(state, batch, touched, pending_mints, len(orders)))
    prune_watches(state, slot)
    return orders[: state.hello["caps"]["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)

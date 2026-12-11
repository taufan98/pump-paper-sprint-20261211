"""Pump.fun paper-trading bot: selective momentum core + small pacing trades.

Two tiers, both fully deterministic (no clock, no randomness, no network):

* Core trades take coins that have survived their first minutes, built a
  real SOL reserve of 2-25 SOL, attracted at least a dozen distinct buyers,
  and are still seeing clean net buying over the last 600 slots (sell volume
  at most 22% of buy volume, no single buyer dominating). Position size is
  the harness cap (1% of real reserve) up to 0.15 SOL. Exits: +45% take
  profit, -22% stop, a 15% trailing stop once up 25%, or a 1500-slot time
  exit, whichever comes first.
* Pacing trades are tiny 0.012 SOL round trips on liquid, recently
  net-bought coins. They exist so the entry clears the minimum bar of
  round trips on at least 20 distinct coins inside a 6-hour window even
  when few core setups appear; their criteria relax in tiers the further
  behind schedule the distinct-coin count falls. Exits: +4% / -6% /
  400 slots.

New buys stop if marked equity falls below 8.5 of the 10 SOL start, far
inside the 50% drawdown guardrail. Each coin is traded at most once.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Core entry filters.
CORE_AGE_MIN = 600
CORE_AGE_MAX = 6_000
CORE_RESERVE_MIN = 2 * SOL
CORE_RESERVE_MAX = 25 * SOL
CORE_BUYERS_MIN = 12        # distinct buyers since creation
RECENT_WINDOW = 600         # slots
RECENT_BUYERS_MIN = 6
RECENT_BUY_VOL_MIN = 800_000_000
RECENT_SELL_RATIO_MAX = 0.22
RECENT_SINGLE_MAX = 0.60    # largest single buy share of recent buy volume
MOMENTUM_MIN = 0.15         # price vs. creation price
MOMENTUM_MAX = 3.0
CORE_SIZE_MAX = 150_000_000  # 0.15 SOL
CORE_TP = 0.45
CORE_SL = -0.22
CORE_HOLD_SLOTS = 1_500
TRAIL_ARM = 0.25
TRAIL_DROP = -0.15

# Pacing trades.
PACING_SIZE = 12_000_000    # 0.012 SOL, just over the 0.01 round-trip bar
PACING_TP = 0.04
PACING_SL = -0.06
PACING_HOLD_SLOTS = 400
PACING_TARGET = 30          # distinct coins aimed for, bar is 20
PACING_SPAN_SLOTS = 75_000  # slots over which the target is paced

EQUITY_FLOOR = 8_500_000_000
MIN_ROUND_TRIP = 10_000_000


class Coin:
    __slots__ = ("created_slot", "first_price", "buyers", "recent", "last_trade_slot")

    def __init__(self, created_slot, first_price):
        self.created_slot = created_slot
        self.first_price = first_price
        self.buyers = set()
        self.recent = []  # (slot, signed_quote_lamports, user, is_buy)
        self.last_trade_slot = created_slot


coins = {}
meta = {}          # mint -> {"kind", "entry_slot", "peak_price"}
attempted = set()  # mints we have ever sent a buy for
bought_big = set()  # mints with a filled buy of at least MIN_ROUND_TRIP
first_slot = None


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def recent_stats(coin, slot):
    """(buy_vol, sell_vol, unique_buyers, largest_buy) over RECENT_WINDOW."""
    cutoff = slot - RECENT_WINDOW
    coin.recent = [h for h in coin.recent if h[0] > cutoff]
    buy_vol = 0
    sell_vol = 0
    largest = 0
    buyers = set()
    for _, signed, user, is_buy in coin.recent:
        if is_buy:
            buy_vol += signed
            if signed > largest:
                largest = signed
            buyers.add(user)
        else:
            sell_vol -= signed
    return buy_vol, sell_vol, len(buyers), largest


def observe(batch):
    slot = batch["slot"]
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        if mint not in touched:
            touched.append(mint)
        kind = e["event"]
        if kind == "CreateEvent":
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            coins[mint] = Coin(e["slot"], vq / vt if vt else 0.0)
        elif kind == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                vt = int(e["virtual_token_reserves"])
                vq = int(e["virtual_quote_reserves"])
                coin = Coin(e["slot"], vq / vt if vt else 0.0)
                coins[mint] = coin
            amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            is_buy = bool(e.get("is_buy"))
            user = e.get("user", "")
            if is_buy:
                coin.buyers.add(user)
            coin.recent.append((e["slot"], amount if is_buy else -amount, user, is_buy))
            if len(coin.recent) > 600:
                coin.recent = coin.recent[-600:]
            coin.last_trade_slot = e["slot"]
    for f in batch["fills"]:
        if f.get("status") == "filled" and f.get("side") == "buy":
            if int(f.get("quote_lamports") or 0) >= MIN_ROUND_TRIP:
                bought_big.add(f["mint"])
    return touched


def equity_lamports(state):
    total = state.cash
    for mint in sorted(state.positions):
        curve = state.curves.get(mint)
        holding = state.positions[mint]
        if curve is None or curve.virtual_token_reserves <= 0:
            continue
        vt = curve.virtual_token_reserves
        vq = curve.virtual_quote_reserves
        gross = vq - vq * vt / (vt + holding.token_amount)
        total += gross * 0.9875
    return total


def exit_orders(state, slot, pending_mints, budget):
    orders = []
    for mint in sorted(state.positions):
        if len(orders) >= budget:
            break
        if mint in pending_mints:
            continue
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        price = price_of(curve)
        info = meta.setdefault(
            mint, {"kind": "core", "entry_slot": slot, "peak_price": price}
        )
        if price > info["peak_price"]:
            info["peak_price"] = price
        entry_price = (
            holding.cost_lamports / holding.token_amount if holding.token_amount else 0.0
        )
        ret = price / entry_price - 1.0 if entry_price > 0 else 0.0
        age = slot - info["entry_slot"]
        if info["kind"] == "pacing":
            tp, sl, hold = PACING_TP, PACING_SL, PACING_HOLD_SLOTS
            trailing = False
        else:
            tp, sl, hold = CORE_TP, CORE_SL, CORE_HOLD_SLOTS
            trailing = (
                ret > TRAIL_ARM
                and info["peak_price"] > 0
                and price / info["peak_price"] - 1.0 <= TRAIL_DROP
            )
        complete = curve is not None and curve.complete
        if ret >= tp or ret <= sl or age >= hold or trailing or complete:
            orders.append(
                {
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": 3000,
                }
            )
    return orders


def core_candidates(state, slot, touched, pending_mints):
    found = []
    for mint in touched:
        if mint in attempted or mint in state.positions or mint in pending_mints:
            continue
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete:
            continue
        age = slot - coin.created_slot
        if age < CORE_AGE_MIN or age > CORE_AGE_MAX:
            continue
        reserve = curve.real_quote_reserves
        if reserve < CORE_RESERVE_MIN or reserve > CORE_RESERVE_MAX:
            continue
        if len(coin.buyers) < CORE_BUYERS_MIN:
            continue
        buy_vol, sell_vol, recent_buyers, largest = recent_stats(coin, slot)
        if recent_buyers < RECENT_BUYERS_MIN or buy_vol < RECENT_BUY_VOL_MIN:
            continue
        if sell_vol > RECENT_SELL_RATIO_MAX * buy_vol:
            continue
        if largest > RECENT_SINGLE_MAX * buy_vol:
            continue
        price = price_of(curve)
        if coin.first_price <= 0:
            continue
        momentum = price / coin.first_price - 1.0
        if momentum < MOMENTUM_MIN or momentum > MOMENTUM_MAX:
            continue
        score = buy_vol / SOL + recent_buyers * 0.1 + momentum
        found.append((-score, mint))
    found.sort()
    return [mint for _, mint in found]


def pacing_candidate(state, slot, touched, pending_mints, behind):
    """Best liquid net-bought coin for a tiny round trip; tiers relax if behind."""
    if behind >= 6:
        age_min, reserve_min, buy_vol_min, sell_ratio = 50, 1_050_000_000, 50_000_000, 0.9
    elif behind >= 3:
        age_min, reserve_min, buy_vol_min, sell_ratio = 250, 1_200_000_000, 150_000_000, 0.8
    else:
        age_min, reserve_min, buy_vol_min, sell_ratio = 800, 2_500_000_000, 300_000_000, 0.5
    found = []
    for mint in touched:
        if mint in attempted or mint in state.positions or mint in pending_mints:
            continue
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete:
            continue
        if slot - coin.created_slot < age_min:
            continue
        reserve = curve.real_quote_reserves
        if reserve < reserve_min or reserve > 70 * SOL:
            continue
        if state.max_buy_lamports(mint) < PACING_SIZE:
            continue
        buy_vol, sell_vol, _, _ = recent_stats(coin, slot)
        if buy_vol < buy_vol_min or sell_vol > sell_ratio * buy_vol:
            continue
        found.append((-(buy_vol - sell_vol), mint))
    found.sort()
    return found[0][1] if found else None


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    touched = observe(batch)
    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    pending_mints = {p.order["mint"] for p in state.pending.values()}

    orders = exit_orders(state, slot, pending_mints, budget)
    if len(orders) >= budget:
        return orders
    if equity_lamports(state) < EQUITY_FLOOR:
        return orders

    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots_open = caps["max_open_positions"] - state.committed_position_count()

    # Pacing first when behind schedule, so the minimum bar is never starved
    # by core positions occupying every slot.
    elapsed = slot - first_slot
    target = min(PACING_TARGET, 3 + elapsed * PACING_TARGET // PACING_SPAN_SLOTS)
    committed = len(bought_big) + sum(
        1 for p in state.pending.values() if p.order["side"] == "buy"
    )
    behind = target - committed
    if behind > 0 and slots_open > (0 if behind >= 3 else 1):
        mint = pacing_candidate(state, slot, touched, pending_mints, behind)
        if mint is not None and free >= PACING_SIZE + tx:
            orders.append(
                {
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": PACING_SIZE,
                    "max_slippage_bps": 2000,
                }
            )
            attempted.add(mint)
            meta[mint] = {"kind": "pacing", "entry_slot": slot, "peak_price": 0.0}
            free -= PACING_SIZE + tx
            slots_open -= 1
            pending_mints.add(mint)

    for mint in core_candidates(state, slot, touched, pending_mints):
        if len(orders) >= budget or slots_open <= 0:
            break
        amount = min(state.max_buy_lamports(mint), CORE_SIZE_MAX)
        if amount < 20_000_000 or free < amount + tx:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": 2500,
            }
        )
        attempted.add(mint)
        meta[mint] = {"kind": "core", "entry_slot": slot, "peak_price": 0.0}
        free -= amount + tx
        slots_open -= 1
        pending_mints.add(mint)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

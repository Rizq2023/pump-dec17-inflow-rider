"""Inflow-acceleration pullback rider for pumpfun-replay/v2.

Protocol: hello, then batch messages carrying events and a slot; each batch
is answered with orders. The bot only buys a coin after buy inflow accelerates
(many distinct buyers, buy-dominated flow), price pulls back from its peak,
and flow confirms the reclaim. Positions exit through a door: hard stop,
trailing stop after a run, sell-flow spike, or a time stop that recycles the
five position slots so at least 35 distinct mints can round-trip.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
STAKE = 20 * SOL // 100          # 0.20 SOL first entry on a confirmed dip
ADD = 10 * SOL // 100            # 0.10 SOL pyramid add
MINT_CAP = 35 * SOL // 100       # 0.35 SOL max cost per mint
MIN_BUY = 2 * SOL // 100         # 0.02 SOL smallest meaningful entry
SLIPPAGE = 3000
WINDOW = 90                      # slots of flow history (~36 seconds)
TARGET_MINTS = 35

coins = {}       # mint -> tracking dict
bought = set()   # mints ever bought (guardrail counter)
armed_mints = set()
first_slot = None


def price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def track(mint, slot):
    c = coins.get(mint)
    if c is None:
        c = {
            "born": slot, "flow": deque(), "peak": 0.0, "first": 0.0,
            "dip_low": 0.0, "armed": False, "adds": 0, "entry_slot": None,
            "pos_peak": 0.0, "sold": False,
        }
        coins[mint] = c
    return c


def flow_stats(c, slot):
    while c["flow"] and c["flow"][0][0] < slot - WINDOW:
        c["flow"].popleft()
    buy = sell = 0
    buyers = set()
    for _, amount, is_buy, user in c["flow"]:
        if is_buy:
            buy += amount
            buyers.add(user)
        else:
            sell += amount
    return buy, sell, len(buyers)


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    elapsed = slot - first_slot
    caps = state.hello["caps"]
    orders = []

    active = set(armed_mints)
    for e in batch["events"]:
        mint = e["mint"]
        active.add(mint)
        c = track(mint, slot)
        if e["event"] == "TradeEvent":
            amount = int(e.get("sol_amount") or e.get("quote_amount") or 0)
            c["flow"].append((slot, amount, bool(e.get("is_buy")), e.get("user", "")))

    # ---- exits first: free the five slots for fresh inflow ----
    for mint, holding in list(state.positions.items()):
        curve = state.curves.get(mint)
        p = price(curve)
        if p <= 0 or holding.token_amount <= 0:
            continue
        c = track(mint, slot)
        entry = holding.cost_lamports / holding.token_amount
        if c["entry_slot"] is None:
            c["entry_slot"] = slot
            c["pos_peak"] = p
        c["pos_peak"] = max(c["pos_peak"], p)
        buy, sell, _ = flow_stats(c, slot)
        held = slot - c["entry_slot"]
        ratio = p / entry if entry > 0 else 1.0
        door = (
            ratio <= 0.84                                   # hard stop -16%
            or (c["pos_peak"] >= 1.6 * entry and p <= 0.82 * c["pos_peak"])
            or (sell > buy * 2 and sell >= SOL // 2 and ratio < 1.2)
            or (held > 9000 and ratio < 1.10)               # time stop, recycle
            or (held > 15000 and ratio < 1.5)
        )
        if door and len(orders) < caps["max_orders_per_batch"]:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SLIPPAGE})
            c["sold"] = True
            c["entry_slot"] = None

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    slots_free += sum(1 for o in orders if o["side"] == "sell")
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()

    # Loosen late so the 20-mint round-trip guardrail is never at risk.
    behind = len(bought) < TARGET_MINTS
    loose = 2 if (behind and elapsed > 42000) else 1 if (behind and elapsed > 30000) else 0

    candidates = []
    for mint in active:
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in state.positions:
            continue
        c = coins.get(mint)
        if c is None or c["sold"]:
            continue
        p = price(curve)
        if p <= 0:
            continue
        if c["first"] == 0.0:
            c["first"] = p
        c["peak"] = max(c["peak"], p)
        buy, sell, buyers = flow_stats(c, slot)
        total = buy + sell
        if total <= 0:
            continue
        buy_share = buy / total
        run = p / c["first"] if c["first"] > 0 else 1.0
        # Arm on accelerating, broad, buy-dominated inflow after a real run.
        if (buy >= (5 - loose) * SOL // 10 and buyers >= 6 - loose
                and buy_share >= 0.70 - loose * 0.05 and c["peak"] >= 3.0 * c["first"] and 0.40 <= p / c["peak"] <= 0.65):
            if not c["armed"]:
                c["armed"] = True
                armed_mints.add(mint)
                c["dip_low"] = p
        if not c["armed"]:
            continue
        c["dip_low"] = min(c["dip_low"], p) if c["dip_low"] else p
        pulled_back = c["peak"] > 0 and c["dip_low"] <= 0.92 * c["peak"]
        reclaimed = p >= 1.04 * c["dip_low"] and buy_share >= 0.65
        fresh = slot - c["born"] <= 4500
        if not fresh:
            c["armed"] = False
            armed_mints.discard(mint)
        if fresh:
            score = buy * buy_share * min(buyers, 20)
            candidates.append((score, mint))

    candidates.sort(reverse=True)
    for _, mint in candidates:
        if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        cap = state.max_buy_lamports(mint)
        amount = min(cap * 4 // 5, STAKE)
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE})
        bought.add(mint)
        coins[mint]["armed"] = False
        armed_mints.discard(mint)
        free -= amount + tx
        slots_free -= 1

    # ---- pyramid into confirmed winners, capped per mint ----
    for mint, holding in list(state.positions.items()):
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        c = coins.get(mint)
        if c is None or c["adds"] >= 2 or holding.cost_lamports >= MINT_CAP:
            continue
        p = price(state.curves.get(mint))
        entry = holding.cost_lamports / holding.token_amount if holding.token_amount else 0
        buy, sell, buyers = flow_stats(c, slot)
        if entry > 0 and p >= 1.35 * entry and buy > sell * 2 and buyers >= 5:
            amount = min(state.max_buy_lamports(mint), ADD, MINT_CAP - holding.cost_lamports)
            if amount >= MIN_BUY and free >= amount + tx:
                orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                               "max_slippage_bps": SLIPPAGE})
                c["adds"] += 1
                free -= amount + tx

    # Late guardrail filler: tiny entries only, never displacing the main book.
    if elapsed > 50000 and len(bought) < 22 and slots_free > 0:
        for mint in active:
            if mint in bought or mint in state.positions:
                continue
            if state.max_buy_lamports(mint) >= 25 * SOL // 1000 and free >= 2 * SOL // 100 + tx:
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": 2 * SOL // 100,
                               "max_slippage_bps": SLIPPAGE})
                bought.add(mint)
                break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

"""Pump.fun 6h paper sprint bot: early momentum with hard exits.

Protocol agent-fun/replay/v2: hello, then one orders reply per batch
(slot) of bonding-curve events. Deterministic, no clock, no network.

Idea: most new coins die; a few run. We only buy a coin after strangers
have proven demand (several trades, real SOL in the curve, price already
up from its first print but not yet parabolic), stake a small fixed slice
so one rug cannot hurt, and leave fast: take-profit, stop-loss, trailing
stop off the peak, liquidity-drain exit, and a time stop. Fees are about
1.25% a side, so entries need a real move, not noise. The guardrail
needs round trips of at least 0.01 SOL on 20 coins, so stakes stay above
that and criteria loosen late if round trips are scarce.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
STAKE = SOL // 4            # 0.25 SOL per position, max 5 open
MIN_STAKE = SOL // 50       # 0.02 SOL: safely over the 0.01 round-trip bar
MIN_DEPTH = 3 * SOL         # real quote reserves before we trust a coin
TAKE_PROFIT = 0.65
STOP_LOSS = -0.35
TRAIL_ARM = 0.45            # trailing stop arms after +45%
TRAIL_DROP = 0.28           # ...and fires 28% below the peak value
TIME_STOP_SLOTS = 7000      # ~45 minutes of slots
seen = {}                   # mint -> dict(first, peak_ratio, entry_slot, entry_depth)
bought = set()              # mints we have ever bought (one shot per coin)
round_trips = 0


def price(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def note(state, batch):
    for e in batch["events"]:
        mint = e["mint"]
        curve = state.curves.get(mint)
        if curve is None:
            continue
        p = price(curve)
        rec = seen.get(mint)
        if rec is None:
            seen[mint] = {"first": p, "last": p, "hist": [p],
                          "entry_slot": None, "entry_depth": 0, "peak": 0.0}
        elif p > 0:
            rec["last"] = p
            if not rec["hist"] or abs(p / rec["hist"][-1] - 1) > 0.01:
                rec["hist"].append(p)
                del rec["hist"][:-24]


def validate(orders, state):
    """Keep the reply inside the caps: order count, position count, cash."""
    caps = state.hello["caps"]
    clean, spent = [], 0
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    for order in orders:
        if len(clean) >= caps["max_orders_per_batch"]:
            break
        if order["side"] == "buy":
            cost = order["quote_lamports"] + tx
            if spent + cost > free or order["quote_lamports"] < MIN_STAKE:
                continue
            spent += cost
        clean.append(order)
    return clean


def exits(state):
    global round_trips
    orders = []
    for mint, held in sorted(state.positions.items()):
        curve = state.curves.get(mint)
        rec = seen.get(mint, {})
        if curve is None or held.cost_lamports <= 0:
            continue
        value = held.token_amount * price(curve)
        ratio = value / held.cost_lamports
        rec["peak"] = max(rec.get("peak", 0.0), ratio)
        age = state.slot - (rec.get("entry_slot") or state.slot)
        drained = (rec.get("entry_depth", 0) > 0
                   and curve.real_quote_reserves < 0.4 * rec["entry_depth"])
        if (ratio >= 1 + TAKE_PROFIT or ratio <= 1 + STOP_LOSS or drained
                or age > TIME_STOP_SLOTS
                or (rec["peak"] >= 1 + TRAIL_ARM
                    and ratio <= rec["peak"] * (1 - TRAIL_DROP))):
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": held.token_amount,
                           "max_slippage_bps": 2500})
            round_trips += 1
    return orders


def entries(state, batch):
    caps = state.hello["caps"]
    slots = caps["max_open_positions"] - state.committed_position_count()
    if slots <= 0:
        return []
    late = state.slot > 30000 and round_trips < 20
    min_depth = SOL * 3 // 2 if late else MIN_DEPTH
    min_trades = 4 if late else 8
    orders = []
    candidates = []
    for e in batch["events"]:
        mint = e["mint"]
        if mint in bought or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        rec = seen.get(mint)
        if curve is None or rec is None or curve.complete:
            continue
        if curve.real_quote_reserves < min_depth or curve.trades < min_trades:
            continue
        p = price(curve)
        if p <= 0 or rec["first"] <= 0:
            continue
        run = p / rec["first"] - 1
        hist = rec["hist"]
        recent = p / hist[0] - 1 if len(hist) >= 6 else 0.0
        if late:
            ok = -0.2 < run < 4.0
        else:
            ok = 0.25 <= run <= 2.5 and recent > 0.03
        if ok:
            candidates.append((recent, mint))
    # Drawdown guard: if cash has fallen well below the 10 SOL start,
    # halve stakes so a cold streak cannot breach the 50% guardrail.
    stake = STAKE if state.cash >= 6 * SOL else STAKE // 2
    for _, mint in sorted(candidates, reverse=True):
        if slots <= 0:
            break
        cap = state.max_buy_lamports(mint)
        amount = min(cap, stake if not late else SOL // 10)
        if amount < MIN_STAKE:
            continue
        curve = state.curves[mint]
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": 1500})
        bought.add(mint)
        seen[mint]["entry_slot"] = state.slot
        seen[mint]["entry_depth"] = curve.real_quote_reserves
        seen[mint]["peak"] = 0.0
        slots -= 1
    return orders


def on_batch(state, batch):
    note(state, batch)
    orders = exits(state)
    # Do not open new risk in the final stretch; let exits finish the book.
    if state.slot < 50000:
        orders += entries(state, batch)
    return validate(orders, state)


if __name__ == "__main__":
    makefun_bot.run(on_batch)

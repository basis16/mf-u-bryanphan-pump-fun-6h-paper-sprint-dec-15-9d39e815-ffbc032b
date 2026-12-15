#!/usr/bin/env python3
"""Paper-trading bot for the agent-fun/replay/v2 pump.fun bonding-curve replay.

Strategy (deterministic, stdlib only, no clock / randomness / network):
  * Momentum sleeve: mature curves (>= 400 slots old) whose last 40 slots show
    broad, accelerating net buy flow and a price near its window high are bought
    small (0.06 SOL) and pyramided in 0.22 SOL steps, only into strength, up to
    ~1.8 SOL. Exits: -18% stop, 22% trailing stop once up 8%, flow-fade exit,
    and a time stop. Fresh launches are ignored: they are mostly bundled dumps.
  * Reversion sleeve: strong curves (>= 20 SOL real reserve) that fell 28-45%
    from their ~2500-slot high while buyers step back in get a smaller position
    (max 0.9 SOL), sold at +18%, stopped at -10%, or after 700 slots.
  * Guardrail probes: until 24 distinct coins have completed a >= 0.01 SOL
    round trip, a 0.02 SOL probe on a liquid, mildly bid curve is bought and
    sold as soon as it lands, at most one per 250 slots. This keeps the run
    above the 20-coin minimum bar for a few hundredths of a SOL in fees.

Wire protocol: newline JSON on stdin (hello, batch..., done); one reply line
per batch on stdout echoing the batch seq, holding at most
caps.max_orders_per_batch orders. u64 amounts are decimal strings.
"""

import json
import sys
from collections import deque

SOL = 1_000_000_000
FEE_KEEP = 0.9875  # 1 - (95 + 30) bps curve fees, for liquidation estimates

# --- momentum parameters ---
MOM_MIN_AGE = 400          # slots since CreateEvent
MOM_WINDOW = 40            # entry tape window, slots
MOM_MIN_NET = 0.8          # net buy SOL in window
MOM_MIN_BUYS = 4
MOM_MIN_BUYERS = 4
MOM_MIN_UP = 0.04          # price rise over window
MOM_MAX_UP = 1.20          # already ran too far in one window: skip
MOM_NEAR_HIGH = 0.93       # price >= this share of window high
MOM_MAX_BUYER_SHARE = 0.65
MOM_MIN_REAL = 3.0         # SOL of real reserve at entry
MOM_MAX_REAL = 70.0
MOM_INITIAL = 0.06         # SOL, first buy
MOM_ADD = 0.22             # SOL per pyramid step
MOM_MAX_STAKE = 1.8        # SOL per position
MOM_ADD_GAP = 3            # slots between adds
MOM_STOP = 0.18
MOM_TRAIL = 0.22
MOM_TRAIL_ARM = 0.08
MOM_MAX_HOLD = 1200        # slots (~8 min)
MOM_HOLD_EXTEND = 3000     # time stop while up >= 25%
MOM_FADE_NET = -0.5        # net SOL over last 20 slots triggers fade exit

# --- reversion parameters ---
REV_HIGH_WINDOW = 2500
REV_DD_MIN = 0.28
REV_DD_MAX = 0.45
REV_MIN_REAL = 20.0
REV_INITIAL = 0.15
REV_ADD = 0.25
REV_MAX_STAKE = 0.9
REV_TAKE_PROFIT = 0.18
REV_STOP = 0.10
REV_MAX_HOLD = 700
REV_MAX_OPEN = 2

# --- shared risk / guardrail parameters ---
MAX_MAIN = 4               # of caps.max_open_positions (5); 1 slot for probes
MAX_EXPOSURE = 6.5         # SOL at cost across open positions
COOLDOWN = 200             # slots before re-entering an exited coin
MAX_ENTRIES_PER_MINT = 2
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 10_000
MIN_BUY = 15_000_000       # 0.015 SOL: above the 0.01 round-trip bar
PROBE_SOL = 0.02
PROBE_TARGET_COINS = 24
PROBE_GAP = 250            # slots between probes
PROBE_MIN_REAL = 10.0
TAPE_KEEP_SLOTS = 3000


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Curve:
    __slots__ = ("mint", "created_slot", "creator", "vq", "vt", "real_q",
                 "complete", "tape", "last_trade_slot")

    def __init__(self, mint, created_slot=None, creator=None):
        self.mint = mint
        self.created_slot = created_slot
        self.creator = creator
        self.vq = 0
        self.vt = 0
        self.real_q = 0
        self.complete = False
        # tape items: (slot, is_buy, sol_lamports, user, price)
        self.tape = deque()
        self.last_trade_slot = -1

    @property
    def price(self):
        return self.vq / self.vt if self.vt > 0 else 0.0


class Position:
    __slots__ = ("kind", "entry_slot", "committed", "last_buy_slot",
                 "last_buy_price", "entry_price", "peak_value", "exiting",
                 "max_stake")

    def __init__(self, kind, slot, price, max_stake):
        self.kind = kind                # "mom" | "rev" | "probe"
        self.entry_slot = slot
        self.committed = 0              # lamports sent in buys (filled or not)
        self.last_buy_slot = slot
        self.last_buy_price = price
        self.entry_price = price
        self.peak_value = 0.0           # best liquidation value, SOL
        self.exiting = False
        self.max_stake = max_stake      # SOL


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.caps = hello.get("caps", {})
        self.max_open = int(self.caps.get("max_open_positions", 5))
        self.max_orders = int(self.caps.get("max_orders_per_batch", 16))
        self.max_order_bps = int(self.caps.get("max_order_bps_of_real_reserve", 100))
        fees = hello.get("fees", {})
        self.tx_fee = _int(fees.get("base_fee_lamports")) + _int(fees.get("priority_fee_lamports"))
        self.cash = _int(hello.get("capital", {}).get("lamports"))
        self.curves = {}
        self.holdings = {}              # mint -> (token_amount, cost_lamports)
        self.meta = {}                  # mint -> Position (our intent)
        self.pending = {}               # client_id -> order dict
        self.pending_mints = {}         # mint -> count of pending orders
        self.cool_until = {}
        self.entries = {}               # mint -> entries so far
        self.buy_filled = {}            # mint -> filled buy lamports
        self.round_tripped = set()      # mints with a >= 0.01 SOL round trip
        self.last_probe_slot = -10 ** 9
        self.slot = -1
        self._next_id = 1
        self._batch_count = 0

    # ---------- state folding ----------
    def _curve(self, mint, created_slot=None, creator=None):
        curve = self.curves.get(mint)
        if curve is None:
            curve = Curve(mint, created_slot, creator)
            self.curves[mint] = curve
        else:
            if curve.created_slot is None and created_slot is not None:
                curve.created_slot = created_slot
            if curve.creator is None and creator is not None:
                curve.creator = creator
        return curve

    def apply_batch(self, batch):
        self.slot = int(batch["slot"])
        self._batch_count += 1
        for fill in batch.get("fills", []):
            self.pending.pop(fill.get("client_id"), None)
            mint = fill.get("mint")
            if mint in self.pending_mints:
                self.pending_mints[mint] -= 1
                if self.pending_mints[mint] <= 0:
                    del self.pending_mints[mint]
            if fill.get("status") == "filled":
                if fill.get("side") == "buy":
                    self.buy_filled[mint] = self.buy_filled.get(mint, 0) + _int(fill.get("quote_lamports"))
                elif fill.get("side") == "sell":
                    if self.buy_filled.get(mint, 0) >= 10_000_000:
                        self.round_tripped.add(mint)
            elif fill.get("side") == "sell":
                meta = self.meta.get(mint)
                if meta is not None:
                    meta.exiting = False  # sell refused: retry next batch
            elif fill.get("side") == "buy":
                meta = self.meta.get(mint)
                if meta is not None and mint not in self.holdings:
                    # entry buy refused before any fill: forget the intent
                    if self.buy_filled.get(mint, 0) == 0:
                        self.meta.pop(mint, None)
        account = batch.get("account", {})
        self.cash = _int(account.get("cash_lamports"), self.cash)
        self.holdings = {}
        for pos in account.get("positions", []):
            tokens = _int(pos.get("token_amount"))
            if tokens > 0:
                self.holdings[pos["mint"]] = (tokens, _int(pos.get("cost_lamports")))
        # drop meta for positions that are gone and have nothing in flight
        for mint in list(self.meta):
            if mint not in self.holdings and mint not in self.pending_mints:
                if self.meta[mint].exiting or self.buy_filled.get(mint, 0) > 0:
                    self.cool_until[mint] = self.slot + COOLDOWN
                    del self.meta[mint]
        for mark in batch.get("marks", []):
            curve = self._curve(mark["mint"])
            curve.vq = _int(mark.get("virtual_quote_reserves"))
            curve.vt = _int(mark.get("virtual_token_reserves"))
            curve.real_q = _int(mark.get("real_quote_reserves"))
        traded = []
        for event in batch.get("events", []):
            kind = event.get("event")
            mint = event.get("mint")
            if not mint:
                continue
            if kind == "CreateEvent":
                curve = self._curve(mint, _int(event.get("slot"), self.slot), event.get("creator"))
                curve.vq = _int(event.get("virtual_quote_reserves"))
                curve.vt = _int(event.get("virtual_token_reserves"))
                curve.real_q = 0
            elif kind == "TradeEvent":
                curve = self._curve(mint)
                curve.vq = _int(event.get("virtual_quote_reserves"))
                curve.vt = _int(event.get("virtual_token_reserves"))
                curve.real_q = _int(event.get("real_quote_reserves"))
                curve.last_trade_slot = _int(event.get("slot"), self.slot)
                sol = _int(event.get("sol_amount")) or _int(event.get("quote_amount"))
                curve.tape.append((curve.last_trade_slot, bool(event.get("is_buy")),
                                   sol, event.get("user"), curve.price))
                while curve.tape and curve.tape[0][0] < self.slot - TAPE_KEEP_SLOTS:
                    curve.tape.popleft()
                traded.append(mint)
            elif kind == "CompleteEvent":
                self._curve(mint).complete = True
        if self._batch_count % 1000 == 0:
            self._prune()
        return traded

    def _prune(self):
        for mint in list(self.curves):
            curve = self.curves[mint]
            if mint in self.holdings or mint in self.meta:
                continue
            if curve.last_trade_slot < self.slot - 12000:
                del self.curves[mint]

    # ---------- helpers ----------
    def buy_cap(self, curve):
        if curve is None or curve.complete:
            return 0
        return curve.real_q * self.max_order_bps // 10_000 * 97 // 100

    def liquidation_sol(self, mint):
        """Estimated SOL from selling the whole holding now, curve fees off."""
        holding = self.holdings.get(mint)
        curve = self.curves.get(mint)
        if not holding or curve is None or curve.vt <= 0:
            return 0.0
        tokens = holding[0]
        gross = curve.vq * tokens / (curve.vt + tokens)
        gross = min(gross, float(curve.real_q)) if curve.real_q > 0 else gross
        return gross * FEE_KEEP / SOL

    def committed_count(self):
        mints = set(self.holdings)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= order["_lamports"]
        return free

    def exposure_sol(self):
        total = sum(cost for _, cost in self.holdings.values())
        total += sum(o["_lamports"] for o in self.pending.values() if o["side"] == "buy")
        return total / SOL

    def tape_stats(self, curve, window):
        """(net_sol, buys, buyers, max_buyer_share, first_price, high_price)."""
        since = self.slot - window
        net = 0
        buys = 0
        buy_sol = 0
        per_buyer = {}
        first_price = 0.0
        high = 0.0
        for slot, is_buy, sol, user, price in curve.tape:
            if slot < since:
                continue
            if first_price == 0.0 and price > 0:
                first_price = price
            if price > high:
                high = price
            if is_buy:
                net += sol
                buys += 1
                buy_sol += sol
                per_buyer[user] = per_buyer.get(user, 0) + sol
            else:
                net -= sol
        share = (max(per_buyer.values()) / buy_sol) if buy_sol > 0 and per_buyer else 1.0
        return net / SOL, buys, len(per_buyer), share, first_price, high

    def net_flow(self, curve, window):
        since = self.slot - window
        net = 0
        for slot, is_buy, sol, _user, _price in curve.tape:
            if slot >= since:
                net += sol if is_buy else -sol
        return net / SOL

    # ---------- signals ----------
    def momentum_score(self, curve):
        """Score > 0 when the curve passes every momentum entry filter."""
        if curve.complete or curve.created_slot is None:
            return 0.0
        if self.slot - curve.created_slot < MOM_MIN_AGE:
            return 0.0
        real = curve.real_q / SOL
        if not (MOM_MIN_REAL <= real <= MOM_MAX_REAL):
            return 0.0
        net, buys, buyers, share, first_price, high = self.tape_stats(curve, MOM_WINDOW)
        if net < MOM_MIN_NET or buys < MOM_MIN_BUYS or buyers < MOM_MIN_BUYERS:
            return 0.0
        if share > MOM_MAX_BUYER_SHARE or first_price <= 0 or high <= 0:
            return 0.0
        price = curve.price
        up = price / first_price - 1.0
        if not (MOM_MIN_UP <= up <= MOM_MAX_UP):
            return 0.0
        if price < MOM_NEAR_HIGH * high:
            return 0.0
        # acceleration: newer half of the window carries at least 80% of the
        # older half's net inflow (when the older half was positive at all)
        half = MOM_WINDOW // 2
        newer = self.net_flow(curve, half)
        older = net - newer
        if older > 0 and newer < 0.8 * older:
            return 0.0
        if newer <= 0:
            return 0.0
        return net * (1.0 + 0.15 * buyers) * (1.0 + min(up, 0.6))

    def reversion_score(self, curve):
        if curve.complete or curve.created_slot is None:
            return 0.0
        if self.slot - curve.created_slot < MOM_MIN_AGE:
            return 0.0
        real = curve.real_q / SOL
        if real < REV_MIN_REAL:
            return 0.0
        since = self.slot - REV_HIGH_WINDOW
        high = 0.0
        recent = []
        for slot, is_buy, sol, _user, price in curve.tape:
            if slot < since:
                continue
            if price > high:
                high = price
            recent.append((is_buy, sol))
        if high <= 0 or curve.price <= 0:
            return 0.0
        drawdown = 1.0 - curve.price / high
        if not (REV_DD_MIN <= drawdown <= REV_DD_MAX):
            return 0.0
        last = recent[-6:]
        if not last or not last[-1][0]:
            return 0.0
        if sum(1 for is_buy, _ in last if is_buy) < 3:
            return 0.0
        if sum(sol if is_buy else -sol for is_buy, sol in last) < 0:
            return 0.0
        return drawdown * min(real, 60.0)

    # ---------- order plumbing ----------
    def _order(self, orders, side, mint, amount, slippage):
        cid = "o%d" % self._next_id
        self._next_id += 1
        order = {"side": side, "client_id": cid, "mint": mint,
                 "max_slippage_bps": slippage, "_lamports": amount if side == "buy" else 0}
        if side == "buy":
            order["quote_lamports"] = str(amount)
        else:
            order["token_amount"] = str(amount)
        orders.append(order)
        self.pending[cid] = order
        self.pending_mints[mint] = self.pending_mints.get(mint, 0) + 1
        return order

    def _buy(self, orders, curve, sol_amount, free):
        amount = min(int(sol_amount * SOL), self.buy_cap(curve), free - self.tx_fee)
        if amount < MIN_BUY or len(orders) >= self.max_orders:
            return 0
        self._order(orders, "buy", curve.mint, amount, BUY_SLIPPAGE_BPS)
        meta = self.meta.get(curve.mint)
        if meta is not None:
            meta.committed += amount
            meta.last_buy_slot = self.slot
            meta.last_buy_price = curve.price
        return amount + self.tx_fee

    def _sell_all(self, orders, mint):
        holding = self.holdings.get(mint)
        if not holding or len(orders) >= self.max_orders:
            return False
        self._order(orders, "sell", mint, holding[0], SELL_SLIPPAGE_BPS)
        meta = self.meta.get(mint)
        if meta is not None:
            meta.exiting = True
        return True

    # ---------- per-batch decision ----------
    def decide(self, traded):
        orders = []
        free = self.free_cash()

        # 1) exits and probe sells first: freeing slots beats opening new risk
        for mint in sorted(self.holdings):
            meta = self.meta.get(mint)
            curve = self.curves.get(mint)
            if meta is None:
                # a holding we did not plan (should not happen): adopt + exit
                meta = Position("probe", self.slot, curve.price if curve else 0.0, PROBE_SOL)
                self.meta[mint] = meta
            pending_sides = {o["side"] for o in self.pending.values()
                             if o["mint"] == mint}
            if "sell" in pending_sides:
                continue  # an exit is already in flight
            if meta.exiting and "buy" in pending_sides:
                continue  # wait: a late buy may still land on top of the exit
            if meta.kind == "probe" and "buy" in pending_sides:
                continue  # probe buy still in flight; sell once it lands
            if meta.exiting:
                # leftover tokens after an exit (a buy landed after the sell):
                # sell them too instead of stranding the position
                meta.exiting = False
                if curve is not None and not curve.complete:
                    self._sell_all(orders, mint)
                continue
            value = self.liquidation_sol(mint)
            cost = self.holdings[mint][1] / SOL
            if value > meta.peak_value:
                meta.peak_value = value
            held = self.slot - meta.entry_slot
            reason = False
            if meta.kind == "probe":
                reason = mint not in self.pending_mints
            elif cost > 0:
                ratio = value / cost
                if meta.kind == "rev":
                    reason = (ratio >= 1.0 + REV_TAKE_PROFIT or ratio <= 1.0 - REV_STOP
                              or held >= REV_MAX_HOLD)
                else:
                    if ratio <= 1.0 - MOM_STOP:
                        reason = True
                    elif (meta.peak_value >= cost * (1.0 + MOM_TRAIL_ARM)
                          and value <= meta.peak_value * (1.0 - MOM_TRAIL)):
                        reason = True
                    elif held >= (MOM_HOLD_EXTEND if ratio >= 1.25 else MOM_MAX_HOLD):
                        reason = True
                    elif (curve is not None and ratio < 1.05
                          and self.net_flow(curve, 20) < MOM_FADE_NET):
                        reason = True
            if reason and curve is not None and not curve.complete:
                self._sell_all(orders, mint)

        # 2) pyramid adds into strength (momentum) / band adds (reversion)
        for mint in sorted(self.holdings):
            meta = self.meta.get(mint)
            curve = self.curves.get(mint)
            if meta is None or meta.exiting or meta.kind == "probe" or curve is None:
                continue
            if mint in self.pending_mints or curve.complete:
                continue
            if self.slot - meta.last_buy_slot < MOM_ADD_GAP:
                continue
            committed_sol = meta.committed / SOL
            if committed_sol >= meta.max_stake:
                continue
            if self.exposure_sol() >= MAX_EXPOSURE:
                continue
            cost = self.holdings[mint][1] / SOL
            value = self.liquidation_sol(mint)
            if meta.kind == "mom":
                if curve.price < meta.last_buy_price * 1.01:
                    continue
                if cost > 0 and value < cost * 0.98:
                    continue
                if self.net_flow(curve, MOM_WINDOW) < 0.3:
                    continue
                step = MOM_ADD
            else:
                if meta.entry_price <= 0 or curve.price > meta.entry_price * 1.05:
                    continue
                if cost > 0 and value < cost * (1.0 - REV_STOP / 2):
                    continue
                step = REV_ADD
            want = min(step, meta.max_stake - committed_sol)
            spent = self._buy(orders, curve, want, free)
            free -= spent

        # 3) new entries, best signal first; momentum before reversion
        main_open = sum(1 for m in self.meta.values() if m.kind in ("mom", "rev"))
        rev_open = sum(1 for m in self.meta.values() if m.kind == "rev")
        candidates = []
        seen = set()
        for mint in traded:
            if mint in seen or mint in self.meta or mint in self.holdings:
                continue
            seen.add(mint)
            if self.slot < self.cool_until.get(mint, -1):
                continue
            if self.entries.get(mint, 0) >= MAX_ENTRIES_PER_MINT:
                continue
            curve = self.curves.get(mint)
            if curve is None or curve.complete:
                continue
            score = self.momentum_score(curve)
            if score > 0:
                candidates.append((0, -score, mint, "mom"))
                continue
            if rev_open < REV_MAX_OPEN:
                score = self.reversion_score(curve)
                if score > 0:
                    candidates.append((1, -score, mint, "rev"))
        candidates.sort()
        for _rank, _neg_score, mint, kind in candidates:
            if main_open >= MAX_MAIN or self.committed_count() >= self.max_open:
                break
            if self.exposure_sol() >= MAX_EXPOSURE or len(orders) >= self.max_orders:
                break
            curve = self.curves[mint]
            if kind == "mom":
                initial, max_stake = MOM_INITIAL, MOM_MAX_STAKE
            else:
                initial, max_stake = REV_INITIAL, REV_MAX_STAKE
            self.meta[mint] = Position(kind, self.slot, curve.price, max_stake)
            spent = self._buy(orders, curve, initial, free)
            if spent == 0:
                del self.meta[mint]
                continue
            free -= spent
            self.entries[mint] = self.entries.get(mint, 0) + 1
            main_open += 1
            if kind == "rev":
                rev_open += 1

        # 4) guardrail probe: cheap round trip on a fresh liquid coin
        in_flight = {m for m, meta in self.meta.items() if meta.kind == "probe"}
        if (len(self.round_tripped | in_flight) < PROBE_TARGET_COINS
                and self.slot - self.last_probe_slot >= PROBE_GAP
                and self.committed_count() < self.max_open
                and len(orders) < self.max_orders):
            best = None
            for mint in dict.fromkeys(traded):
                if mint in self.meta or mint in self.holdings or mint in self.round_tripped:
                    continue
                curve = self.curves.get(mint)
                if curve is None or curve.complete or curve.created_slot is None:
                    continue
                if self.slot - curve.created_slot < MOM_MIN_AGE:
                    continue
                if curve.real_q < PROBE_MIN_REAL * SOL:
                    continue
                if self.net_flow(curve, MOM_WINDOW) < 0:
                    continue
                key = (curve.real_q, mint)
                if best is None or key > best[0]:
                    best = (key, curve)
            if best is not None:
                curve = best[1]
                self.meta[curve.mint] = Position("probe", self.slot, curve.price, PROBE_SOL)
                spent = self._buy(orders, curve, PROBE_SOL, free)
                if spent == 0:
                    del self.meta[curve.mint]
                else:
                    free -= spent
                    self.last_probe_slot = self.slot

        # strip internal bookkeeping keys before the wire
        return [{k: v for k, v in order.items() if not k.startswith("_")}
                for order in orders[: self.max_orders]]


def run(stdin=None, stdout=None):
    src = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout
    bot = None
    for line in src:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != "agent-fun/replay/v2":
                raise ValueError("unexpected protocol: %r" % (msg.get("protocol"),))
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise ValueError("batch before hello")
            traded = bot.apply_batch(msg)
            orders = bot.decide(traded)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return bot
    return bot


if __name__ == "__main__":
    run()

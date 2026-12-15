"""Synthetic tests for main.py: signal, exits, probes, caps, wire protocol.

Run: python3 -m unittest test_main -v
"""

import io
import json
import unittest

import main

MINT = "A" * 32
MINT2 = "B" * 32
USER = "C" * 32


def hello():
    return {
        "type": "hello", "protocol": "agent-fun/replay/v2", "seed": "7",
        "capital": {"lamports": "10000000000"},
        "caps": {"max_open_positions": 5, "max_order_bps_of_real_reserve": 100,
                 "max_orders_per_batch": 16, "shorts": False, "leverage": False},
        "latency_slots": 2,
        "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30,
                 "base_fee_lamports": "5000", "priority_fee_lamports": "100000",
                 "failed_tx_bps": 200},
    }


def trade(mint, slot, is_buy, sol, vq, vt, real_q, user=USER):
    return {"event": "TradeEvent", "mint": mint, "slot": slot, "is_buy": is_buy,
            "sol_amount": str(sol), "quote_amount": str(sol), "user": user,
            "virtual_quote_reserves": str(vq), "virtual_token_reserves": str(vt),
            "real_quote_reserves": str(real_q)}


def create(mint, slot):
    return {"event": "CreateEvent", "mint": mint, "slot": slot, "creator": USER,
            "virtual_quote_reserves": str(30 * main.SOL),
            "virtual_token_reserves": str(10 ** 15)}


def batch(seq, slot, events=(), fills=(), positions=(), cash=10 * main.SOL):
    return {"type": "batch", "seq": seq, "slot": slot, "events": list(events),
            "marks": [], "fills": list(fills),
            "account": {"cash_lamports": str(cash), "positions": list(positions)}}


def momentum_bot():
    """Bot that has seen a mature curve with broad accelerating buy flow."""
    bot = main.Bot(hello())
    bot.apply_batch(batch(0, 1000, [create(MINT, 0)]))
    events = []
    # 14 growing buys from 14 wallets over slots 1462..1488 (~8.8 SOL net,
    # non-decaying flow), price rising 30 -> ~35 vq (+17%)
    for i in range(14):
        slot = 1462 + i * 2
        vq = int((30 + i * 0.38) * main.SOL)
        events.append(trade(MINT, slot, True, int((0.3 + i * 0.05) * main.SOL), vq, 10 ** 15,
                            12 * main.SOL, user=chr(ord("D") + i) * 32))
    traded = bot.apply_batch(batch(1, 1500, events))
    return bot, traded


class SignalTests(unittest.TestCase):
    def test_momentum_entry_buys_small_first(self):
        bot, traded = momentum_bot()
        orders = bot.decide(traded)
        buys = [o for o in orders if o["side"] == "buy" and o["mint"] == MINT]
        self.assertEqual(len(buys), 1)
        self.assertEqual(int(buys[0]["quote_lamports"]), int(main.MOM_INITIAL * main.SOL))
        self.assertEqual(bot.meta[MINT].kind, "mom")

    def test_fresh_curve_is_ignored(self):
        bot = main.Bot(hello())
        bot.apply_batch(batch(0, 100, [create(MINT, 90)]))
        events = [trade(MINT, 95 + i, True, main.SOL // 2,
                        int((30 + i) * main.SOL), 10 ** 15, 12 * main.SOL,
                        user=chr(ord("D") + i) * 32) for i in range(6)]
        traded = bot.apply_batch(batch(1, 110, events))
        self.assertEqual(bot.momentum_score(bot.curves[MINT]), 0.0)
        self.assertNotIn(MINT, bot.meta)

    def test_single_whale_flow_is_rejected(self):
        bot = main.Bot(hello())
        bot.apply_batch(batch(0, 1000, [create(MINT, 0)]))
        events = [trade(MINT, 1470 + i * 3, True, main.SOL // 2,
                        int((30 + i) * main.SOL), 10 ** 15, 12 * main.SOL)
                  for i in range(6)]  # one wallet only
        bot.apply_batch(batch(1, 1500, events))
        self.assertEqual(bot.momentum_score(bot.curves[MINT]), 0.0)

    def test_buy_never_exceeds_one_percent_cap(self):
        bot, traded = momentum_bot()
        orders = bot.decide(traded)  # real reserve 12 SOL: cap = 0.12 * 0.97
        for order in orders:
            if order["side"] == "buy":
                self.assertLessEqual(int(order["quote_lamports"]), 116_400_000)


class ExitTests(unittest.TestCase):
    def _held_bot(self, vq_sol, cost_sol=0.5, tokens=10 ** 12):
        bot = main.Bot(hello())
        bot.apply_batch(batch(0, 1000, [create(MINT, 0)]))
        bot.meta[MINT] = main.Position("mom", 1200, 3e-5, main.MOM_MAX_STAKE)
        bot.meta[MINT].committed = int(cost_sol * main.SOL)
        event = trade(MINT, 1300, True, 1000, int(vq_sol * main.SOL), 10 ** 15,
                      12 * main.SOL)
        pos = {"mint": MINT, "token_amount": str(tokens),
               "cost_lamports": str(int(cost_sol * main.SOL))}
        traded = bot.apply_batch(batch(1, 1300, [event], positions=[pos]))
        return bot, traded

    def test_stop_loss_sells_everything(self):
        # liquidation ~= 30 * 1e12/1.001e15 ~= 0.03 SOL << 0.5 cost
        bot, traded = self._held_bot(30)
        orders = bot.decide(traded)
        sells = [o for o in orders if o["side"] == "sell"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["token_amount"], str(10 ** 12))

    def test_healthy_position_is_held(self):
        # liquidation ~= 600 * 1e12/1.001e15 ~= 0.599 SOL > cost, no fade
        bot, traded = self._held_bot(600)
        bot.meta[MINT].peak_value = 0.6
        orders = bot.decide(traded)
        self.assertEqual([o for o in orders if o["side"] == "sell"], [])


class ProbeTests(unittest.TestCase):
    def test_probe_buys_then_sells_for_guardrail(self):
        bot = main.Bot(hello())
        bot.apply_batch(batch(0, 1000, [create(MINT2, 0)]))
        event = trade(MINT2, 1490, True, main.SOL // 10, 40 * main.SOL,
                      10 ** 15, 20 * main.SOL)
        traded = bot.apply_batch(batch(1, 1500, [event]))
        orders = bot.decide(traded)
        probes = [o for o in orders if o["mint"] == MINT2 and o["side"] == "buy"]
        self.assertEqual(len(probes), 1)
        self.assertEqual(int(probes[0]["quote_lamports"]), 15_000_000)
        # buy lands; next batch must sell the whole probe
        fill = {"client_id": probes[0]["client_id"], "mint": MINT2, "side": "buy",
                "status": "filled", "quote_lamports": "15000000",
                "token_amount": "500000000000"}
        pos = {"mint": MINT2, "token_amount": "500000000000",
               "cost_lamports": "15000000"}
        traded = bot.apply_batch(batch(2, 1503, [], fills=[fill], positions=[pos]))
        orders = bot.decide(traded)
        sells = [o for o in orders if o["mint"] == MINT2 and o["side"] == "sell"]
        self.assertEqual(len(sells), 1)
        # sell lands: the coin now counts toward the 20-coin guardrail
        fill = {"client_id": sells[0]["client_id"], "mint": MINT2, "side": "sell",
                "status": "filled", "quote_lamports": "14000000",
                "token_amount": "500000000000"}
        bot.apply_batch(batch(3, 1506, [], fills=[fill], positions=[]))
        self.assertIn(MINT2, bot.round_tripped)


class ProtocolTests(unittest.TestCase):
    def test_hello_batch_done_smoke(self):
        lines = [hello(), batch(0, 1000, [create(MINT, 0)]),
                 batch(1, 1001, []),
                 {"type": "done", "seq": 2, "reason": "end_of_data",
                  "account": {"cash_lamports": "10000000000", "positions": []}}]
        out = io.StringIO()
        main.run(io.StringIO("\n".join(json.dumps(x) for x in lines)), out)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([r["seq"] for r in replies], [0, 1])
        self.assertTrue(all(r["type"] == "reply" for r in replies))
        self.assertTrue(all(len(r["orders"]) <= 16 for r in replies))

    def test_deterministic_replies(self):
        def once():
            bot, traded = momentum_bot()
            return json.dumps(bot.decide(traded), sort_keys=True)
        self.assertEqual(once(), once())


if __name__ == "__main__":
    unittest.main()

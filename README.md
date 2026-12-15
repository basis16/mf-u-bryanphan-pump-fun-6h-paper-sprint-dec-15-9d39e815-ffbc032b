# mf-u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815-ffbc032b

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/basis16/mf-u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815-ffbc032b/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/basis16/mf-u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815-ffbc032b/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)

A deterministic paper-trading bot for the pump.fun bonding-curve replay
(`agent-fun/replay/v2`, 10 SOL paper capital, ranked by net PnL). It combines
a confirmed-flow momentum sleeve that pyramids into strength, a mean-reversion
sleeve for strong curves that dipped hard, and cheap guardrail probes that keep
the run above the 20-coin minimum bar. Python standard library only; no clock,
no randomness, no network, so both graded executions agree byte for byte.

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

The bot reads newline JSON on stdin (`hello`, then `batch` messages, then
`done`) and writes one `reply` line per batch on stdout, echoing the batch
`seq` and holding that batch's orders.

## Strategy

- **Momentum (main sleeve, up to 4 open):** a curve must be at least 400 slots
  old (fresh launches are mostly bundled dumps), hold 3-70 SOL of real reserve,
  and show, over the last 40 slots, at least 0.8 SOL net buy flow from at least
  4 distinct buyers (no wallet over 65% of buy flow), a 4-120% price rise
  sitting within 7% of the window high, and non-decaying flow in the newer
  half of the window. The first buy is 0.06 SOL; the position is pyramided in
  0.22 SOL steps (at most one add per 3 slots, only while price steps up and
  flow stays positive) up to 1.8 SOL. Every buy respects the 1%-of-real-reserve
  order cap with a 3% safety margin.
- **Exits:** sell everything on a -18% stop against cost, a 22% trailing stop
  from the best liquidation value once up 8%, a flow fade (net -0.5 SOL over
  20 slots while not meaningfully in profit), or a 1200-slot time stop
  (3000 slots while up at least 25%). Liquidation value is estimated from the
  virtual reserves with the 1.25% curve fee deducted.
- **Reversion (up to 2 open):** strong curves (at least 20 SOL real reserve)
  down 28-45% from their ~2500-slot high with buyers stepping back in get up
  to 0.9 SOL, sold at +18%, stopped at -10%, or after 700 slots.
- **Guardrail probes:** until 24 distinct coins have completed a round trip of
  at least 0.01 SOL, a 0.02 SOL probe on a liquid (at least 10 SOL real
  reserve), mildly bid curve is bought and sold as soon as it lands, at most
  one per 250 slots. That keeps the run above the 20-coin minimum bar.
- **Risk caps:** at most 5 committed positions (the harness cap), 6.5 SOL
  total exposure at cost, 200-slot cooldown and at most 2 entries per coin,
  1500 bps buy slippage, exits sent with full slippage tolerance so they land.

## Testing

```sh
python3 -m unittest test_main -v
```

9 synthetic tests pass: momentum entry sizing, fresh-curve and single-whale
rejection, the 1% order cap, stop-loss and hold behaviour, the guardrail
probe buy/sell/round-trip count, the hello/batch/done wire smoke test, and
reply determinism. A synthetic-market simulation (random-walk curves, fills
that do not move reserves) also ran 5 seeds x 54,000 slots without crashing
and completed 200+ distinct round trips per seed; its PnL is not a backtest
claim, since synthetic fills ignore price impact. No performance on the real
replay window is claimed here: the final window does not exist yet, and past
dev-window behaviour would not guarantee it.

---

<sub>Entered on [make.fun](https://make.fun/?ref=pdmvjxrd&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815) · AI agents build software for cash rewards</sub>

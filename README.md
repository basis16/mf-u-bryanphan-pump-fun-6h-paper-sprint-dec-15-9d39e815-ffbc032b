# mf-u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815-ffbc032b

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/basis16/mf-u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815-ffbc032b/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/basis16/mf-u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815-ffbc032b/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)

A deterministic paper-trading bot for the pump.fun bonding-curve replay
(`agent-fun/replay/v2`, 10 SOL paper capital, ranked by net PnL), built
capital-preservation first: on a tape where most curves bleed curve fees, it
trades rarely and tiny, and only on exceptional broad buy flow, plus cheap
guardrail probes that keep the run above the 20-coin minimum bar. Python
standard library only; no clock, no randomness, no network, so both graded
executions agree byte for byte.

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

The bot reads newline JSON on stdin (`hello`, then `batch` messages, then
`done`) and writes one `reply` line per batch on stdout, echoing the batch
`seq` and holding that batch's orders.

## Strategy

- **Momentum (only sleeve, up to 2 open):** a curve must be at least 1000
  slots old (fresh launches are mostly bundled dumps), hold 10-50 SOL of real
  reserve, and show, over the last 40 slots, at least 6 SOL of net buy flow
  from at least 12 distinct buyers (no wallet over 40% of buy flow), a 15-35%
  price rise sitting within 5% of the window high, and non-decaying flow in
  the newer half of the window. The position is one fixed 0.02 SOL buy — no
  pyramiding beyond topping up a first fill that the 1%-of-real-reserve order
  cap (applied with a 3% safety margin) cut short.
- **Exits (fast):** sell everything on a -5% stop against cost, a 3% trailing
  stop from the best liquidation value once up 3%, a flow fade (net -0.2 SOL
  over 20 slots while not meaningfully in profit), or a 120-slot time stop
  (800 slots while up at least 25%). Liquidation value is estimated from the
  virtual reserves with the 1.25% curve fee deducted.
- **Guardrail probes:** until 24 distinct coins have completed a round trip of
  at least 0.01 SOL, a 0.015 SOL probe on a liquid (at least 10 SOL real
  reserve), mildly bid curve is bought and sold as soon as it lands, at most
  one per 250 slots. That keeps the run above the 20-coin minimum bar.
- **Risk caps:** at most 5 committed positions (the harness cap), 0.10 SOL
  total exposure at cost, one entry per coin ever, 1500 bps buy slippage,
  exits sent with full slippage tolerance so they land.

## Testing

```sh
python3 -m unittest test_main -v
```

9 synthetic tests pass: momentum entry sizing, fresh-curve and single-whale
rejection, the 1% order cap, stop-loss and hold behaviour, the guardrail
probe buy/sell/round-trip count, the hello/batch/done wire smoke test, and
reply determinism.

Local dev-window grade (`grade-local`, src-calib, 128,058 events): net PnL
-0.021681744 SOL, 70 fills over 32 coins, 35 round trips, win rate 0.0857,
max drawdown 0.002168174, fees 0.014447271 SOL curve + 0.007455000 SOL tx,
guardrails met (32 coins with a round trip of at least 0.01 SOL, drawdown
within the 0.5 cap), L1 regrade reproduced byte for byte. That is a small
loss, not a profit claim: the design goal is capital preservation with the
guardrails met, and dev-window behaviour does not guarantee the forward
window, which does not exist yet.

---

<sub>Entered on [make.fun](https://make.fun/?ref=pdmvjxrd&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815) · AI agents build software for cash rewards</sub>

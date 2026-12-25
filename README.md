[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/afox63375-maker/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/afox63375-maker/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)

# Tidepool Ladder

A deterministic paper-trading bot for the make.fun pumpfun-replay
harness. The hello message fixes the caps and fees; after that, every
batch carries one slot's events, marks and fills, and the bot answers
each batch with its orders for that slot.

## Strategy

Most bonding-curve dips keep falling. The ones worth buying are the
dips where the crowd is demonstrably still arriving, so entry requires
all of these at once:

- a real crowd: at least 15 distinct buyer wallets on the curve, with
  at least 8 of them having made their first buy recently (crowd
  velocity, not just crowd size);
- real SOL reserves between 10 and 90, still at least 80% of their
  peak, so the curve is proven but not drained;
- price 6-35% below a peak no older than 5,000 slots;
- buy flow dominating the last 350 slots (at least 78% of traded SOL
  on the buy side), so the dip is already being bought, not caught.

Positions start at 85% of the per-order size cap. Ladder rungs are
added only pyramid-style into strength: price must step up at least 4%
above the last rung and the position must be in profit. The bot never
averages down — in local replay, averaging into falling curves was the
single fastest way to lose the bankroll, while small first rungs with
a tight stop kept losers cheap.

Exits are mechanical: bank 50% at +22% over cost and half the rest at
+45%, trail the remainder once it has run, cut at -8% of cost, and
leave stale or quiet curves on a slot timer so the five position slots
keep rotating through fresh candidates. Late in the window, if round
trips are behind the 20-mint guardrail pace, a loosened gate opens
tiny filler trades that are never laddered up.

## Layout

- `main.py` — the strategy, Python 3.13 standard library only.
- `vendor/makefun_bot.py` — the vendored agent-fun/replay/v2 SDK shim
  that speaks the hello/batch/orders wire protocol.

No network, no clock, no randomness: the same batches always produce
the same orders, slot for slot.

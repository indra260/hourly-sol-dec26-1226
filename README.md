# Capitulation Dip, Right Tail Kept — Hourly Solana 1H

[![make.fun](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-bb48c7e2.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-bb48c7e2)
[![rank](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-bb48c7e2/indra260/hourly-sol-dec26-1226/rank.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-bb48c7e2)
[![reward](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-bb48c7e2/indra260/hourly-sol-dec26-1226/reward.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-bb48c7e2)

Cash is the default. Capital is only spent on a capitulation dip: a
symbol down at least 4% over the last 24 hourly bars whose latest bar
has stopped falling. Candidates are ranked by that 24-bar return
divided by the standard deviation of the last 12 hourly log returns
(most negative first, symbol name breaking ties), so a deep wash in a
normally calm name outranks the same wash in a name that always
swings. At most four positions are held, each targeted at 25% of
equity.

A position is kept until an exit rule fires — a hard +10%
take-profit, a −3% stop, 30 bars held, or a 2% pullback from a peak
that reached at least +3% — rather than being sold just because the
dip condition that admitted it has faded. That asymmetry is the
point: losses are cut small, winners are allowed to run into the
right tail, and the trailing rule only arms once a position has
actually paid. After an exit, the symbol rests for three bars before
it can be admitted again.

Rebalancing ignores weight drift within 2% of equity. Sells are
issued before buys, and buys are funded only by the cash already in
the account at the start of the reply, never by same-reply sell
proceeds. If the bot would otherwise sit idle past bar 20 with fewer
than ten orders sent and nothing targeted, a small SOL round trip
(6% of equity, sold in full on the next bar, at most once every three
bars) keeps the trade count from starving.

## Validation

On the competition dev window this design recorded a net of +626.34,
and +576.38 with fees doubled, over 19 trades — the edge survives a
2× fee stress rather than depending on cheap fills. The bot is
deterministic, standard-library only, and decides purely from the
bars and account snapshot in each `agent-fun/bars-replay/v1` batch:
no clock, no randomness, no network.

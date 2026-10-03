# The learning loop

The bot improves only through **measured, gated, reversible** changes to strategy parameters and allocation. It never changes your
risk limits, your risk profile or the seller's ceilings, and it never approves anything for you.

## What runs when

| When | Job | What it does |
|---|---|---|
| Every night (configurable hour, UTC) | analytics and allocation | statistics per strategy, market and regime from the trade journal; costs measured from your own fills; a size multiplier per strategy (only ever 1 or lower); **a strategy losing money after costs over its last 30 trades gets half its size and a flag** (you are alerted); auto-demotion checks |
| Every Sunday | re-optimisation | a walk-forward backtest of each strategy on the latest history from your broker (up to 1,500 bars), scored on out-of-sample MAR; a candidate that clears the overfitting tests enters the promotion pipeline |
| First day of the month | lesson distillation | with the AI assistant enabled, Claude reads the month's lessons and proposes parameter changes; proposals are candidates only |
| On every bar | shadow runs | every candidate in the SHADOW stage trades hypothetically beside your live strategies (below) |

## The promotion pipeline

```
candidate -> walk-forward backtest -> SHADOW beside LIVE -> your approval (2FA) -> LIVE at ramp-up size -> full size
```

A candidate advances only if it beats the live version on out-of-sample MAR without a worse maximum drawdown. Every version is
immutable and tagged; rolling back is one command. When you approve a candidate, or roll back, or a version is demoted
automatically, the running bot switches to the new version on its next bar: no restart is needed, and the ramp-up (half size for
ten trading days) starts again for that strategy.

**Auto-demotion.** If a live version's drawdown exceeds 1.5 times its backtested maximum, or its expectancy over its recent trades
turns negative, the bot goes back to the last good version and alerts you. If there is no earlier version, the strategy is
paused until you resume it.

## How a SHADOW run is scored

A candidate in SHADOW sees the same completed bars as the live strategies but sends no order. Its entries open hypothetical
positions at the signal's price with the signal's stop and target; on each later bar the stop is checked before the target, a bar
that opens beyond the stop exits at that open, and an exit signal closes at the bar's close. Each closed hypothetical trade counts
as one shadow signal, with a result in money sized like a live trade: the move in units of the stop distance times what one live
trade risks (equity x risk per trade). It is an approximation (no costs or slippage, one position per instrument, open
hypothetical positions do not survive a restart), which is why the customer's approval is still required after it.

## What you control

* `learning.enabled` turns the whole loop on or off; `learning.nightly_hour_utc` sets the nightly run.
* Approve or reject candidates from the dashboard (Promotion pipeline) or `bot approve` / `bot reject`; roll back with `bot rollback`.
* Pause or resume any strategy at any time.

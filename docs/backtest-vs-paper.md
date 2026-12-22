# Backtest versus paper: the documented tolerance

A backtest is only useful if the live pipeline would have done what it did. `tests/backtest/test_paper_parity.py` runs the **same
strategy on the same bars** twice: through the backtester, and through the live pipeline (strategy runner, Risk Engine, order
management, protective stops, paper broker) with a quote at the next session's open, then that session's low, high and close, so
stops can fire. It then compares the closed trades.

## What must match exactly

The decisions. The strategy, the Risk Engine's sizing and the rule pack are shared code, so the same signals have to produce the same
round trips. Every backtest entry that the paper run did **not** make must have a recorded Risk Engine rejection on that day, never a
silent difference.

## What may differ, and by how much

| | Tolerance | Why it differs |
|---|---|---|
| Entries made on the same bar | at least 75 % of the backtest's entries (every miss explained, below) | see below |
| Entry price | within 25 bps | the live entry is a marketable limit at the quote with a 10 bp buffer, plus the spread and the tick grid |
| Exit price | within 60 bps | a stop that fills inside a bar can differ more than an entry |
| Quantity | within 15 % | equity differs slightly through different fills, and sizing follows equity |

## The one systematic difference

The backtester decides at the signal bar's close and measures the stop against that close. The live pipeline decides after the gap, at
the real price. A stop that was within five ATRs of the close can be farther than that from the real entry price, and the Risk Engine's
stop-distance rule then refuses the order. In the test fixture this happens for one of four entries: the paper run enters the same trend
a few weeks later, when the distance fits, and the rest of the trade (exit date and price) lines up. This is the live system being
stricter than the backtest, not a defect; it means a backtest slightly **overstates** how often a strategy enters. If you publish
backtest results, say so.

## What this does not prove

It proves that the machinery agrees with itself on synthetic data with a simulated broker. It does not prove a real broker fills the way
the simulator does: that is what the [live validation](live-validation.md) measures, trade by trade, on your own account at minimum size.

## Bugs this test found

BUG-016 (every recorded trade carried the exit price as its entry price, and no expected price was stored) was found because this test
printed entry and exit prices side by side. See `archive/BUGS.md`.

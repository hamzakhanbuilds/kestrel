# cross_sectional_momentum

Hold the top-momentum names of a universe. Ready; **enabled by default**.

> No return is promised or implied. Simulated results are not a forecast. Read [the review checklist](README.md#review-checklist) before enabling anything.

## Idea

Over months, recent winners tend to keep outperforming recent losers. Hold the strongest.

## Rules

- **Rank:** return over `lookback` bars skipping the latest `skip` (12-1 momentum).
- **Rebalance:** every `rebalance_every` bars. Buy names in the top `top_fraction` that also trade above their `trend_n` average; exit holdings that drop out.
- **Universe:** passed as `universe=[...]`; fixed up front so results do not depend on processing order.
- **Stop:** wide disaster stop (`atr_mult` x ATR, floored).

## Parameters

| Name | Default | Range | Meaning |
|---|---|---|---|
| `lookback` | 252 | 120 to 252 (step 21) | momentum window (bars) |
| `skip` | 21 | 0 to 42 (step 21) | most recent bars excluded |
| `top_fraction` | 0.3 | 0.1 to 0.5 (step 0.1) | share of universe to hold |
| `rebalance_every` | 21 | 5 to 63 (step 1) | bars between rebalances |
| `trend_n` | 200 | 100 to 250 (step 50) | also require close above this average |
| `atr_mult` | 3 | 2 to 4 (step 0.5) | disaster stop in ATRs |
| `min_stop_pct` | 3.5 | 1 to 8 (step 0.5) | stop floor, % of price |
| `min_universe` | 4 | 2 to 20 (step 1) | do nothing below this many instruments |

Timeframes: 1d. Minimum history: 275 bars.

## Where it works

A basket of liquid equities/ETFs on daily bars.

## How it fails

Momentum crashes (sharp reversals after a downturn), and a universe made of today's survivors, which flatters it. Needs at least `min_universe` instruments.

## Risk

Every order this strategy asks for goes through the Risk Engine like any other: it is sized from the stop distance and the risk-per-trade limit, and refused if it breaches a limit. With the Balanced profile (0.5 % risk per trade, 15 % per-instrument cap) a stop must be about 3.4 % or more of the price, otherwise the position would exceed the cap and the order is rejected; the Risk Engine also rejects stops wider than 5 x ATR. The strategy therefore computes stops with a percentage floor (`min_stop_pct`) and skips instruments too quiet for that floor to fit under 4.8 x ATR.

## Walk-forward report

[reports/cross_sectional_momentum.html](reports/cross_sectional_momentum.html) ([PDF](reports/cross_sectional_momentum.pdf)). **Synthetic data only**: it shows the machinery and how to read a report, not how the strategy performs in a real market.

## How it is tested

- Decision logic on hand-built price series (`tests/strategies/test_logic.py`).
- A full backtest through the real Risk Engine, plus the truncation look-ahead check (`tests/strategies/test_in_engine.py`).
- Parameter validation and ranges (`test_catalogue_is_complete_and_consistent`).

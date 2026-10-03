# pairs_stat_arb

Mean-reverting spread between related instruments. Ready; **ships disabled**.

> No return is promised or implied. Simulated results are not a forecast. Read [the review checklist](README.md#review-checklist) before enabling anything.

## Idea

Two related instruments move together; when their price relationship stretches unusually far it tends to snap back. Sell the rich one, buy the cheap one.

## Rules

- **Spread:** ln A - beta x ln B, beta by least squares over `lookback` bars.
- **Entry:** |z| >= `entry_z` (and below `stop_z`): sell the rich leg, buy the cheap one. Both legs or neither.
- **Exit:** |z| <= `exit_z`, or |z| >= `stop_z` (relationship broken). Each leg has an ATR disaster stop.
- **Pairs** are supplied as `pairs=[(A, B)]`.

## Parameters

| Name | Default | Range | Meaning |
|---|---|---|---|
| `lookback` | 120 | 60 to 250 (step 10) | bars for hedge ratio and z-score |
| `entry_z` | 2 | 1.5 to 3 (step 0.25) | enter beyond this z-score |
| `exit_z` | 0.5 | 0 to 1 (step 0.25) | exit inside this z-score |
| `stop_z` | 4 | 3 to 5 (step 0.5) | give up beyond this z-score |
| `atr_mult` | 3 | 2 to 4 (step 0.5) | disaster stop in ATRs |
| `min_stop_pct` | 3.5 | 1 to 8 (step 0.5) | stop floor, % of price |

Timeframes: 1d. Minimum history: 130 bars.

## Where it works

Related equities or ETFs on daily bars, where shorting is available.

## How it fails

The relationship breaking permanently (a merger, a business change). Choosing pairs by in-sample correlation alone is the classic self-deception; test pairs out-of-sample. The short leg needs an instrument that can be sold short.

## Risk

Every order this strategy asks for goes through the Risk Engine like any other: it is sized from the stop distance and the risk-per-trade limit, and refused if it breaches a limit. With the Balanced profile (0.5 % risk per trade, 15 % per-instrument cap) a stop must be about 3.4 % or more of the price, otherwise the position would exceed the cap and the order is rejected; the Risk Engine also rejects stops wider than 5 x ATR. The strategy therefore computes stops with a percentage floor (`min_stop_pct`) and skips instruments too quiet for that floor to fit under 4.8 x ATR.

## Walk-forward report

[reports/pairs_stat_arb.html](reports/pairs_stat_arb.html) ([PDF](reports/pairs_stat_arb.pdf)). **Synthetic data only**: it shows the machinery and how to read a report, not how the strategy performs in a real market.

## How it is tested

- Decision logic on hand-built price series (`tests/strategies/test_logic.py`).
- A full backtest through the real Risk Engine, plus the truncation look-ahead check (`tests/strategies/test_in_engine.py`).
- Parameter validation and ranges (`test_catalogue_is_complete_and_consistent`).

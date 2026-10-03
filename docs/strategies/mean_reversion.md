# mean_reversion

RSI(2) / Bollinger dips inside an uptrend. Ready; **enabled by default**.

> No return is promised or implied. Simulated results are not a forecast. Read [the review checklist](README.md#review-checklist) before enabling anything.

## Idea

In an uptrend, sharp short-term dips often bounce. Buy extreme weakness, sell the bounce.

## Rules

- **Entry (mode 0):** RSI(`rsi_n`) below `entry_rsi` while the close is above its `trend_n`-bar average. **Mode 1:** close below the lower Bollinger band under the same trend filter.
- **Exit:** RSI above `exit_rsi` (mode 0) or back at the middle band (mode 1), or after `time_stop` bars.
- **Stop:** a wide disaster stop at `atr_mult` x ATR (floored at `min_stop_pct`); the real exit is the signal or the time stop. Long only.

## Parameters

| Name | Default | Range | Meaning |
|---|---|---|---|
| `mode` | 0 | 0 to 1 (step 1) | 0 = RSI, 1 = Bollinger |
| `rsi_n` | 2 | 2 to 5 (step 1) | RSI length |
| `entry_rsi` | 10 | 5 to 25 (step 5) | buy below this RSI |
| `exit_rsi` | 65 | 50 to 80 (step 5) | sell above this RSI |
| `bb_n` | 20 | 10 to 40 (step 5) | Bollinger length |
| `bb_k` | 2 | 1 to 3 (step 0.5) | Bollinger width (std devs) |
| `trend_n` | 200 | 100 to 250 (step 50) | trend filter length |
| `time_stop` | 8 | 3 to 15 (step 1) | exit after this many bars |
| `atr_mult` | 3 | 2 to 4 (step 0.5) | disaster stop in ATRs |
| `min_stop_pct` | 3.5 | 1 to 8 (step 0.5) | stop floor, % of price |

Timeframes: 1d. Minimum history: 210 bars.

## Where it works

Liquid equities and equity indices on daily bars.

## How it fails

A dip that is the start of a larger fall (the trend filter reduces but does not remove this): a high win rate hides occasional large losses. Do not judge it by win rate.

## Risk

Every order this strategy asks for goes through the Risk Engine like any other: it is sized from the stop distance and the risk-per-trade limit, and refused if it breaches a limit. With the Balanced profile (0.5 % risk per trade, 15 % per-instrument cap) a stop must be about 3.4 % or more of the price, otherwise the position would exceed the cap and the order is rejected; the Risk Engine also rejects stops wider than 5 x ATR. The strategy therefore computes stops with a percentage floor (`min_stop_pct`) and skips instruments too quiet for that floor to fit under 4.8 x ATR.

## Walk-forward report

[reports/mean_reversion.html](reports/mean_reversion.html) ([PDF](reports/mean_reversion.pdf)). **Synthetic data only**: it shows the machinery and how to read a report, not how the strategy performs in a real market.

## How it is tested

- Decision logic on hand-built price series (`tests/strategies/test_logic.py`).
- A full backtest through the real Risk Engine, plus the truncation look-ahead check (`tests/strategies/test_in_engine.py`).
- Parameter validation and ranges (`test_catalogue_is_complete_and_consistent`).

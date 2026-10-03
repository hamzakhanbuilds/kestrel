# trend_following

Donchian breakout with ATR trailing stop. Ready; **enabled by default**.

> No return is promised or implied. Simulated results are not a forecast. Read [the review checklist](README.md#review-checklist) before enabling anything.

## Idea

Markets that start to trend tend to keep going for a while. Buy a break above the recent high, stay in while the trend holds, leave when it breaks the other way.

## Rules

- **Entry:** close above the highest high of the previous `entry_n` bars (and ADX >= `adx_min` if set). Shorts only if `allow_short` = 1 and the instrument can be shorted.
- **Exit:** close below the lowest low of the previous `exit_n` bars.
- **Stop:** `atr_mult` x ATR(14) from the entry, never closer than `min_stop_pct`; trails the close upward only (a trailing stop never loosens).

## Parameters

| Name | Default | Range | Meaning |
|---|---|---|---|
| `entry_n` | 55 | 20 to 100 (step 5) | breakout lookback (bars) |
| `exit_n` | 20 | 10 to 50 (step 5) | exit channel lookback (bars) |
| `atr_mult` | 3 | 2 to 4 (step 0.5) | stop distance in ATRs |
| `min_stop_pct` | 3.5 | 1 to 8 (step 0.5) | stop floor, % of price |
| `adx_min` | 0 | 0 to 30 (step 5) | minimum ADX to enter (0 = off) |
| `allow_short` | 0 | 0 to 1 (step 1) | 1 to also trade the short side |

Timeframes: 1d. Minimum history: 130 bars.

## Where it works

Liquid instruments on daily bars: equities, ETFs, futures, FX majors, crypto.

## How it fails

Choppy, range-bound markets: repeated false breakouts, each a small loss. Expect a low win rate with a few large winners; many consecutive losses are normal.

## Risk

Every order this strategy asks for goes through the Risk Engine like any other: it is sized from the stop distance and the risk-per-trade limit, and refused if it breaches a limit. With the Balanced profile (0.5 % risk per trade, 15 % per-instrument cap) a stop must be about 3.4 % or more of the price, otherwise the position would exceed the cap and the order is rejected; the Risk Engine also rejects stops wider than 5 x ATR. The strategy therefore computes stops with a percentage floor (`min_stop_pct`) and skips instruments too quiet for that floor to fit under 4.8 x ATR.

## Walk-forward report

[reports/trend_following.html](reports/trend_following.html) ([PDF](reports/trend_following.pdf)). **Synthetic data only**: it shows the machinery and how to read a report, not how the strategy performs in a real market.

## How it is tested

- Decision logic on hand-built price series (`tests/strategies/test_logic.py`).
- A full backtest through the real Risk Engine, plus the truncation look-ahead check (`tests/strategies/test_in_engine.py`).
- Parameter validation and ranges (`test_catalogue_is_complete_and_consistent`).

# vol_targeted_core

Index core with trend and volatility regime filter. Ready; **enabled by default**.

> No return is promised or implied. Simulated results are not a forecast. Read [the review checklist](README.md#review-checklist) before enabling anything.

## Idea

Own a broad index while its trend is up and its volatility is tolerable; step aside when the trend breaks or volatility spikes. Sizing is left to the Risk Engine, which already scales positions down when volatility is high.

## Rules

- **Long** when the close is above its `trend_n` average (plus `buffer_pct`) and realised volatility (`vol_n` bars, annualised) is under `vol_cap`.
- **Exit** when the close falls below the average (minus the buffer) or volatility exceeds the cap.
- **Stop:** wide (`atr_mult` x ATR, floored); the regime filter is the real exit.

## Parameters

| Name | Default | Range | Meaning |
|---|---|---|---|
| `trend_n` | 200 | 100 to 250 (step 50) | trend filter length |
| `vol_n` | 20 | 10 to 60 (step 10) | realised volatility window |
| `vol_cap` | 30 | 15 to 50 (step 5) | step aside above this annualised vol % |
| `buffer_pct` | 1.0 | 0 to 3 (step 0.5) | band around the average to avoid whipsaw |
| `atr_mult` | 4 | 2 to 4.5 (step 0.5) | disaster stop in ATRs |
| `min_stop_pct` | 3.5 | 1 to 8 (step 0.5) | stop floor, % of price |

Timeframes: 1d. Minimum history: 210 bars.

## Where it works

Broad index ETFs/futures on daily bars.

## How it fails

Whipsaw around the average, and fast gap-downs that the filter reacts to only after the fact. Long only, so it cannot profit from a falling market.

## Risk

Every order this strategy asks for goes through the Risk Engine like any other: it is sized from the stop distance and the risk-per-trade limit, and refused if it breaches a limit. With the Balanced profile (0.5 % risk per trade, 15 % per-instrument cap) a stop must be about 3.4 % or more of the price, otherwise the position would exceed the cap and the order is rejected; the Risk Engine also rejects stops wider than 5 x ATR. The strategy therefore computes stops with a percentage floor (`min_stop_pct`) and skips instruments too quiet for that floor to fit under 4.8 x ATR.

## Walk-forward report

[reports/vol_targeted_core.html](reports/vol_targeted_core.html) ([PDF](reports/vol_targeted_core.pdf)). **Synthetic data only**: it shows the machinery and how to read a report, not how the strategy performs in a real market.

## How it is tested

- Decision logic on hand-built price series (`tests/strategies/test_logic.py`).
- A full backtest through the real Risk Engine, plus the truncation look-ahead check (`tests/strategies/test_in_engine.py`).
- Parameter validation and ranges (`test_catalogue_is_complete_and_consistent`).

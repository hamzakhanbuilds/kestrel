# opening_range_breakout

Intraday opening-range breakout. Ready; **ships disabled**.

> No return is promised or implied. Simulated results are not a forecast. Read [the review checklist](README.md#review-checklist) before enabling anything.

## Idea

The first minutes of a session set a range; a decisive break of it can lead to a move in the same direction that day.

## Rules

- **Range:** high/low of the first `range_bars` bars of the session.
- **Entry:** close above the range high (below the low if shorts allowed and enabled), once per day, not late in the session.
- **Stop:** opposite side of the range, widened to `min_stop_pct` and skipped if that exceeds 4.8 x ATR.
- **Exit:** flatten `flatten_after` bars into the session; never held overnight.

## Parameters

| Name | Default | Range | Meaning |
|---|---|---|---|
| `range_bars` | 2 | 1 to 8 (step 1) | bars that form the opening range |
| `flatten_after` | 22 | 8 to 26 (step 2) | close the trade this many bars into the session |
| `min_stop_pct` | 2.5 | 0.5 to 6 (step 0.5) | stop floor, % of price |
| `allow_short` | 0 | 0 to 1 (step 1) | 1 to also trade the short side |

Timeframes: 15m, 30m, 5m. Minimum history: 40 bars.

## Where it works

Cash equities and index futures on 5/15/30-minute bars. A 'session' is one UTC day, which is right for every supported equity venue but not for 24-hour markets.

## How it fails

Quiet days and false breakouts. Costs matter far more intraday. Under the shipped Balanced limits most signals are skipped or rejected (see Risk), so it ships **disabled**.

## Risk

Every order this strategy asks for goes through the Risk Engine like any other: it is sized from the stop distance and the risk-per-trade limit, and refused if it breaches a limit. With the Balanced profile (0.5 % risk per trade, 15 % per-instrument cap) a stop must be about 3.4 % or more of the price, otherwise the position would exceed the cap and the order is rejected; the Risk Engine also rejects stops wider than 5 x ATR. The strategy therefore computes stops with a percentage floor (`min_stop_pct`) and skips instruments too quiet for that floor to fit under 4.8 x ATR.

## Walk-forward report

[reports/opening_range_breakout.html](reports/opening_range_breakout.html) ([PDF](reports/opening_range_breakout.pdf)). **Synthetic data only**: it shows the machinery and how to read a report, not how the strategy performs in a real market.

## How it is tested

- Decision logic on hand-built price series (`tests/strategies/test_logic.py`).
- A full backtest through the real Risk Engine, plus the truncation look-ahead check (`tests/strategies/test_in_engine.py`).
- Parameter validation and ranges (`test_catalogue_is_complete_and_consistent`).

# ai_swing

Advisor-driven swing trades; advisor cannot touch stops or size. Ready; **ships disabled**.

> No return is promised or implied. Simulated results are not a forecast. Read [the review checklist](README.md#review-checklist) before enabling anything.

## Idea

Let a model (the 'advisor') judge whether conditions favour a multi-day long, but keep all safety decisions out of its hands.

## Rules

- The advisor returns a direction (+1/0/-1) and a confidence (0-1). The strategy buys only on +1 with confidence >= `min_confidence`.
- **Stop and size are never the advisor's:** the stop is `atr_mult` x ATR (floored), the size is the Risk Engine's.
- **Exit** when advice turns neutral/negative or after `max_hold` bars.
- **Fail closed:** an advisor that raises, or returns an invalid direction/confidence, produces no trade (and an exit if one is open).
- The shipped `RuleBasedAdvisor` is deterministic (trend, momentum, RSI votes). A learned model implements the `Advisor` protocol and must pass walk-forward and the promotion gates.

## Parameters

| Name | Default | Range | Meaning |
|---|---|---|---|
| `min_confidence` | 0.75 | 0.5 to 1 (step 0.25) | act only at or above this |
| `max_hold` | 20 | 5 to 40 (step 5) | exit after this many bars |
| `atr_mult` | 3 | 2 to 4 (step 0.5) | stop distance in ATRs |
| `min_stop_pct` | 3.5 | 1 to 8 (step 0.5) | stop floor, % of price |

Timeframes: 1d. Minimum history: 210 bars.

## Where it works

Liquid equities/ETFs on daily bars.

## How it fails

A model that fits noise: its in-sample results will look great. Trust only walk-forward out-of-sample results and the paper-trading gate.

## Risk

Every order this strategy asks for goes through the Risk Engine like any other: it is sized from the stop distance and the risk-per-trade limit, and refused if it breaches a limit. With the Balanced profile (0.5 % risk per trade, 15 % per-instrument cap) a stop must be about 3.4 % or more of the price, otherwise the position would exceed the cap and the order is rejected; the Risk Engine also rejects stops wider than 5 x ATR. The strategy therefore computes stops with a percentage floor (`min_stop_pct`) and skips instruments too quiet for that floor to fit under 4.8 x ATR.

## Walk-forward report

[reports/ai_swing.html](reports/ai_swing.html) ([PDF](reports/ai_swing.pdf)). **Synthetic data only**: it shows the machinery and how to read a report, not how the strategy performs in a real market.

## How it is tested

- Decision logic on hand-built price series (`tests/strategies/test_logic.py`).
- A full backtest through the real Risk Engine, plus the truncation look-ahead check (`tests/strategies/test_in_engine.py`).
- Parameter validation and ranges (`test_catalogue_is_complete_and_consistent`).

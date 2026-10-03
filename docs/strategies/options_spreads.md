# options_spreads

Defined-risk credit spreads (needs multi-leg orders). **Planned. Cannot run yet.**

> No return is promised or implied. Simulated results are not a forecast. Read [the review checklist](README.md#review-checklist) before enabling anything.

## Idea

Sell an option spread whose maximum loss is known at entry (a bull put or bear call credit spread).

## Rules

**Not executable yet.** The platform has no option-chain model and no multi-leg order type, and a lone short option is not defined-risk, so enabling the strategy raises an error rather than trade one leg. What exists is `plan_credit_spread`, a tested pure function that picks strikes from an expected-move distance and checks credit/width and maximum loss.

## Parameters

| Name | Default | Range | Meaning |
|---|---|---|---|
| `enabled` | 0 | 0 to 1 (step 1) | must stay 0 until multi-leg orders exist |
| `short_distance_sd` | 1.0 | 0.5 to 2 (step 0.25) | short strike distance, in expected-move SDs |
| `width_pct` | 2 | 1 to 5 (step 1) | spread width, % of spot |
| `min_credit_ratio` | 0.25 | 0.15 to 0.5 (step 0.05) | credit / width floor |
| `days_to_expiry` | 35 | 21 to 60 (step 7) | target days to expiry |

Timeframes: 1d. Minimum history: 60 bars.

## Where it works

Liquid index/equity options once chains and multi-leg orders exist.

## How it fails

Selling spreads earns small credits most of the time and gives back more on a sharp move; the defined risk caps the loss per trade, not the frequency of losses.

## Risk

Every order this strategy asks for goes through the Risk Engine like any other: it is sized from the stop distance and the risk-per-trade limit, and refused if it breaches a limit. With the Balanced profile (0.5 % risk per trade, 15 % per-instrument cap) a stop must be about 3.4 % or more of the price, otherwise the position would exceed the cap and the order is rejected; the Risk Engine also rejects stops wider than 5 x ATR. The strategy therefore computes stops with a percentage floor (`min_stop_pct`) and skips instruments too quiet for that floor to fit under 4.8 x ATR.

## Walk-forward report

None: the strategy cannot execute yet.

## How it is tested

- Decision logic on hand-built price series (`tests/strategies/test_logic.py`).
- A full backtest through the real Risk Engine, plus the truncation look-ahead check (`tests/strategies/test_in_engine.py`).
- Parameter validation and ranges (`test_catalogue_is_complete_and_consistent`).

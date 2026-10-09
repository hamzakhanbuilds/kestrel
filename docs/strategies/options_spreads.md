# options_spreads

Defined-risk credit spreads. **Opt-in, live only: off by default, cannot be backtested.**

> No return is promised or implied. Simulated results are not a forecast. Read [the review checklist](README.md#review-checklist) before enabling anything.

## Idea

Sell an option spread whose maximum loss is known at entry (a bull put or bear call credit spread).

## Rules

The strategy only *chooses* a spread, from a live option chain; the order system opens and guards it.

1. **Direction.** Bullish (a bull put spread) when the last close is above its 50-bar average, otherwise bearish (a bear call spread).
2. **Strikes.** The short strike sits `short_distance_sd` expected moves from spot (`spot x implied volatility x sqrt(days/365)`); the long strike is one listed width beyond it, the width nearest `width_pct` of spot. Only strikes with a two-sided market are used.
3. **Price.** The credit is the worst case, the short leg's bid minus the long leg's ask. Below `min_credit_ratio` of the width the trade is not taken. Limits are put on each contract's tick grid the safe way (buy rounds up, sell rounds down).
4. **Approval.** Both legs go to the Risk Engine as one decision, sized by the spread's maximum loss. The runner refuses a spread unless the risk profile is Aggressive (SPEC 6.7); the Risk Engine then refuses options when the profile has them off or the strategy has not opted in, and applies its fat-finger, freshness and tick checks to each leg.
5. **Opening and guarding.** The long leg is bought first; the short leg is sold only after the long has filled. There is no stop order on a single leg. The spread is closed (short leg first) at half its maximum loss, at half its credit, five days before expiry, by the kill switch, or when margin is critical. One spread per underlying.

## What you need

* a broker that lists option contracts: **Alpaca** today (set `option_feed` to `opra` for real-time prices; the free `indicative` feed is delayed and the Risk Engine's freshness check will refuse delayed legs);
* `enabled: 1` for this strategy in the configuration (the setup wizard never offers it);
* the Aggressive risk profile;
* live data. The backtester has no option data, so this strategy cannot be backtested and the learning loop cannot optimise it.

## Parameters

| Name | Default | Range | Meaning |
|---|---|---|---|
| `enabled` | 0 | 0 to 1 (step 1) | 0 = off (default); 1 = you opt in to option spreads |
| `short_distance_sd` | 1.0 | 0.5 to 2 (step 0.25) | short strike distance, in expected-move SDs |
| `width_pct` | 2 | 1 to 5 (step 1) | spread width, % of spot |
| `min_credit_ratio` | 0.25 | 0.15 to 0.5 (step 0.05) | credit / width floor |
| `days_to_expiry` | 35 | 21 to 60 (step 7) | target days to expiry |

Timeframes: 1d. Minimum history: 60 bars.

## Where it works

Liquid index and equity options with tight markets. A cheap option with a wide market is refused by the Risk Engine's price check.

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

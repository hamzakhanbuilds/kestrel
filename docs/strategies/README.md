# Strategy library

> **No return is promised or implied.** Strategies are tools with known weaknesses. Simulated
> results, including everything in `reports/`, are not forecasts. The reports in this repository are
> generated from **synthetic** random data.

| Strategy | Status | Default | What it does |
|---|---|---|---|
| [ai_swing](ai_swing.md) | ready | off | Advisor-driven swing trades; advisor cannot touch stops or size |
| [cross_sectional_momentum](cross_sectional_momentum.md) | ready | on | Hold the top-momentum names of a universe |
| [mean_reversion](mean_reversion.md) | ready | on | RSI(2) / Bollinger dips inside an uptrend |
| [opening_range_breakout](opening_range_breakout.md) | ready | off | Intraday opening-range breakout |
| [options_spreads](options_spreads.md) | opt-in (live only) | off | Defined-risk credit spreads (Aggressive profile, Alpaca options) |
| [pairs_stat_arb](pairs_stat_arb.md) | ready | off | Mean-reverting spread between related instruments |
| [trend_following](trend_following.md) | ready | on | Donchian breakout with ATR trailing stop |
| [vol_targeted_core](vol_targeted_core.md) | ready | on | Index core with trend and volatility regime filter |

Strategies emit **signals** with a stop; they never place orders or choose position size. The Risk
Engine sizes every order and can refuse it. The same strategy code runs in LIVE, PAPER, SHADOW and
BACKTEST. Build one with `bot.strategies.registry.create(id, params, **kwargs)`.

## Review checklist

Before a strategy (yours or a contributed one) is enabled:

1. **No look-ahead.** Decisions use only completed bars from the context. Run
   `bot.backtest.lookahead.check_no_lookahead`; it must pass. A strategy must not read a file, a
   global, or the wall clock: that kind of leak cannot be caught by truncation.
2. **Stops always.** Every entry has a stop that the Risk Engine can accept (see each doc's Risk
   section). Use `bot.strategies.common.bounded_stop_distance`.
3. **Counters.** Never count bars with `len(ctx.bars(key, n))`: it is capped at `n`. Use
   `bars_since`.
4. **Determinism.** The same data and parameters give the same decisions. Fix the instrument
   universe up front; do not discover it as bars arrive.
5. **Out-of-sample.** Run the walk-forward report on real, adjusted data you are licensed to use.
   The over-fit flags (low walk-forward efficiency, unstable parameters, too few trades) are
   reasons to stop, not to tune further.
6. **Costs.** Check the cost drag in the report; a strategy that trades often can lose all its edge
   to fees and slippage.
7. **Paper first.** Promotion to LIVE requires the paper-trading gate; nothing here bypasses it.

## Reports

`python tools/strategy_reports.py` regenerates [reports/](reports/README.md) deterministically.

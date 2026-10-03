# Strategy walk-forward reports (synthetic data)

> **These reports are generated from random-number data, not market history.** They show that the backtester, risk engine and strategies run end to end and how a walk-forward report reads. They are NOT evidence of how any strategy performs in a real market, and no return is promised.

Regenerate with `python tools/strategy_reports.py` (deterministic seeds).

| Strategy | Windows | OOS trades | OOS return | OOS Sharpe | OOS max DD | Over-fit flags |
|---|---|---|---|---|---|---|
| [trend_following](trend_following.html) | 7 | 6 | 0.3% | 0.13 | 1.1% | only 6 out-of-sample trades: too few to judge; chosen parameters change from window to window: adx_min, entry_n, exit_n, min_stop_pct |
| [mean_reversion](mean_reversion.html) | 7 | 6 | -0.3% | -0.28 | 0.6% | out-of-sample return is negative; out-of-sample Sharpe is only -72% of in-sample (walk-forward efficiency); only 6 out-of-sample trades: too few to judge |
| [vol_targeted_core](vol_targeted_core.html) | 7 | 13 | -1.0% | -0.36 | 3.1% | out-of-sample return is negative; only 13 out-of-sample trades: too few to judge |
| [ai_swing](ai_swing.html) | 7 | 10 | 0.6% | 0.28 | 1.3% | only 10 out-of-sample trades: too few to judge |
| [cross_sectional_momentum](cross_sectional_momentum.html) | 4 | 26 | 2.1% | 0.22 | 3.2% | out-of-sample Sharpe is only 49% of in-sample (walk-forward efficiency); chosen parameters change from window to window: rebalance_every |
| [pairs_stat_arb](pairs_stat_arb.html) | 7 | 34 | 7.5% | 1.88 | 0.5% | none |
| [opening_range_breakout](opening_range_breakout.html) | 2 | 42 | -0.4% | -0.38 | 1.8% | out-of-sample return is negative; out-of-sample Sharpe is only -62% of in-sample (walk-forward efficiency) |

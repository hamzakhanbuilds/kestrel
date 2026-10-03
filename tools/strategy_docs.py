"""Write docs/strategies/<id>.md and docs/strategies/README.md.

The parameter tables are generated from the strategy classes, so they cannot drift from the code;
the prose lives here.  Run ``python tools/strategy_docs.py`` after changing a strategy.
"""

from __future__ import annotations

from pathlib import Path

from bot.strategies.registry import CATALOGUE, StrategyInfo

OUT = Path(__file__).resolve().parent.parent / "docs" / "strategies"

COMMON_RISK = (
    "Every order this strategy asks for goes through the Risk Engine like any other: it is sized "
    "from the stop distance and the risk-per-trade limit, and refused if it breaches a limit. "
    "With the Balanced profile (0.5 % risk per trade, 15 % per-instrument cap) a stop must be "
    "about 3.4 % or more of the price, otherwise the position would exceed the cap and the order "
    "is rejected; the Risk Engine also rejects stops wider than 5 x ATR. The strategy therefore "
    "computes stops with a percentage floor (`min_stop_pct`) and skips instruments too quiet for "
    "that floor to fit under 4.8 x ATR."
)

PROSE: dict[str, dict[str, str]] = {
    "trend_following": {
        "idea": "Markets that start to trend tend to keep going for a while. Buy a break above the "
        "recent high, stay in while the trend holds, leave when it breaks the other way.",
        "rules": "- **Entry:** close above the highest high of the previous `entry_n` bars (and ADX "
        ">= `adx_min` if set). Shorts only if `allow_short` = 1 and the instrument can be shorted.\n"
        "- **Exit:** close below the lowest low of the previous `exit_n` bars.\n"
        "- **Stop:** `atr_mult` x ATR(14) from the entry, never closer than `min_stop_pct`; trails "
        "the close upward only (a trailing stop never loosens).",
        "fails": "Choppy, range-bound markets: repeated false breakouts, each a small loss. Expect "
        "a low win rate with a few large winners; many consecutive losses are normal.",
        "markets": "Liquid instruments on daily bars: equities, ETFs, futures, FX majors, crypto.",
    },
    "mean_reversion": {
        "idea": "In an uptrend, sharp short-term dips often bounce. Buy extreme weakness, sell the bounce.",
        "rules": "- **Entry (mode 0):** RSI(`rsi_n`) below `entry_rsi` while the close is above its "
        "`trend_n`-bar average. **Mode 1:** close below the lower Bollinger band under the same "
        "trend filter.\n- **Exit:** RSI above `exit_rsi` (mode 0) or back at the middle band "
        "(mode 1), or after `time_stop` bars.\n- **Stop:** a wide disaster stop at `atr_mult` x "
        "ATR (floored at `min_stop_pct`); the real exit is the signal or the time stop. Long only.",
        "fails": "A dip that is the start of a larger fall (the trend filter reduces but does not "
        "remove this): a high win rate hides occasional large losses. Do not judge it by win rate.",
        "markets": "Liquid equities and equity indices on daily bars.",
    },
    "opening_range_breakout": {
        "idea": "The first minutes of a session set a range; a decisive break of it can lead to a "
        "move in the same direction that day.",
        "rules": "- **Range:** high/low of the first `range_bars` bars of the session.\n"
        "- **Entry:** close above the range high (below the low if shorts allowed and enabled), "
        "once per day, not late in the session.\n- **Stop:** opposite side of the range, widened to "
        "`min_stop_pct` and skipped if that exceeds 4.8 x ATR.\n- **Exit:** flatten `flatten_after` "
        "bars into the session; never held overnight.",
        "fails": "Quiet days and false breakouts. Costs matter far more intraday. Under the shipped "
        "Balanced limits most signals are skipped or rejected (see Risk), so it ships **disabled**.",
        "markets": "Cash equities and index futures on 5/15/30-minute bars. A 'session' is one UTC "
        "day, which is right for every supported equity venue but not for 24-hour markets.",
    },
    "cross_sectional_momentum": {
        "idea": "Over months, recent winners tend to keep outperforming recent losers. Hold the strongest.",
        "rules": "- **Rank:** return over `lookback` bars skipping the latest `skip` (12-1 momentum).\n"
        "- **Rebalance:** every `rebalance_every` bars. Buy names in the top `top_fraction` that also "
        "trade above their `trend_n` average; exit holdings that drop out.\n"
        "- **Universe:** passed as `universe=[...]`; fixed up front so results do not depend on "
        "processing order.\n- **Stop:** wide disaster stop (`atr_mult` x ATR, floored).",
        "fails": "Momentum crashes (sharp reversals after a downturn), and a universe made of today's "
        "survivors, which flatters it. Needs at least `min_universe` instruments.",
        "markets": "A basket of liquid equities/ETFs on daily bars.",
    },
    "vol_targeted_core": {
        "idea": "Own a broad index while its trend is up and its volatility is tolerable; step aside "
        "when the trend breaks or volatility spikes. Sizing is left to the Risk Engine, which already "
        "scales positions down when volatility is high.",
        "rules": "- **Long** when the close is above its `trend_n` average (plus `buffer_pct`) and "
        "realised volatility (`vol_n` bars, annualised) is under `vol_cap`.\n- **Exit** when the "
        "close falls below the average (minus the buffer) or volatility exceeds the cap.\n"
        "- **Stop:** wide (`atr_mult` x ATR, floored); the regime filter is the real exit.",
        "fails": "Whipsaw around the average, and fast gap-downs that the filter reacts to only "
        "after the fact. Long only, so it cannot profit from a falling market.",
        "markets": "Broad index ETFs/futures on daily bars.",
    },
    "pairs_stat_arb": {
        "idea": "Two related instruments move together; when their price relationship stretches "
        "unusually far it tends to snap back. Sell the rich one, buy the cheap one.",
        "rules": "- **Spread:** ln A - beta x ln B, beta by least squares over `lookback` bars.\n"
        "- **Entry:** |z| >= `entry_z` (and below `stop_z`): sell the rich leg, buy the cheap one. "
        "Both legs or neither.\n- **Exit:** |z| <= `exit_z`, or |z| >= `stop_z` (relationship broken). "
        "Each leg has an ATR disaster stop.\n- **Pairs** are supplied as `pairs=[(A, B)]`.",
        "fails": "The relationship breaking permanently (a merger, a business change). Choosing "
        "pairs by in-sample correlation alone is the classic self-deception; test pairs "
        "out-of-sample. The short leg needs an instrument that can be sold short.",
        "markets": "Related equities or ETFs on daily bars, where shorting is available.",
    },
    "options_spreads": {
        "idea": "Sell an option spread whose maximum loss is known at entry (a bull put or bear call "
        "credit spread).",
        "rules": "**Not executable yet.** The platform has no option-chain model and no multi-leg order "
        "type, and a lone short option is not defined-risk, so enabling the strategy raises an error "
        "rather than trade one leg. What exists is `plan_credit_spread`, a tested pure function that "
        "picks strikes from an expected-move distance and checks credit/width and maximum loss.",
        "fails": "Selling spreads earns small credits most of the time and gives back more on a sharp "
        "move; the defined risk caps the loss per trade, not the frequency of losses.",
        "markets": "Liquid index/equity options once chains and multi-leg orders exist.",
    },
    "ai_swing": {
        "idea": "Let a model (the 'advisor') judge whether conditions favour a multi-day long, but keep "
        "all safety decisions out of its hands.",
        "rules": "- The advisor returns a direction (+1/0/-1) and a confidence (0-1). The strategy buys "
        "only on +1 with confidence >= `min_confidence`.\n- **Stop and size are never the advisor's:** the "
        "stop is `atr_mult` x ATR (floored), the size is the Risk Engine's.\n- **Exit** when advice "
        "turns neutral/negative or after `max_hold` bars.\n- **Fail closed:** an advisor that raises, "
        "or returns an invalid direction/confidence, produces no trade (and an exit if one is open).\n"
        "- The shipped `RuleBasedAdvisor` is deterministic (trend, momentum, RSI votes). A learned "
        "model implements the `Advisor` protocol and must pass walk-forward and the promotion gates.",
        "fails": "A model that fits noise: its in-sample results will look great. Trust only "
        "walk-forward out-of-sample results and the paper-trading gate.",
        "markets": "Liquid equities/ETFs on daily bars.",
    },
}


def render(info: StrategyInfo) -> str:
    cls = info.cls
    prose = PROSE[cls.id]
    req = cls.requirements()
    rows = "\n".join(
        f"| `{n}` | {p.default} | {p.low} to {p.high} (step {p.step}) | {p.description} |"
        for n, p in cls.parameters().items()
    )
    status = (
        "**Planned. Cannot run yet.**"
        if info.status != "ready"
        else (
            "Ready; **enabled by default**."
            if info.default_enabled
            else "Ready; **ships disabled**."
        )
    )
    tfs = ", ".join(sorted(t.value for t in req.timeframes))
    report = (
        f"\n## Walk-forward report\n\n[reports/{cls.id}.html](reports/{cls.id}.html) "
        f"([PDF](reports/{cls.id}.pdf)). **Synthetic data only**: it shows the machinery and how to "
        "read a report, not how the strategy performs in a real market.\n"
        if info.status == "ready"
        else "\n## Walk-forward report\n\nNone: the strategy cannot execute yet.\n"
    )
    return (
        f"# {cls.id}\n\n{info.summary}. {status}\n\n"
        "> No return is promised or implied. Simulated results are not a forecast. Read "
        "[the review checklist](README.md#review-checklist) before enabling anything.\n\n"
        f"## Idea\n\n{prose['idea']}\n\n## Rules\n\n{prose['rules']}\n\n"
        f"## Parameters\n\n| Name | Default | Range | Meaning |\n|---|---|---|---|\n{rows}\n\n"
        f"Timeframes: {tfs}. Minimum history: {req.min_history_bars} bars.\n\n"
        f"## Where it works\n\n{prose['markets']}\n\n## How it fails\n\n{prose['fails']}\n\n"
        f"## Risk\n\n{COMMON_RISK}\n{report}"
        "\n## How it is tested\n\n"
        "- Decision logic on hand-built price series (`tests/strategies/test_logic.py`).\n"
        "- A full backtest through the real Risk Engine, plus the truncation look-ahead check "
        "(`tests/strategies/test_in_engine.py`).\n"
        "- Parameter validation and ranges (`test_catalogue_is_complete_and_consistent`).\n"
    )


def readme() -> str:
    rows = "\n".join(
        f"| [{sid}]({sid}.md) | {i.status} | {'on' if i.default_enabled else 'off'} | {i.summary} |"
        for sid, i in sorted(CATALOGUE.items())
    )
    return f"""# Strategy library

> **No return is promised or implied.** Strategies are tools with known weaknesses. Simulated
> results, including everything in `reports/`, are not forecasts. The reports in this repository are
> generated from **synthetic** random data.

| Strategy | Status | Default | What it does |
|---|---|---|---|
{rows}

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
"""


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for sid, info in CATALOGUE.items():
        (OUT / f"{sid}.md").write_text(render(info), encoding="utf-8")
    (OUT / "README.md").write_text(readme(), encoding="utf-8")
    print(f"wrote {len(CATALOGUE) + 1} files to {OUT}")


if __name__ == "__main__":
    main()

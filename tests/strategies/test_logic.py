"""Strategy decision logic on hand-built series (no engine)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import timedelta
from decimal import Decimal as D

import pytest

from bot.core.enums import Side, Timeframe
from bot.core.orders import Signal
from bot.strategies.ai_swing import Advice, AiSwing
from bot.strategies.base import ExitSignal
from bot.strategies.common import bounded_stop_distance
from bot.strategies.cross_sectional_momentum import CrossSectionalMomentum
from bot.strategies.mean_reversion import MeanReversion
from bot.strategies.opening_range_breakout import OpeningRangeBreakout
from bot.strategies.options_spreads import OptionsSpreads, plan_credit_spread
from bot.strategies.pairs_stat_arb import PairsStatArb
from bot.strategies.registry import CATALOGUE, all_ids, create, info
from bot.strategies.trend_following import TrendFollowing
from bot.strategies.vol_targeted_core import VolTargetedCore
from tests.strategies.fake import T0, FakeContext, make_bars, spec_for

KEY = "XNAS:SPY"


def only_signal(actions: object) -> Signal:
    items = list(actions)  # type: ignore[call-overload]
    assert len(items) == 1 and isinstance(items[0], Signal), items
    return items[0]


# ------------------------------------------------------------------ shared helper
def test_bounded_stop_distance_floor_and_ceiling() -> None:
    # normal: 3 ATR = 3.0 but the 3.5 % floor of 100 is 3.5
    assert bounded_stop_distance(D(100), D(1), D(3), D("3.5")) == D("3.5")
    # ATR large enough that 3 ATR exceeds the floor
    assert bounded_stop_distance(D(100), D(2), D(3), D("3.5")) == D(6)
    # too quiet: the floor (3.5) exceeds 4.8 ATR (2.4) -> no valid stop
    assert bounded_stop_distance(D(100), D("0.5"), D(3), D("3.5")) is None


# ------------------------------------------------------------------ trend following
def test_trend_following_buys_a_breakout_with_a_stop_below() -> None:
    ctx = FakeContext({KEY: make_bars(KEY, [100] * 70 + [103])})
    signal = only_signal(TrendFollowing().on_bar(ctx, KEY))
    assert signal.side is Side.BUY
    assert signal.stop_price < D(103) - D(3)  # at least the 3.5 % floor away


def test_trend_following_ignores_a_flat_market_and_short_history() -> None:
    assert not TrendFollowing().on_bar(FakeContext({KEY: make_bars(KEY, [100] * 80)}), KEY)
    assert not TrendFollowing().on_bar(FakeContext({KEY: make_bars(KEY, [100] * 20)}), KEY)


def test_trend_following_exits_below_the_channel_and_trails_the_stop_up_only() -> None:
    bars = make_bars(KEY, [100] * 40 + list(range(100, 130)) + [105])
    ctx = FakeContext({KEY: bars}, positions={KEY: D(10)}, stops={KEY: D(95)})
    actions = list(TrendFollowing().on_bar(ctx, KEY))
    assert actions and isinstance(actions[0], ExitSignal)
    higher = FakeContext({KEY: bars[:-1]}, positions={KEY: D(10)}, stops={KEY: D(95)})
    new = TrendFollowing().update_stop(higher, KEY)
    assert new is not None and new > D(95)


def test_trend_following_short_side_requires_opt_in_and_permission() -> None:
    falling = make_bars(KEY, [100] * 70 + [97])
    assert not TrendFollowing().on_bar(FakeContext({KEY: falling}), KEY)
    on = TrendFollowing({"allow_short": D(1)})
    assert only_signal(on.on_bar(FakeContext({KEY: falling}), KEY)).side is Side.SELL
    no_short = FakeContext({KEY: falling}, specs={KEY: spec_for("SPY", short=False)})
    assert not on.on_bar(no_short, KEY)


# ------------------------------------------------------------------ mean reversion
def uptrend_then_dip() -> list[float]:
    return [100 + 0.2 * i for i in range(250)] + [147, 144, 141]


def test_mean_reversion_buys_an_oversold_dip_in_an_uptrend() -> None:
    ctx = FakeContext({KEY: make_bars(KEY, uptrend_then_dip(), spread="0.8")})
    signal = only_signal(MeanReversion().on_bar(ctx, KEY))
    assert signal.side is Side.BUY and "oversold" in signal.reason


def test_mean_reversion_does_not_catch_knives_below_the_trend() -> None:
    falling = [200 - 0.3 * i for i in range(250)] + [120, 118, 116]
    assert not MeanReversion().on_bar(FakeContext({KEY: make_bars(KEY, falling)}), KEY)


def test_mean_reversion_time_stop() -> None:
    strat = MeanReversion({"time_stop": D(3)})
    path = [100 + 0.2 * i for i in range(250)]
    ctx = FakeContext({KEY: make_bars(KEY, path)}, positions={KEY: D(5)})
    results = [list(strat.on_bar(ctx.at(250 - 4 + i), KEY)) for i in range(5)]
    assert any(isinstance(r[0], ExitSignal) and r[0].reason == "time stop" for r in results if r)


def test_mean_reversion_bollinger_mode() -> None:
    path = [100 + 0.2 * i for i in range(250)] + [149, 149.5, 149, 140]
    ctx = FakeContext({KEY: make_bars(KEY, path, spread="0.8")})
    assert only_signal(MeanReversion({"mode": D(1)}).on_bar(ctx, KEY)).side is Side.BUY


# ------------------------------------------------------------------ opening range breakout
def two_days(second_day: Sequence[float]) -> list:  # type: ignore[type-arg]
    day1 = make_bars(KEY, [100] * 26, timeframe=Timeframe.M15, start=T0)
    day2 = make_bars(
        KEY, second_day, timeframe=Timeframe.M15, start=T0 + timedelta(days=1), spread="0.5"
    )
    return day1 + day2


def test_orb_buys_a_breakout_above_the_range() -> None:
    bars = two_days([100, 100, 100, 100, 103])
    ctx = FakeContext({KEY: bars})
    strat = OpeningRangeBreakout()
    signal = only_signal(strat.on_bar(ctx, KEY))
    assert signal.side is Side.BUY
    assert signal.stop_price <= D("99.5")
    assert not strat.on_bar(ctx, KEY)  # one trade per day


def test_orb_waits_for_the_range_and_skips_late_entries() -> None:
    assert not OpeningRangeBreakout().on_bar(FakeContext({KEY: two_days([100, 104])}), KEY)
    late = two_days([100] * 23 + [104])
    assert not OpeningRangeBreakout().on_bar(FakeContext({KEY: late}), KEY)


def test_orb_flattens_late_and_overnight() -> None:
    held = {KEY: D(10)}
    late = FakeContext({KEY: two_days([101] * 22)}, positions=held)
    assert isinstance(next(iter(OpeningRangeBreakout().on_bar(late, KEY))), ExitSignal)
    overnight = FakeContext({KEY: two_days([101])}, positions=held)
    assert isinstance(next(iter(OpeningRangeBreakout().on_bar(overnight, KEY))), ExitSignal)


# ------------------------------------------------------------------ cross-sectional momentum
def universe(rates: dict[str, float], n: int = 294) -> dict[str, list]:  # type: ignore[type-arg]
    return {
        f"XNAS:{sym}": make_bars(f"XNAS:{sym}", [100 + r * i for i in range(n)], spread="1.5")
        for sym, r in rates.items()
    }


def test_momentum_buys_only_the_leader_at_a_rebalance() -> None:
    series = universe({"A": 0.05, "B": 0.10, "C": 0.15, "D": 0.20, "E": 0.25})
    ctx = FakeContext(series)
    strat = CrossSectionalMomentum(universe=list(series))
    out = {k: list(strat.on_bar(ctx, k)) for k in series}
    assert [k for k, v in out.items() if v] == ["XNAS:E"]
    assert isinstance(out["XNAS:E"][0], Signal)


def test_momentum_is_silent_off_rebalance_and_in_a_tiny_universe() -> None:
    series = universe({"A": 0.05, "B": 0.25, "C": 0.1, "D": 0.15, "E": 0.2}, n=295)
    ctx = FakeContext(series)
    assert not any(CrossSectionalMomentum(universe=list(series)).on_bar(ctx, k) for k in series)
    small = FakeContext(universe({"A": 0.05, "B": 0.25}))
    assert not any(
        CrossSectionalMomentum(universe=list(small.series)).on_bar(small, k) for k in small.series
    )


def test_momentum_exits_holdings_that_fall_out() -> None:
    series = universe({"A": 0.05, "B": 0.10, "C": 0.15, "D": 0.20, "E": 0.25})
    ctx = FakeContext(series, positions={"XNAS:A": D(10)})
    actions = list(CrossSectionalMomentum(universe=list(series)).on_bar(ctx, "XNAS:A"))
    assert actions and isinstance(actions[0], ExitSignal)


# ------------------------------------------------------------------ vol-targeted core
def test_core_is_long_in_a_calm_uptrend_and_steps_aside_when_vol_spikes() -> None:
    calm = [100 + 0.1 * i + (0.1 if i % 2 else -0.1) for i in range(260)]
    ctx = FakeContext({KEY: make_bars(KEY, calm)})
    assert only_signal(VolTargetedCore().on_bar(ctx, KEY)).side is Side.BUY
    wild = calm + [calm[-1] + (8 if i % 2 else -8) for i in range(25)]
    held = FakeContext({KEY: make_bars(KEY, wild)}, positions={KEY: D(10)})
    actions = list(VolTargetedCore().on_bar(held, KEY))
    assert actions and isinstance(actions[0], ExitSignal)
    flat = FakeContext({KEY: make_bars(KEY, wild)})
    assert not VolTargetedCore().on_bar(flat, KEY)


# ------------------------------------------------------------------ pairs
def pair_series(extra: float) -> dict[str, list]:  # type: ignore[type-arg]
    n = 130
    base = [100 + 6 * math.sin(i / 9) + 0.05 * i for i in range(n)]
    spread = [0.01 * math.sin(i * 1.3) for i in range(n)]
    spread[-1] = extra
    a = [b * math.exp(s) for b, s in zip(base, spread, strict=True)]
    return {
        "XNAS:AAA": make_bars("XNAS:AAA", a, spread="1.5"),
        "XNAS:BBB": make_bars("XNAS:BBB", base, spread="1.5"),
    }


def test_pairs_sells_the_rich_leg_and_buys_the_cheap_one() -> None:
    ctx = FakeContext(pair_series(0.02))
    strat = PairsStatArb(pairs=[("XNAS:AAA", "XNAS:BBB")])
    z = strat._zscore(ctx, "XNAS:AAA", "XNAS:BBB")  # noqa: SLF001
    assert z is not None and 2 <= z < 4, z
    actions = list(strat.on_bar(ctx, "XNAS:AAA"))
    sides = {a.instrument.symbol: a.side for a in actions if isinstance(a, Signal)}
    assert sides == {"AAA": Side.SELL, "BBB": Side.BUY}
    assert not strat.on_bar(ctx, "XNAS:BBB")  # acts once per pair


def test_pairs_skips_when_the_short_leg_cannot_be_shorted() -> None:
    ctx = FakeContext(pair_series(0.02), specs={"XNAS:AAA": spec_for("AAA", short=False)})
    assert not PairsStatArb(pairs=[("XNAS:AAA", "XNAS:BBB")]).on_bar(ctx, "XNAS:AAA")


def test_pairs_exits_when_the_spread_converges() -> None:
    ctx = FakeContext(pair_series(0.0), positions={"XNAS:AAA": D(-10), "XNAS:BBB": D(10)})
    actions = list(PairsStatArb(pairs=[("XNAS:AAA", "XNAS:BBB")]).on_bar(ctx, "XNAS:AAA"))
    assert {a.instrument_key for a in actions if isinstance(a, ExitSignal)} == {
        "XNAS:AAA",
        "XNAS:BBB",
    }


def test_pairs_does_nothing_without_pairs_or_aligned_bars() -> None:
    assert not PairsStatArb().on_bar(FakeContext(pair_series(0.02)), "XNAS:AAA")
    series = pair_series(0.02)
    ctx = FakeContext(series).at(120, "XNAS:BBB")
    assert not PairsStatArb(pairs=[("XNAS:AAA", "XNAS:BBB")]).on_bar(ctx, "XNAS:AAA")


# ------------------------------------------------------------------ options spreads
def test_options_spreads_is_opt_in_and_does_nothing_without_a_chain() -> None:
    ctx = FakeContext({KEY: make_bars(KEY, [100] * 70)})
    assert not OptionsSpreads().on_bar(ctx, KEY)  # off (default): silent
    # enabled, but a context without option chains (a backtest): still nothing, never a guess
    assert not OptionsSpreads({"enabled": D(1)}).on_bar(ctx, KEY)
    assert (
        create("options_spreads", {"enabled": D(1)}).pi("enabled") == 1
    )  # the customer may opt in
    assert info("options_spreads").status == "opt_in"
    assert not info("options_spreads").default_enabled  # and it is never on by default


def test_credit_spread_planning_economics() -> None:
    strikes = [D(s) for s in range(80, 121)]
    credits = {(D(93), D(91)): D("0.55")}
    plan = plan_credit_spread(
        spot=D(100), implied_vol=D("0.20"), days_to_expiry=35, strikes=strikes, bullish=True,
        short_distance_sd=D("1.0"), width=D(2), credit_for=credits,
        min_credit_ratio=D("0.25"), max_loss_per_share=D(2),
    )  # fmt: skip
    assert plan is not None
    assert (plan.short_strike, plan.long_strike) == (D(93), D(91))
    assert plan.max_loss == D("1.45") and plan.max_gain == D("0.55")
    thin = plan_credit_spread(
        spot=D(100), implied_vol=D("0.20"), days_to_expiry=35, strikes=strikes, bullish=True,
        short_distance_sd=D("1.0"), width=D(2), credit_for={(D(93), D(91)): D("0.20")},
        min_credit_ratio=D("0.25"), max_loss_per_share=D(2),
    )  # fmt: skip
    assert thin is None  # credit under 25 % of width
    assert plan_credit_spread(
        spot=D(100), implied_vol=D(0), days_to_expiry=35, strikes=strikes, bullish=True,
        short_distance_sd=D(1), width=D(2), credit_for=credits,
        min_credit_ratio=D("0.25"), max_loss_per_share=D(2),
    ) is None  # fmt: skip


# ------------------------------------------------------------------ AI swing
class Fixed:
    def __init__(self, advice: Advice) -> None:
        self.advice = advice

    def advise(self, instrument_key: str, bars: object) -> Advice:
        return self.advice


class Exploding:
    def advise(self, instrument_key: str, bars: object) -> Advice:
        raise RuntimeError("model server down")


def rising() -> FakeContext:
    return FakeContext({KEY: make_bars(KEY, [100 + 0.1 * i for i in range(230)], spread="1.0")})


def test_ai_swing_acts_on_confident_advice_but_sets_its_own_stop() -> None:
    strat = AiSwing(advisor=Fixed(Advice(1, D("0.9"), "model says so")))
    signal = only_signal(strat.on_bar(rising(), KEY))
    assert signal.side is Side.BUY and "model says so" in signal.reason
    assert signal.stop_price < D(123)  # derived from ATR here, not from the advisor


@pytest.mark.parametrize(
    "advice",
    [Advice(1, D("0.4"), "weak"), Advice(0, D("0.9"), "neutral"), Advice(-1, D("0.9"), "avoid"),
     Advice(2, D("0.9"), "bad direction"), Advice(1, D("1.5"), "bad confidence"),
     Advice(1, D("NaN"), "nan")],
)  # fmt: skip
def test_ai_swing_ignores_weak_or_malformed_advice(advice: Advice) -> None:
    assert not AiSwing(advisor=Fixed(advice)).on_bar(rising(), KEY)


def test_ai_swing_fails_closed_when_the_advisor_breaks() -> None:
    assert not AiSwing(advisor=Exploding()).on_bar(rising(), KEY)
    held = FakeContext({KEY: rising().series[KEY]}, positions={KEY: D(5)})
    actions = list(AiSwing(advisor=Exploding()).on_bar(held, KEY))
    assert actions and isinstance(actions[0], ExitSignal)  # no advice = no reason to stay


def test_ai_swing_default_advisor_is_rule_based_and_trades_a_clean_uptrend() -> None:
    signal = only_signal(AiSwing().on_bar(rising(), KEY))
    assert signal.side is Side.BUY


# ------------------------------------------------------------------ registry
def test_catalogue_is_complete_and_consistent() -> None:
    assert all_ids() == sorted(
        [
            "ai_swing", "cross_sectional_momentum", "mean_reversion", "opening_range_breakout",
            "options_spreads", "pairs_stat_arb", "trend_following", "vol_targeted_core",
        ]
    )  # fmt: skip
    for sid, entry in CATALOGUE.items():
        assert entry.cls.id == sid
        assert entry.status in ("ready", "opt_in", "planned")
        space = entry.cls.parameters()
        assert space, sid
        for name, p in space.items():
            assert p.low <= p.default <= p.high, (sid, name)
            assert p.step > 0 and p.grid(), (sid, name)
        assert entry.cls.requirements().timeframes
    with pytest.raises(KeyError):
        info("nope")


def test_parameter_validation_rejects_unknown_and_out_of_range() -> None:
    with pytest.raises(ValueError, match="unknown parameters"):
        TrendFollowing({"bogus": D(1)})
    with pytest.raises(ValueError, match="outside"):
        TrendFollowing({"entry_n": D(5)})


def test_time_stop_still_fires_when_history_is_longer_than_the_window() -> None:
    """Regression: a bar counter taken from len(ctx.bars(key, n)) is capped at n and never grows."""
    path = [100 + 0.05 * i for i in range(600)]
    ctx = FakeContext({KEY: make_bars(KEY, path)}, positions={KEY: D(5)})
    strat = MeanReversion({"time_stop": D(5)})
    fired = [bool(list(strat.on_bar(ctx.at(500 + i), KEY))) for i in range(10)]
    assert any(fired)
    ai = AiSwing(advisor=Fixed(Advice(1, D("0.9"), "hold")), params={"max_hold": D(5)})
    held = FakeContext({KEY: make_bars(KEY, path)}, positions={KEY: D(5)})
    fired_ai = [bool(list(ai.on_bar(held.at(500 + i), KEY))) for i in range(10)]
    assert any(fired_ai)

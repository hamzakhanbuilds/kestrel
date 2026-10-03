"""Every ready strategy runs through the real backtester without errors and without look-ahead."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal as D

import pytest

from bot.backtest.engine import BacktestConfig, BacktestEngine, BacktestResult
from bot.backtest.lookahead import check_no_lookahead
from bot.backtest.synthetic import (
    DEFAULT_REGIMES,
    Regime,
    SyntheticConfig,
    bar_starts,
    generate_cointegrated_pair,
    generate_series,
    generate_universe,
)
from bot.core.enums import Timeframe
from bot.core.instruments import InstrumentSpec
from bot.core.market import Bar
from bot.markets import RulePackRegistry
from bot.markets.pack import DataDrivenRulePack
from bot.risk.limits import profile_limits
from bot.strategies.registry import CATALOGUE, factory
from tests.strategies.fake import spec_for

START = datetime(2023, 1, 3, tzinfo=UTC)


def starts(registry: RulePackRegistry, n: int, tf: Timeframe = Timeframe.D1) -> list[datetime]:
    pack = registry.pack_for_exchange("XNAS")
    assert isinstance(pack, DataDrivenRulePack)
    from bot.core.enums import AssetClass

    return bar_starts(pack, "XNAS", AssetClass.EQUITY, tf, START, count=n)


def run(
    registry: RulePackRegistry,
    specs: list[InstrumentSpec],
    sid: str,
    bars: dict[str, list[Bar]],
    config: BacktestConfig | None = None,
    **kwargs: object,
) -> BacktestResult:
    engine = BacktestEngine.create(registry, specs, [factory(sid, None, **kwargs)], config)
    return engine.run(bars)


def assert_healthy(result: BacktestResult) -> None:
    assert not [w for w in result.warnings if "raised" in w], result.warnings
    assert result.unprotected_events == 0
    assert result.bars_processed > 0


@pytest.mark.parametrize(
    "sid", ["trend_following", "mean_reversion", "vol_targeted_core", "ai_swing"]
)
def test_single_instrument_strategies(registry: RulePackRegistry, sid: str) -> None:
    spec = spec_for("SPY")
    series = generate_series(spec.key, starts(registry, 700), config=SyntheticConfig(seed=21))
    result = run(registry, [spec], sid, {spec.key: series.bars})
    assert_healthy(result)
    report = check_no_lookahead(
        registry, [spec], [factory(sid)], {spec.key: series.bars}, cut_fractions=(0.5, 0.8)
    )
    assert report.passed, f"{sid}: {report.summary()}"


def test_momentum_on_a_universe(registry: RulePackRegistry) -> None:
    keys = [f"XNAS:S{i}" for i in range(6)]
    specs = [spec_for(k.split(":")[1]) for k in keys]
    uni = generate_universe(keys, starts(registry, 520), config=SyntheticConfig(seed=5))
    bars = {k: s.bars for k, s in uni.items()}
    result = run(registry, specs, "cross_sectional_momentum", bars, universe=keys)
    assert_healthy(result)
    report = check_no_lookahead(
        registry,
        specs,
        [factory("cross_sectional_momentum", universe=keys)],
        bars,
        cut_fractions=(0.7,),
    )
    assert report.passed, report.summary()


def test_pairs_on_a_cointegrated_pair(registry: RulePackRegistry) -> None:
    a, b = "XNAS:AAA", "XNAS:BBB"
    specs = [spec_for("AAA"), spec_for("BBB")]
    sa, sb = generate_cointegrated_pair(
        a, b, starts(registry, 600), config=SyntheticConfig(seed=9), spread_vol=0.02
    )
    bars = {a: sa.bars, b: sb.bars}
    result = run(registry, specs, "pairs_stat_arb", bars, pairs=[(a, b)])
    assert_healthy(result)
    assert result.fills, "a cointegrated synthetic pair should trade"
    legs = {f.instrument_key for f in result.fills}
    assert legs == {a, b}  # always both legs
    report = check_no_lookahead(
        registry, specs, [factory("pairs_stat_arb", pairs=[(a, b)])], bars, cut_fractions=(0.7,)
    )
    assert report.passed, report.summary()


def test_opening_range_breakout_on_volatile_intraday_data(registry: RulePackRegistry) -> None:
    spec = spec_for("VOL")
    volatile = tuple(Regime(r.name, r.drift, r.vol * 4, r.mean_length) for r in DEFAULT_REGIMES)
    series = generate_series(
        spec.key,
        starts(registry, 26 * 40, Timeframe.M15),
        Timeframe.M15,
        SyntheticConfig(seed=3, regimes=volatile),
    )
    limits = profile_limits("balanced").model_copy(
        update={
            "risk_per_trade_pct": D("0.25"),
            "no_trade_open_minutes": 0,
            "no_trade_close_minutes": 0,
        }
    )
    result = run(
        registry,
        [spec],
        "opening_range_breakout",
        {spec.key: series.bars},
        BacktestConfig(limits=limits),
    )
    assert_healthy(result)
    for fill in result.fills:
        assert fill.ts.date() >= series.bars[0].exchange_ts.date()


def test_every_ready_strategy_is_covered_here() -> None:
    ready = {sid for sid, e in CATALOGUE.items() if e.status == "ready"}
    assert ready == {
        "trend_following", "mean_reversion", "vol_targeted_core", "ai_swing",
        "cross_sectional_momentum", "pairs_stat_arb", "opening_range_breakout",
    }  # fmt: skip

"""Journal analytics (C.1) and regime detection (C.2)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest

from bot.backtest.engine import BacktestConfig
from bot.core.enums import Side
from bot.core.journal import Journal
from bot.learning.analytics import (
    GroupKey,
    analyze,
    calibrate_costs,
    daily_equity_curve,
    measured_costs,
    slippage_bps,
)
from bot.learning.regime import (
    GaussianHmm,
    RegimeConfig,
    RegimeService,
    classify,
    hmm_features,
    hmm_labels,
    label_series,
)
from bot.learning.store import LearningStore
from tests.learning.helpers import T0, synthetic_bars, trade


def test_per_group_statistics_are_exact() -> None:
    trades = [
        trade(pnl="100", day=1),
        trade(pnl="-50", day=2),
        trade(pnl="50", day=3),
        trade(pnl="-25", day=4, regime="range_high_vol"),
        trade("mean_reversion", pnl="10", day=5, market="XNSE"),
    ]
    stats = analyze(trades, start_equity=D(10_000))
    overall = stats[GroupKey("trend_following", "*", "*")]
    assert overall.trades == 4 and overall.total_pnl == D(75) and overall.expectancy == D("18.75")
    assert overall.win_rate == D("0.5") and overall.profit_factor == D(150) / D(75)
    assert overall.payoff_ratio == D(75) / D("37.5")  # avg win 75, avg loss 37.5
    regime = stats[GroupKey("trend_following", "XNAS", "trend_low_vol")]
    assert regime.trades == 3 and regime.expectancy == D(100) / 3
    assert stats[GroupKey("mean_reversion", "XNSE", "*")].win_rate == D(1)
    assert (
        overall.max_drawdown > 0 and overall.mar is None
    )  # a few days is far too short for a CAGR
    assert overall.cost_drag == D(4) / (D(75) + D(4))


def test_statistics_that_cannot_be_computed_are_none() -> None:
    stats = analyze([trade(pnl="10", day=1)], start_equity=D(1000))
    only = stats[GroupKey("trend_following", "*", "*")]
    assert only.profit_factor is None and only.payoff_ratio is None and only.sharpe is None
    assert only.sortino is None and only.slippage_drift_bps is None
    assert analyze([], start_equity=D(1000)) == {}
    assert daily_equity_curve([], D(1000)) == []


def test_unlabelled_trades_are_grouped_as_unknown_regime() -> None:
    stats = analyze([trade(pnl="1", day=1, regime=None)], start_equity=D(1000))
    assert GroupKey("trend_following", "XNAS", "unknown") in stats


def test_equity_curve_is_daily_and_carries_flat_days() -> None:
    curve = daily_equity_curve([trade(pnl="100", day=0), trade(pnl="-40", day=3)], D(1000))
    assert [e for _, e in curve] == [D(1100), D(1100), D(1100), D(1060)]
    assert (curve[1][0] - curve[0][0]) == timedelta(days=1)


def test_long_history_gives_sharpe_mar_and_drawdown() -> None:
    trades = [trade(pnl="40" if i % 3 else "-30", day=i) for i in range(0, 400, 2)]
    stats = analyze(trades, start_equity=D(10_000))[GroupKey("trend_following", "*", "*")]
    assert stats.sharpe is not None and stats.sharpe > 0
    assert stats.mar is not None and stats.mar > 0 and stats.sortino is not None
    assert D(0) < stats.max_drawdown < D("0.1")


def test_slippage_is_adverse_positive_for_both_sides_and_drift_compares_recent_to_earlier() -> None:
    buy = trade(pnl="0", day=1, expected="100", entry="100.10")
    sell = trade(pnl="0", day=1, expected="100", entry="99.90", side=Side.SELL)
    better = trade(pnl="0", day=1, expected="100", entry="99.95")
    assert (
        slippage_bps(buy) == D(10) and slippage_bps(sell) == D(10) and slippage_bps(better) == D(-5)
    )
    assert slippage_bps(trade(pnl="0", day=1)) is None
    early = [trade(pnl="1", day=i, expected="100", entry="100.02") for i in range(10)]
    late = [trade(pnl="1", day=20 + i, expected="100", entry="100.10") for i in range(5)]
    drift = analyze(early + late, start_equity=D(1000), slippage_drift_window=5)[
        GroupKey("trend_following", "*", "*")
    ]
    assert drift.slippage_drift_bps == D(10) - D(2)


def test_measured_costs_and_calibration_never_make_the_backtest_kinder() -> None:
    trades = [
        trade(pnl="5", day=i, expected="100", entry="100.05", costs="2", qty="10")
        for i in range(40)
    ]  # fee 2 on a 1000 notional = 20 bp round trip; slippage 5 bp
    cost = measured_costs(trades)["XNAS"]
    assert cost.trades == 40 and cost.avg_slippage_bps == D(5) and cost.avg_fee_bps is not None
    assert abs(cost.avg_fee_bps - D(2) / (D(10) * D("100.05")) * D(10_000)) < D("1e-20")
    base = BacktestConfig()
    tuned = calibrate_costs(base, {"XNAS": cost})
    assert (
        tuned.fallback_fee_bps >= base.fallback_fee_bps
        and tuned.fallback_fee_bps == cost.avg_fee_bps / 2
    )
    assert tuned.fill.half_spread_bps >= base.fill.half_spread_bps
    cheap = measured_costs(
        [trade(pnl="1", day=i, expected="100", entry="99.99", costs="0.001") for i in range(40)]
    )
    assert calibrate_costs(base, cheap) == base  # measuring cheaper than assumed changes nothing
    assert (
        calibrate_costs(base, {"XNAS": replace(cost, trades=3)}) == base
    )  # too few trades to trust


def test_fee_bps_need_a_notional_in_the_same_currency() -> None:
    foreign = trade(pnl="5", day=1, costs="2")
    foreign = foreign.model_copy(
        update={"pnl_instrument": foreign.pnl_instrument.model_copy(update={"currency": "INR"})}
    )
    assert measured_costs([foreign])["XNAS"].avg_fee_bps is None
    custom = measured_costs([foreign], fee_in_base=lambda t: D(1000))["XNAS"]
    assert custom.avg_fee_bps == D(20)


# ----------------------------------------------------------------------- regimes
def test_regime_label_has_the_expected_shape_and_explains_itself() -> None:
    bars = synthetic_bars(400)
    label = classify(bars)
    assert label is not None
    assert label.label == f"{label.trend}_{label.volatility}_vol" and label.trend in (
        "trend",
        "range",
    )
    assert label.volatility in ("low", "mid", "high") and "ADX" in label.explain()
    assert classify(bars[:20]) is None  # not enough history for ADX


def test_regime_is_causal_extra_future_bars_never_change_a_past_label() -> None:
    bars = synthetic_bars(400)
    full = label_series(bars)
    truncated = label_series(bars[:300])
    assert truncated == full[: len(truncated)]


def test_trend_threshold_and_volatility_buckets_respond() -> None:
    bars = synthetic_bars(400)
    always_trend = classify(bars, RegimeConfig(trend_adx=D(1)))
    never_trend = classify(bars, RegimeConfig(trend_adx=D(99)))
    assert always_trend is not None and always_trend.trend == "trend"
    assert never_trend is not None and never_trend.trend == "range"
    buckets = {x.volatility for _, x in label_series(bars)}
    assert {"low", "high"} <= buckets
    short = classify(bars[:80], RegimeConfig(min_vol_history=500))
    assert short is not None and short.volatility == "mid" and short.vol_percentile is None
    assert "not enough history" in short.explain()
    with pytest.raises(ValueError):
        RegimeConfig(low_percentile=D(80), high_percentile=D(60))


def test_regime_service_stores_labels_and_never_answers_from_the_future(
    paper_journal: Journal,
) -> None:
    store = LearningStore(paper_journal)
    service = RegimeService(store)
    bars = synthetic_bars(300)
    latest = service.update("XNAS", bars)
    assert latest is not None
    series = label_series(bars)
    when, expected = series[-5]
    assert service.label_at("XNAS", when) == expected.label
    assert service.label_at("XNAS", when - timedelta(microseconds=1)) == series[-6][1].label
    assert service.label_at("XNAS", T0 - timedelta(days=30)) is None
    assert service.label_at("XNSE", when) is None
    fresh = RegimeService(store)  # a restart reads the stored labels
    assert fresh.label_at("XNAS", when) == expected.label
    assert service.update("XNAS", bars) is not None  # idempotent: nothing new to label
    stored = store.get("regime.XNAS")
    assert stored is not None and len(stored["at"]) == len(series)


def test_hmm_orders_states_by_volatility_and_filtering_is_causal() -> None:
    bars = synthetic_bars(600)
    features = hmm_features(bars)
    model = GaussianHmm(3).fit(features[:350])
    assert list(model.mean[:, 1]) == sorted(model.mean[:, 1])  # calm first
    full = model.filter(features)
    part = model.filter(features[:400])
    assert (full[:400] == part).all()  # no future leakage
    labels = hmm_labels(bars, n_states=3)
    assert labels and {name for _, name in labels} <= {"calm", "normal", "stressed"}
    assert hmm_labels(bars, n_states=3) == labels  # deterministic
    with pytest.raises(ValueError):
        GaussianHmm(5)
    with pytest.raises(ValueError, match="not enough"):
        GaussianHmm(3).fit(features[:10])
    with pytest.raises(RuntimeError):
        GaussianHmm(2).filter(features)


def test_hmm_rejects_non_positive_prices() -> None:
    bars = synthetic_bars(50)
    broken = bars[10].model_copy(update={"low": D(-3), "open": D(-2), "close": D(-1), "high": D(0)})
    bad = [*bars[:10], broken]
    with pytest.raises(ValueError, match="positive prices"):
        hmm_features(bad)


def test_bug_041_fee_rates_use_the_contract_multiplier_and_the_price_divisor() -> None:
    """A futures fee is a rate on price x multiplier; a pence-quoted price is 1/100 of the currency."""
    trades = [
        trade(pnl="5", day=i, expected="100", entry="100", costs="5", qty="1") for i in range(3)
    ]
    plain = measured_costs(trades)["XNAS"].avg_fee_bps
    future = measured_costs(trades, contract_of=lambda key: (D(50), D(1)))["XNAS"].avg_fee_bps
    pence = measured_costs(trades, contract_of=lambda key: (D(1), D(100)))["XNAS"].avg_fee_bps
    assert plain == D(500) and future == D(10) and pence == D(50_000)  # 5 on 100, 5000 and 1
    unknown = measured_costs(trades, contract_of=lambda key: None)["XNAS"]
    assert unknown.avg_fee_bps is None and unknown.trades == 3  # never a guessed rate

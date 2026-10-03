"""Bar-based correlations for the Risk Engine's correlation check (gap G-12)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from bot.core.enums import Timeframe
from bot.core.market import Bar
from bot.runtime.correlation import BarCorrelations
from bot.runtime.state import BarStore
from tests.risk.conftest import h  # noqa: F401 - the Risk Engine harness fixture

T0 = datetime(2026, 9, 1, tzinfo=UTC)


def bar(key: str, i: int, close: D) -> Bar:
    ts = T0 + timedelta(days=i)
    return Bar(
        instrument_key=key, timeframe=Timeframe.D1, open=close, high=close, low=close,
        close=close, volume=D(1000), exchange_ts=ts, receive_ts=ts + timedelta(days=1),
    )  # fmt: skip


def store(series: dict[str, list[D]]) -> BarStore:
    bars = BarStore()
    for key, closes in series.items():
        for i, c in enumerate(closes):
            bars.add(bar(key, i, c))
    return bars


WAVE = [D(100) + D((i * 7) % 11) - D((i * 3) % 5) for i in range(40)]


def test_moving_together_is_close_to_one_and_mirrored_close_to_minus_one() -> None:
    twin = [c * 2 for c in WAVE]
    mirror = [D(300) - c for c in WAVE]
    corr = BarCorrelations(store({"A": WAVE, "B": twin, "C": mirror}), lookback=30, min_returns=10)
    assert corr.correlation("A", "B") == D(1)
    assert corr.correlation("A", "C") is not None and corr.correlation("A", "C") < D("-0.9")
    assert corr.correlation("B", "A") == corr.correlation("A", "B")


def test_too_little_shared_history_or_a_flat_series_is_unknown() -> None:
    corr = BarCorrelations(
        store({"A": WAVE, "B": WAVE[:5], "F": [D(50)] * 40}), lookback=30, min_returns=10
    )
    assert corr.correlation("A", "B") is None  # four shared returns
    assert corr.correlation("A", "F") is None  # no variance
    assert corr.correlation("A", "Z") is None  # no bars at all


def test_a_new_bar_refreshes_the_cached_value() -> None:
    bars = store({"A": WAVE, "B": [c * 2 for c in WAVE]})
    corr = BarCorrelations(bars, lookback=30, min_returns=10)
    assert corr.correlation("A", "B") == D(1)
    for i in range(40, 70):  # B starts moving against A
        bars.add(bar("A", i, D(100) + D(i % 4)))
        bars.add(bar("B", i, D(300) - D(i % 4) * 2))
    assert corr.correlation("A", "B") < D(0)


def test_bad_settings_are_refused() -> None:
    with pytest.raises(ValueError):
        BarCorrelations(BarStore(), lookback=10, min_returns=20)


async def test_a_correlated_cluster_is_capped_and_an_uncorrelated_one_is_not(h) -> None:  # type: ignore[no-untyped-def]
    """With real correlations the cluster limit applies to correlated positions only."""
    from bot.risk.limits import profile_limits  # noqa: PLC0415
    from tests.risk.harness import aapl, replace  # noqa: PLC0415

    other = aapl(instrument=aapl().instrument.model_copy(update={"symbol": "XOM"}))
    held = h.position(other, "150", "189.35")  # ~28 % of equity in XOM

    class Fixed:
        def __init__(self, value: D | None) -> None:
            self.value = value

        def correlation(self, a: str, b: str) -> D | None:
            return self.value

    limits = profile_limits("balanced")  # cluster limit 35 %
    assert limits.max_per_cluster_pct == 35
    together = h.evaluate(ctx=replace(h.ctx(book=(held,)), correlations=Fixed(D("0.9"))))
    assert not together.approved and "cluster" in together.reason
    apart = h.evaluate(ctx=replace(h.ctx(book=(held,)), correlations=Fixed(D("0.1"))))
    assert apart.approved, apart.reason

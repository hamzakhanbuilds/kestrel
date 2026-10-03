"""Point-in-time universes (bug class #4): entries only in names that were members on the signal date."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from bot.backtest.universe import Membership, PointInTimeUniverse, UniverseError
from bot.markets import RulePackRegistry
from tests.backtest.helpers import daily_bars, spy_spec
from tests.backtest.test_engine import BuyOnce, run


def test_membership_intervals_are_end_exclusive() -> None:
    u = PointInTimeUniverse(
        [Membership("A", date(2024, 1, 1), date(2024, 6, 1)), Membership("A", date(2024, 9, 1))]
    )
    assert u.contains("A", date(2024, 1, 1)) and u.contains("A", date(2024, 5, 31))
    assert not u.contains("A", date(2024, 6, 1)) and not u.contains("A", date(2024, 8, 31))
    assert u.contains("A", date(2030, 1, 1)) and not u.contains("B", date(2024, 2, 1))
    assert u.members(date(2024, 7, 1)) == frozenset()


def test_csv_loading_and_errors(tmp_path: Path) -> None:
    good = tmp_path / "sp500.csv"
    good.write_text(
        "instrument_key,start,end\nXNAS:AAPL,1999-11-01,\nXNYS:XYZ,2005-03-21,2012-07-02\n"
    )
    u = PointInTimeUniverse.from_csv(good, source="vendor X")
    assert (
        u.name == "sp500"
        and u.source == "vendor X"
        and u.instrument_keys == {"XNAS:AAPL", "XNYS:XYZ"}
    )
    assert u.contains("XNYS:XYZ", date(2010, 1, 4)) and not u.contains("XNYS:XYZ", date(2013, 1, 2))
    for body in (
        "instrument_key,start,end\nX,notadate,\n",
        "instrument_key,start,end\nX,2020-01-02,2019-01-01\n",
        "instrument_key,start,end\n,2020-01-02,\n",
        "instrument_key,start,end\n",
    ):
        bad = tmp_path / "bad.csv"
        bad.write_text(body)
        with pytest.raises(UniverseError):
            PointInTimeUniverse.from_csv(bad)


def test_an_entry_before_the_name_joined_is_refused(registry: RulePackRegistry) -> None:
    spec = spy_spec()
    bars = daily_bars(registry, spec)
    joined = bars[60].exchange_ts.date()
    universe = PointInTimeUniverse([Membership(spec.key, joined)], name="pit")
    early = run(registry, bars, BuyOnce(at_bar=50), universe=universe)
    assert not early.fills
    assert early.rejections["not a member of the point-in-time universe on the signal date"] == 1
    assert any("Point-in-time universe 'pit' used" in w for w in early.warnings)
    late = run(registry, bars, BuyOnce(at_bar=70), universe=universe)
    assert late.fills  # a member by then


def test_exits_still_work_after_a_name_leaves(registry: RulePackRegistry) -> None:
    spec = spy_spec()
    bars = daily_bars(registry, spec)
    left = bars[55].exchange_ts.date()
    universe = PointInTimeUniverse(
        [Membership(spec.key, bars[0].exchange_ts.date() - timedelta(days=1), left)]
    )
    result = run(registry, bars, BuyOnce(at_bar=50), universe=universe)
    assert (
        result.fills and result.trades
    )  # entered while a member, closed later (stop or end of data)


def test_without_a_universe_the_report_carries_the_survivorship_warning(
    registry: RulePackRegistry,
) -> None:
    result = run(registry, daily_bars(registry, spy_spec()), BuyOnce(at_bar=50))
    assert any(w.startswith("Survivorship: no point-in-time universe") for w in result.warnings)

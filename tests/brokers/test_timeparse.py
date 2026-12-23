"""Broker timestamps without a zone are refused, never read as local time (BUG-019)."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime

import pytest

from bot.brokers.alpaca.mapping import parse_time as alpaca_time
from bot.brokers.oanda.mapping import parse_time as oanda_time
from bot.brokers.schwab.adapter import parse_time as schwab_time
from bot.brokers.timeparse import utc_from
from bot.brokers.tradier.adapter import _parse_time as tradier_time
from bot.brokers.tradovate.adapter import parse_time as tradovate_time

PARSERS: dict[str, Callable[[str], datetime]] = {
    "alpaca": alpaca_time,
    "oanda": oanda_time,
    "schwab": schwab_time,
    "tradier": tradier_time,
    "tradovate": tradovate_time,
}


@pytest.fixture
def mumbai() -> Iterator[None]:
    """Run as if the computer's clock were set to India: a naive time would be misread by five and a half hours."""
    if not hasattr(time, "tzset"):  # Windows cannot change zone in a running process
        yield
        return
    old = os.environ.get("TZ")
    os.environ["TZ"] = "Asia/Kolkata"
    time.tzset()
    yield
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


@pytest.mark.parametrize("name", sorted(PARSERS))
def test_a_zoned_timestamp_is_read_the_same_on_any_machine(name: str, mumbai: None) -> None:
    assert PARSERS[name]("2026-10-01T09:30:00Z") == datetime(2026, 10, 1, 9, 30, tzinfo=UTC)
    assert PARSERS[name]("2026-10-01T09:30:00+00:00") == datetime(2026, 10, 1, 9, 30, tzinfo=UTC)
    assert PARSERS[name]("2026-10-01T15:00:00+05:30") == datetime(2026, 10, 1, 9, 30, tzinfo=UTC)


@pytest.mark.parametrize("name", sorted(PARSERS))
def test_a_timestamp_with_no_zone_is_refused(name: str, mumbai: None) -> None:
    with pytest.raises(ValueError, match="no time zone"):
        PARSERS[name]("2026-10-01T09:30:00")


def test_the_shared_helper_converts_and_refuses() -> None:
    assert utc_from(datetime(2026, 10, 1, 9, 30, tzinfo=UTC)) == datetime(
        2026, 10, 1, 9, 30, tzinfo=UTC
    )
    with pytest.raises(ValueError, match="no time zone"):
        utc_from(datetime(2026, 10, 1, 9, 30), what="fill time")

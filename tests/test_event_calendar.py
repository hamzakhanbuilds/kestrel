"""The event blackout's calendar in the running bot (SPEC §5, §8.3 check 12; gap G-11)."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from bot.data.events import (
    BUNDLED_CALENDAR,
    EventCategory,
    LayeredEventCalendar,
    MarketEvent,
    StaticEventCalendar,
    active_blackout,
)
from tests.risk.conftest import h  # noqa: F401 - the Risk Engine harness fixture
from tests.risk.harness import NOW, Harness, replace

ROOT = Path(__file__).resolve().parents[1]
BEFORE, AFTER = timedelta(minutes=30), timedelta(minutes=15)


def test_the_bundled_calendar_is_generated_from_the_tool() -> None:
    out = subprocess.run(
        [sys.executable, "tools/gen_event_calendar.py", "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        check=False,
    )
    assert out.returncode == 0, out.stdout + out.stderr


def test_the_bundled_calendar_loads_with_sources_and_an_end_date() -> None:
    cal = StaticEventCalendar.from_yaml(BUNDLED_CALENDAR)
    assert cal.valid_until == date(2027, 12, 31)
    events = cal.events_between(datetime(2026, 1, 1, tzinfo=UTC), datetime(2028, 1, 1, tzinfo=UTC))
    assert len(events) >= 40 and all(e.source for e in events)
    names = {e.name for e in events}
    assert {"FOMC decision", "US CPI", "RBI MPC decision", "ECB monetary policy decision"} <= names


def test_india_is_paused_while_the_rbi_dates_are_unpublished_and_other_markets_are_not() -> None:
    cal = StaticEventCalendar.from_yaml(BUNDLED_CALENDAR)
    for day in (datetime(2027, 4, 1, 5, tzinfo=UTC), datetime(2027, 12, 30, 5, tzinfo=UTC)):
        hit = active_blackout(cal, day, before=BEFORE, after=AFTER, exchange="XNSE")
        assert hit is not None and "RBI 2027-28" in hit.name
        assert active_blackout(cal, day, before=BEFORE, after=AFTER, exchange="XNAS") is None
    before = datetime(2027, 3, 30, 5, tzinfo=UTC)
    assert active_blackout(cal, before, before=BEFORE, after=AFTER, exchange="XNSE") is None


def test_announcement_times_are_converted_across_daylight_saving() -> None:
    cal = StaticEventCalendar.from_yaml(BUNDLED_CALENDAR)
    by = {(e.name, e.ts.date()): e.ts for e in cal.events_between(
        datetime(2026, 10, 1, tzinfo=UTC), datetime(2027, 4, 1, tzinfo=UTC))}  # fmt: skip
    assert by[("FOMC decision", date(2026, 10, 28))].hour == 18  # 14:00 EDT
    assert by[("FOMC decision", date(2026, 12, 9))].hour == 19  # 14:00 EST
    assert by[("ECB monetary policy decision", date(2026, 10, 29))] == datetime(
        2026, 10, 29, 13, 15, tzinfo=UTC
    )  # 14:15 CET (Europe left summer time on 25 October)
    assert by[("RBI MPC decision", date(2026, 10, 7))] == datetime(2026, 10, 7, 4, 30, tzinfo=UTC)


def test_an_event_with_a_duration_blacks_out_its_whole_span() -> None:
    boj = MarketEvent(
        name="BoJ",
        category=EventCategory.CENTRAL_BANK,
        ts=datetime(2026, 10, 30, 2, 0, tzinfo=UTC),
        markets=frozenset({"XTKS"}),
        duration_minutes=180,
    )
    cal = StaticEventCalendar([boj])
    kw = {"before": BEFORE, "after": AFTER, "exchange": "XTKS"}
    assert active_blackout(cal, boj.ts + timedelta(minutes=150), **kw) == boj
    assert active_blackout(cal, boj.ts + timedelta(minutes=194), **kw) == boj
    assert active_blackout(cal, boj.ts + timedelta(minutes=196), **kw) is None
    assert active_blackout(cal, boj.ts - timedelta(minutes=31), **kw) is None
    assert (
        active_blackout(cal, boj.ts + timedelta(minutes=60), **{**kw, "exchange": "XNYS"}) is None
    )


def test_the_customer_file_is_layered_on_top_and_reread_when_it_changes(tmp_path: Path) -> None:
    local = tmp_path / "events.yaml"
    cal = LayeredEventCalendar(local=local)
    at = datetime(2026, 11, 20, 14, 0, tzinfo=UTC)
    assert active_blackout(cal, at, before=BEFORE, after=AFTER, instrument_key="XNAS:AAPL") is None
    local.write_text(
        "valid_until: '2028-06-30'\nevents:\n"
        "  - {name: AAPL earnings, category: earnings, ts: '2026-11-20T14:00:00Z',"
        " instrument_keys: [XNAS:AAPL]}\n",
        encoding="utf-8",
    )
    hit = active_blackout(cal, at, before=BEFORE, after=AFTER, instrument_key="XNAS:AAPL")
    assert hit is not None and hit.name == "AAPL earnings"
    assert cal.valid_until == date(2028, 6, 30)  # the later of the two ends
    local.write_text("events: [{name: broken", encoding="utf-8")
    assert cal.valid_until == date(2027, 12, 31)  # the broken file is ignored, the bundle stays
    assert cal.problem and "events.yaml" in cal.problem


def test_an_ended_calendar_refuses_new_entries_but_not_exits(h: Harness) -> None:
    ended = StaticEventCalendar([], valid_until=NOW.date() - timedelta(days=1))
    decision = h.evaluate(ctx=replace(h.ctx(), events=ended))
    assert not decision.approved and "event calendar ends" in decision.reason
    current = StaticEventCalendar([], valid_until=NOW.date() + timedelta(days=30))
    assert h.evaluate(ctx=replace(h.ctx(), events=current)).approved
    from bot.core.enums import Side  # noqa: PLC0415
    from tests.risk.harness import aapl  # noqa: PLC0415

    spec = aapl()
    ctx = replace(h.ctx(book=(h.position(spec, "100", "189.35"),)), events=ended)
    assert h.engine.evaluate_exit(h.exit_request(spec, Side.SELL, "10"), ctx).approved

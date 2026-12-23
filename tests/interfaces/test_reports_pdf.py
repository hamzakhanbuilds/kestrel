"""The monthly statement and the PDF reports: computed from the journal, never estimated, and reachable from every surface."""

from __future__ import annotations

import json
import stat
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bot.core.journal.records import TradeRecord
from bot.interfaces.ops import PARITY, Caller, run_op
from bot.interfaces.pdf_reports import render_pdf, report_filename
from bot.interfaces.reports import (
    PERIODS,
    Report,
    Section,
    build_monthly_report,
    build_report,
)
from bot.interfaces.service import ControlError, ControlPlane, FeatureUnavailableError
from tests.interfaces.conftest import *  # noqa: F403
from tests.learning.helpers import trade
from tests.oms.rig import Rig

CALLER = Caller("alice", "cli")


def closed_on(when: datetime, pnl: str) -> TradeRecord:
    base = trade(pnl=pnl, day=0)
    shift = when - base.closed_at
    return TradeRecord(
        **{
            **base.model_dump(),
            "signal_ts": base.signal_ts + shift,
            "order_ts": base.order_ts + shift,
            "entry_fill_ts": base.entry_fill_ts + shift,
            "closed_at": base.closed_at + shift,
        }
    )


async def test_the_monthly_statement_adds_the_day_by_day_results_and_the_largest_fall(
    rig: Rig, plane: ControlPlane
) -> None:
    now = plane.clock.now()
    first = datetime(now.year, now.month, 1, 10, tzinfo=UTC)
    for offset, pnl in ((0, "100"), (1, "-40"), (1, "-30"), (2, "20")):
        plane.journal.record_trade(closed_on(first + timedelta(days=offset, minutes=offset), pnl))
    report = await build_monthly_report(plane)
    sections = {s.heading: dict(s.rows) for s in report.sections}
    assert report.title == "Monthly performance statement"
    assert report.period_start == datetime(now.year, now.month, 1, tzinfo=UTC)
    assert sections["Trades"]["Closed trades"] == "4"
    assert sections["Trades"]["Net result"].startswith("50.00")
    days = sections["Day by day (realised, UTC)"]
    assert list(days.values())[:3] == ["100.00 USD", "-70.00 USD", "20.00 USD"]
    assert sections["Largest fall of the running realised total"]["Peak to trough"] == "70.00 USD"
    text = report.as_text()
    assert "percent" not in text.lower() and "guarantee" not in text.lower()


async def test_trades_outside_the_month_are_not_counted(rig: Rig, plane: ControlPlane) -> None:
    now = plane.clock.now()
    start = datetime(now.year, now.month, 1, tzinfo=UTC)
    plane.journal.record_trade(closed_on(start - timedelta(hours=3), "999"))  # last month
    plane.journal.record_trade(closed_on(start + timedelta(hours=3), "10"))
    sections = {s.heading: dict(s.rows) for s in (await build_monthly_report(plane)).sections}
    assert sections["Trades"]["Closed trades"] == "1"


async def test_an_empty_month_says_so_instead_of_showing_zero_results(
    rig: Rig, plane: ControlPlane
) -> None:
    sections = {s.heading: dict(s.rows) for s in (await build_monthly_report(plane)).sections}
    assert sections["Day by day (realised, UTC)"] == {"(no closed trades)": ""}


async def test_build_report_knows_exactly_three_periods(rig: Rig, plane: ControlPlane) -> None:
    assert PERIODS == ("daily", "weekly", "monthly")
    for period in PERIODS:
        assert (await build_report(plane, period)).title
    with pytest.raises(ValueError, match="unknown report period"):
        await build_report(plane, "yearly")


def test_the_pdf_is_a_real_pdf_with_the_reports_text_and_private_permissions(
    tmp_path: Path,
) -> None:
    report = Report(
        "Weekly <report> & more",
        datetime(2026, 9, 7, tzinfo=UTC),
        datetime(2026, 9, 14, tzinfo=UTC),
        (Section("Trades", (("Closed trades", "3"), ("Net result", "12.00 USD"))),),
    )
    path = render_pdf(report, tmp_path / "reports")
    assert path.name == report_filename(report) == "weekly-report-more-20260907-20260914.pdf"
    data = path.read_bytes()
    assert data.startswith(b"%PDF-") and b"%%EOF" in data[-1024:]
    if sys.platform != "win32":  # Windows has no POSIX file modes
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not [p for p in path.parent.iterdir() if p.name.endswith(".tmp")]


async def test_the_pdf_operation_writes_into_the_configured_folder_and_is_audited(
    rig: Rig, plane: ControlPlane, tmp_path: Path
) -> None:
    with pytest.raises(FeatureUnavailableError, match="not configured"):
        await run_op(plane, "report_pdf", {"period": "daily"}, CALLER)
    plane.reports_dir = tmp_path / "reports"
    result = await run_op(plane, "report_pdf", {"period": "monthly"}, CALLER)
    assert Path(result["path"]).parent == tmp_path / "reports" and Path(result["path"]).is_file()
    json.dumps(result)
    audit = [
        e["payload"]
        for e in plane.journal_events(event_type="system", limit=50)
        if e["payload"].get("control") == "report_pdf"
    ]
    assert audit and audit[-1]["by"] == "alice" and audit[-1]["period"] == "monthly"
    with pytest.raises(ControlError, match="period must be one of"):
        await run_op(plane, "report_pdf", {"period": "yearly"}, CALLER)


def test_reports_are_in_the_parity_table() -> None:
    assert PARITY["report_monthly"][1] == "report-monthly"
    assert PARITY["report_pdf"] == ("GET /api/report/{period}/pdf", "report-pdf")

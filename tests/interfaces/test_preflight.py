"""Live Preflight (TASK 4 A.2): every check, when it fails on its own, blocks LIVE start-up and says how to fix it."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest

from bot.brokers.base import HealthStatus
from bot.brokers.paper import PaperBroker
from bot.core.clock import ClockCheck, FixedClock
from bot.data.events import StaticEventCalendar
from bot.data.instrument_master import MasterStatus
from bot.interfaces.preflight import CheckStatus, LivePreflight, PreflightInputs, PreflightReport

NOW = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)


class _Crypto(PaperBroker):
    """A paper broker that also answers the crypto key-permission probe."""

    def __init__(self, answer: bool | None, **kw: Any) -> None:
        super().__init__(**kw)
        self.answer = answer

    async def withdrawals_disabled(self) -> bool | None:
        return self.answer


async def run(inputs: PreflightInputs) -> PreflightReport:
    return await LivePreflight(inputs).run()


def failed(report: PreflightReport) -> set[str]:
    return {r.name.split(":")[0] for r in report.failures}


async def test_everything_good_passes_and_is_journaled(good: PreflightInputs) -> None:
    report = await run(good)
    assert report.passed, report.as_text()
    assert "PASSED" in report.as_text()
    assert any(e.payload.get("passed") is True for e in good.journal.events())  # type: ignore[attr-defined]


def _down() -> Callable[..., Any]:
    async def health() -> HealthStatus:
        return HealthStatus(ok=False, detail="session expired", checked_at=NOW)

    return health


async def _false() -> bool:
    return False


async def _boom() -> bool:
    raise ConnectionError("telegram API unreachable")


async def _other_ip() -> str | None:
    return "198.51.100.9"


async def _no_ip() -> str | None:
    return None


def _raise() -> object:
    raise ValueError("risk_limits.yaml does not match its signature")


CASES: dict[str, Callable[[PreflightInputs], PreflightInputs]] = {
    "license": lambda g: replace(g, license_gate=lambda: "license expired"),
    "license_missing": lambda g: replace(g, license_gate=None),
    "broker_account_mismatch": lambda g: replace(g, expected_accounts={"alpaca": "LIVE-999"}),
    "broker_account_unset": lambda g: replace(g, expected_accounts={}),
    "broker_none": lambda g: replace(g, adapters={}),
    "market_data_stale": lambda g: replace(g, clock=FixedClock(NOW + timedelta(minutes=5))),
    "market_data_missing": lambda g: replace(g, last_quote=lambda key: None),
    "clock": lambda g: replace(
        g, clock_check=lambda: ClockCheck(False, D(900), "pool", D(500), "clock drift 900 ms")
    ),
    "reconciliation": lambda g: replace(
        g, reconciliation=lambda: {"alpaca": "position_quantity XNAS:AAPL"}
    ),
    "risk_limits": lambda g: replace(g, load_limits=_raise),
    "static_ip": lambda g: replace(g, static_ips={"alpaca": "203.0.113.200"}),
    "static_ip_lookup": lambda g: replace(
        g, static_ips={"alpaca": "203.0.113.7"}, public_ip=_no_ip
    ),
    "instrument_master": lambda g: replace(
        g,
        master_status=lambda: MasterStatus(
            False, ["kite"], [], ["kite: no instrument file loaded"]
        ),
    ),
    "calendar": lambda g: replace(g, registry=None),
    "kill_switch_unreachable": lambda g: replace(
        g, kill_switch_channels={"dashboard": _false, "telegram": _boom}
    ),
    "kill_switch_unconfigured": lambda g: replace(g, kill_switch_channels={}),
    "disk": lambda g: replace(g, min_free_mb=10**9),
    "disk_percent": lambda g: replace(g, min_free_mb=1, min_free_percent=D(100)),
    "event_calendar_missing": lambda g: replace(g, event_calendar=None),
    "event_calendar_ended": lambda g: replace(
        g, event_calendar=StaticEventCalendar([], valid_until=NOW.date() - timedelta(days=1))
    ),
}
EXPECTED = {
    "license": "license",
    "license_missing": "license",
    "broker_account_mismatch": "broker",
    "broker_account_unset": "broker",
    "broker_none": "broker",
    "market_data_stale": "market_data",
    "market_data_missing": "market_data",
    "clock": "clock",
    "reconciliation": "reconciliation",
    "risk_limits": "risk_limits",
    "static_ip": "static_ip",
    "static_ip_lookup": "static_ip",
    "instrument_master": "instrument_master",
    "calendar": "calendar",
    "kill_switch_unreachable": "kill_switch",
    "kill_switch_unconfigured": "kill_switch",
    "disk": "disk_space",
    "disk_percent": "disk_space",
    "event_calendar_missing": "event_calendar",
    "event_calendar_ended": "event_calendar",
}


@pytest.mark.parametrize("case", sorted(CASES))
async def test_each_failing_check_blocks_live_start(good: PreflightInputs, case: str) -> None:
    report = await run(CASES[case](good))
    assert not report.passed
    assert EXPECTED[case] in failed(report), report.as_text()
    assert all(r.fix for r in report.failures)  # every failure says what to do


async def test_unhealthy_broker_blocks(good: PreflightInputs) -> None:
    broker = good.adapters["alpaca"]
    broker.health = _down()  # type: ignore[method-assign]
    assert "broker" in failed(await run(good))


async def test_expired_or_short_session_blocks(good: PreflightInputs) -> None:
    broker = good.adapters["alpaca"]
    broker.session_expires_at = NOW + timedelta(hours=2)  # type: ignore[attr-defined]
    assert "session" in failed(await run(good))
    broker.session_expires_at = NOW - timedelta(minutes=1)  # type: ignore[attr-defined]
    assert "session" in failed(await run(good))
    broker.session_expires_at = NOW + timedelta(hours=20)  # type: ignore[attr-defined]
    assert (await run(good)).passed


async def test_crypto_withdrawal_permission(good: PreflightInputs) -> None:
    for answer, status in (
        (True, CheckStatus.PASS),
        (False, CheckStatus.FAIL),
        (None, CheckStatus.WARN),
    ):
        crypto = _Crypto(answer, name="ccxt:binance", clock=good.clock, specs={})
        crypto.connected = True
        report = await run(
            replace(
                good,
                adapters={**good.adapters, "ccxt:binance": crypto},
                expected_accounts={**good.expected_accounts, "ccxt:binance": "paper-1"},
            )
        )
        (row,) = [r for r in report.results if r.name == "crypto_key:ccxt:binance"]
        assert row.status is status
    assert True


async def test_unwritable_data_dir_blocks(good: PreflightInputs, tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    report = await run(replace(good, data_dir=blocker / "sub"))
    assert "data_dir" in failed(report)


async def test_a_crashing_check_fails_closed(good: PreflightInputs) -> None:
    def explode() -> dict[str, str]:
        raise RuntimeError("bug in a check")

    report = await run(replace(good, reconciliation=explode))
    assert not report.passed and any("crashed" in r.detail for r in report.failures)


async def test_an_event_calendar_near_its_end_is_a_warning_not_a_failure(
    good: PreflightInputs,
) -> None:
    near = StaticEventCalendar([], valid_until=NOW.date() + timedelta(days=5))
    report = await run(replace(good, event_calendar=near))
    assert report.passed
    warn = [r for r in report.results if r.name == "event_calendar"]
    assert warn and warn[0].status is CheckStatus.WARN and "5 day" in warn[0].detail


async def test_fee_rules_must_cover_today_and_warn_before_they_end(good: PreflightInputs) -> None:
    """G-15: an order whose costs cannot be computed is refused, so a market whose fee data has run
    out fails the preflight, with a warning two weeks earlier."""
    checks = await LivePreflight(good)._fee_rules()  # noqa: SLF001
    assert [c.status for c in checks] == [CheckStatus.PASS]  # US fees run to 31 Dec 2026
    soon = replace(good, clock=FixedClock(datetime(2026, 12, 24, 15, 0, tzinfo=UTC)))
    warn = await LivePreflight(soon)._fee_rules()  # noqa: SLF001
    assert warn[0].status is CheckStatus.WARN and "2026-12-31" in warn[0].detail
    late = replace(good, clock=FixedClock(datetime(2027, 1, 5, 15, 0, tzinfo=UTC)))
    ended = await LivePreflight(late)._fee_rules()  # noqa: SLF001
    assert ended[0].status is CheckStatus.FAIL and "update the fee data" in ended[0].detail


def test_fee_coverage_follows_consecutive_versions(good: PreflightInputs) -> None:
    from datetime import date  # noqa: PLC0415

    pack = good.registry.pack_for_exchange("XNAS")  # type: ignore[union-attr]
    assert pack.fees_covered_until(date(2026, 6, 1)) == date(2026, 12, 31)  # type: ignore[union-attr]
    india = good.registry.pack_for_exchange("XNSE")  # type: ignore[union-attr]
    india.fees_covered_until(date(2026, 10, 3))  # type: ignore[union-attr]

"""Shared fixtures for the interface tests."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from bot.brokers.paper import PaperBroker
from bot.core.clock import ClockCheck, FixedClock
from bot.core.journal import Journal
from bot.core.market import Quote
from bot.data.events import StaticEventCalendar
from bot.data.freshness import FreshnessGuard
from bot.data.instrument_master import MasterStatus
from bot.interfaces.preflight import PreflightInputs
from bot.markets import RulePackRegistry
from tests.risk.harness import aapl

NOW = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)


@pytest.fixture
def good(
    tmp_path: Path, paper_journal: Journal, registry: RulePackRegistry
) -> Iterator[PreflightInputs]:
    clock = FixedClock(NOW)
    spec = aapl()
    broker = PaperBroker(name="alpaca", clock=clock, specs={spec.key: spec})
    broker.connected = True
    quote = Quote(
        instrument_key=spec.key,
        bid=D("189.99"),
        ask=D("190.00"),
        last=D("190"),
        exchange_ts=NOW,
        receive_ts=NOW,
    )
    broker.set_quote(quote)

    async def yes() -> bool:
        return True

    async def ip() -> str | None:
        return "203.0.113.7"

    yield PreflightInputs(
        clock=clock,
        journal=paper_journal,
        data_dir=tmp_path,
        adapters={"alpaca": broker},
        expected_accounts={"alpaca": "paper-1"},
        instruments={"alpaca": [spec.instrument]},
        last_quote=lambda key: quote if key == spec.key else None,
        freshness=FreshnessGuard(),
        clock_check=lambda: ClockCheck(True, D(3), "pool.ntp.org", D(500), "drift 3 ms"),
        reconciliation=dict,
        load_limits=object,
        public_ip=ip,
        static_ips={},
        master_status=lambda: MasterStatus(True),
        registry=registry,
        kill_switch_channels={"dashboard": yes, "telegram": yes},
        license_gate=lambda: None,
        event_calendar=StaticEventCalendar([], valid_until=NOW.date() + timedelta(days=60)),
        min_free_mb=1,
        min_free_percent=D(0),  # the percentage rule has its own case (disk_percent)
    )


@pytest.fixture
def good_inputs(good: PreflightInputs) -> PreflightInputs:
    return good


# ---------------------------------------------------------------- a fully wired control plane over the OMS rig
from datetime import datetime as _dt  # noqa: E402

from bot.core.enums import Mode  # noqa: E402
from bot.interfaces.modes import ModeController, ModeStore, OpenPositionInfo  # noqa: E402
from bot.interfaces.service import ControlPlane, StrategySwitchboard  # noqa: E402
from bot.oms import OmsKillSwitch  # noqa: E402
from bot.risk.signing import write_signed_limits  # noqa: E402
from tests.oms.conftest import make_rig, rig  # noqa: E402, F401
from tests.oms.rig import Rig  # noqa: E402

GOOD_CODE = "123456"


class FakeAuthorizer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def verify(self, user: str, code: str, now: _dt) -> bool:
        self.calls.append((user, code))
        return code == GOOD_CODE


@pytest.fixture
def authorizer() -> FakeAuthorizer:
    return FakeAuthorizer()


@pytest.fixture
def plane(rig: Rig, tmp_path: Path, authorizer: FakeAuthorizer) -> ControlPlane:  # noqa: F811
    h = rig.h
    kill = h.system.kill_switch(OmsKillSwitch(rig.manager), h.clock)
    modes = ModeController(
        store=ModeStore(tmp_path / "modes", Mode.PAPER),
        authorizer=authorizer,
        clock=h.clock,
        trading_active=lambda: False,
        open_positions=lambda: [
            OpenPositionInfo(p.adapter, p.instrument_key, p.quantity)
            for p in rig.manager.positions()
        ],
        journal=h.journal,
    )

    def save(limits: object) -> None:
        write_signed_limits(limits, h.limits_path, h.limits_keys, h.ceilings)  # type: ignore[arg-type]

    return ControlPlane(
        clock=h.clock,
        journal=h.journal,
        system=h.system,
        oms=rig.manager,
        kill=kill,
        modes=modes,
        authorizer=authorizer,
        switchboard=StrategySwitchboard(h.journal),
        strategies=lambda: [("trend_following", "1.0"), ("mean_reversion", "1.0")],
        save_limits=save,
        load_limits=lambda: h.system.limits_source.current().customer,
        trading_day=lambda: h.clock.now().date(),
    )

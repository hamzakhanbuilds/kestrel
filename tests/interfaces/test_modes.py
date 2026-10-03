"""Modes (TASK 4 A.1): LIVE is the default; switching needs stopped trading, flat/confirmed positions and 2FA;
the start-up gate refuses LIVE without a passing preflight; paper and live never share a database."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

import pytest

from bot.core.clock import FixedClock
from bot.core.config import load_config
from bot.core.enums import Mode
from bot.core.journal import EventType, Journal
from bot.interfaces.modes import (
    ModeController,
    ModeState,
    ModeStateError,
    ModeStore,
    ModeSwitchError,
    OpenPositionInfo,
    StartupBlockedError,
    StartupGate,
)
from bot.interfaces.preflight import PreflightInputs

NOW = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)
GOOD_CODE = "123456"


class _Auth:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def verify(self, user: str, code: str, now: datetime) -> bool:
        self.calls.append((user, code))
        return code == GOOD_CODE


class _Env:
    """Trading flag + position book the controller observes, and a flattener that empties it."""

    def __init__(self) -> None:
        self.active = False
        self.positions: list[OpenPositionInfo] = []
        self.flatten_calls = 0
        self.flatten_works = True

    async def flatten(self) -> int:
        self.flatten_calls += 1
        if not self.flatten_works:
            return 0
        closed = len(self.positions)
        self.positions.clear()
        return closed


def make(
    tmp_path: Path, journal: Journal | None = None, default: Mode = Mode.LIVE
) -> tuple[ModeController, _Env, _Auth, ModeStore]:
    env, auth = _Env(), _Auth()
    store = ModeStore(tmp_path, default)
    controller = ModeController(
        store=store,
        authorizer=auth,
        clock=FixedClock(NOW),
        trading_active=lambda: env.active,
        open_positions=lambda: list(env.positions),
        journal=journal,
        flatten=env.flatten,
    )
    return controller, env, auth, store


def test_live_is_the_shipped_default_and_the_config_agrees(tmp_path: Path) -> None:
    controller, *_ = make(tmp_path)
    assert controller.current is Mode.LIVE
    assert load_config(env={}).mode is Mode.LIVE


async def test_switch_to_paper_and_back_needs_2fa_each_time(tmp_path: Path) -> None:
    controller, _, auth, store = make(tmp_path)
    result = await controller.switch(Mode.PAPER, user="owner", code=GOOD_CODE)
    assert (result.previous, result.current) == (Mode.LIVE, Mode.PAPER)
    assert not result.preflight_required
    assert store.load().mode is Mode.PAPER  # persisted: survives a restart
    again = ModeController(
        store=ModeStore(tmp_path),
        authorizer=auth,
        clock=FixedClock(NOW),
        trading_active=lambda: False,
        open_positions=list,
    )
    assert again.current is Mode.PAPER
    back = await again.switch(Mode.LIVE, user="owner", code=GOOD_CODE)
    assert back.preflight_required and back.current is Mode.LIVE
    assert len(auth.calls) == 2


async def test_wrong_2fa_code_changes_nothing(tmp_path: Path) -> None:
    controller, _, _, store = make(tmp_path)
    with pytest.raises(ModeSwitchError, match="2FA"):
        await controller.switch(Mode.PAPER, user="owner", code="000000")
    assert controller.current is Mode.LIVE
    assert not store.path.exists()


async def test_switch_refused_while_trading_is_running(tmp_path: Path) -> None:
    controller, env, auth, _ = make(tmp_path)
    env.active = True
    with pytest.raises(ModeSwitchError, match="Stop trading"):
        await controller.switch(Mode.PAPER, user="owner", code=GOOD_CODE)
    assert not auth.calls  # a refused switch does not burn a 2FA code


async def test_open_positions_must_be_flattened_or_confirmed(tmp_path: Path) -> None:
    controller, env, _, _ = make(tmp_path)
    env.positions = [OpenPositionInfo("alpaca", "XNAS:AAPL", D(10))]
    with pytest.raises(ModeSwitchError, match="open"):
        await controller.switch(Mode.PAPER, user="owner", code=GOOD_CODE)
    kept = await controller.switch(
        Mode.PAPER, user="owner", code=GOOD_CODE, confirm_open_positions=True
    )
    assert (
        kept.left_open == (OpenPositionInfo("alpaca", "XNAS:AAPL", D(10)),) and kept.flattened == 0
    )


async def test_flatten_option_closes_positions_before_switching(tmp_path: Path) -> None:
    controller, env, _, _ = make(tmp_path)
    env.positions = [
        OpenPositionInfo("alpaca", "XNAS:AAPL", D(10)),
        OpenPositionInfo("alpaca", "XNAS:MSFT", D(-5)),
    ]
    result = await controller.switch(Mode.PAPER, user="owner", code=GOOD_CODE, flatten=True)
    assert result.flattened == 2 and not result.left_open and env.flatten_calls == 1


async def test_failed_flatten_keeps_the_current_mode(tmp_path: Path) -> None:
    controller, env, _, store = make(tmp_path)
    env.positions = [OpenPositionInfo("alpaca", "XNAS:AAPL", D(10))]
    env.flatten_works = False
    with pytest.raises(ModeSwitchError, match="still open"):
        await controller.switch(Mode.PAPER, user="owner", code=GOOD_CODE, flatten=True)
    assert controller.current is Mode.LIVE and not store.path.exists()


@pytest.mark.parametrize("target", [Mode.SHADOW, Mode.BACKTEST])
async def test_shadow_and_backtest_are_not_operating_modes(tmp_path: Path, target: Mode) -> None:
    controller, *_ = make(tmp_path)
    with pytest.raises(ModeSwitchError, match="not an operating mode"):
        await controller.switch(target, user="owner", code=GOOD_CODE)


async def test_switching_to_the_current_mode_is_refused(tmp_path: Path) -> None:
    controller, *_ = make(tmp_path)
    with pytest.raises(ModeSwitchError, match="already"):
        await controller.switch(Mode.LIVE, user="owner", code=GOOD_CODE)


async def test_every_switch_is_journaled_before_it_is_saved(
    tmp_path: Path, paper_journal: Journal
) -> None:
    controller, _, _, store = make(tmp_path, journal=paper_journal)
    await controller.switch(Mode.PAPER, user="owner", code=GOOD_CODE)
    events = [e for e in paper_journal.events() if e.event_type is EventType.CONFIG_CHANGE]
    assert events and events[-1].payload["mode_switch"]["to"] == "paper"
    assert store.load().history[-1]["by"] == "owner"


async def test_a_broken_journal_aborts_the_switch(tmp_path: Path) -> None:
    class _Broken:
        def append(self, event: object) -> None:
            raise OSError("disk full")

    controller, _, _, store = make(tmp_path)
    controller._journal = _Broken()  # type: ignore[assignment]
    with pytest.raises(ModeSwitchError, match="audit"):
        await controller.switch(Mode.PAPER, user="owner", code=GOOD_CODE)
    assert controller.current is Mode.LIVE and not store.path.exists()


def test_corrupt_mode_file_stops_everything(tmp_path: Path) -> None:
    (tmp_path / "mode.json").write_text("{not json")
    with pytest.raises(ModeStateError):
        ModeStore(tmp_path).load()
    (tmp_path / "mode.json").write_text('{"mode": "shadow"}')
    with pytest.raises(ModeStateError):
        ModeStore(tmp_path).load()
    (tmp_path / "mode.json").write_text('{"mode": "live", "changed_at": "2026-10-01T10:00:00"}')
    with pytest.raises(ModeStateError, match="timezone"):
        ModeStore(tmp_path).load()


def test_store_roundtrip_and_default_must_be_switchable(tmp_path: Path) -> None:
    store = ModeStore(tmp_path)
    store.save(ModeState(Mode.PAPER, NOW, "owner", ({"x": 1},)))
    loaded = store.load()
    assert loaded.mode is Mode.PAPER and loaded.changed_at == NOW and loaded.history == ({"x": 1},)
    assert not list(tmp_path.glob(".mode.json.*"))  # no temp files left behind
    with pytest.raises(ValueError):
        ModeStore(tmp_path, Mode.SHADOW)


async def test_live_start_is_blocked_by_a_failing_preflight_but_paper_is_not(
    tmp_path: Path, good_inputs: PreflightInputs
) -> None:
    from dataclasses import replace

    store = ModeStore(tmp_path, Mode.LIVE)
    clock = FixedClock(NOW)
    ok_gate = StartupGate(store, lambda: good_inputs, clock)
    mode, report = await ok_gate.authorize_start()
    assert mode is Mode.LIVE and report is not None and report.passed

    bad = replace(good_inputs, license_gate=lambda: "license expired")
    with pytest.raises(StartupBlockedError) as blocked:
        await StartupGate(store, lambda: bad, clock).authorize_start()
    assert "license expired" in str(blocked.value) and not blocked.value.report.passed

    def explode() -> PreflightInputs:
        raise RuntimeError("config unreadable")

    with pytest.raises(StartupBlockedError, match="could not run"):
        await StartupGate(store, explode, clock).authorize_start()

    store.save(ModeState(Mode.PAPER))
    mode, report = await StartupGate(store, explode, clock).authorize_start()
    assert mode is Mode.PAPER and report is None  # no preflight, no real capital


def test_live_and_paper_use_separate_databases_and_id_namespaces() -> None:
    config = load_config(env={})
    assert config.db_path(Mode.LIVE) != config.db_path(Mode.PAPER)
    assert config.database_url(Mode.LIVE) != config.database_url(Mode.PAPER)
    assert Mode.LIVE.id_prefix != Mode.PAPER.id_prefix

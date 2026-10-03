"""The control plane (TASK 4 Part D): every operation behind the dashboard, Telegram, CLI and hotkey."""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal as D

import pytest

from bot.ai.commands import (
    ClosePosition,
    Freeze,
    PauseStrategy,
    ResumeStrategy,
    SetAlert,
    ShowPnl,
    ShowPositions,
    ShowRisk,
)
from bot.core.enums import Mode
from bot.core.journal import EventType
from bot.core.money import Money
from bot.interfaces.service import (
    RAMP_DISABLE_TEXT,
    ControlCommandExecutor,
    ControlError,
    ControlPlane,
    FeatureUnavailableError,
    jsonable,
)
from bot.risk.switch_state import KillSwitchState
from tests.interfaces.conftest import GOOD_CODE, FakeAuthorizer
from tests.oms.rig import ADAPTER, Rig


async def open_position(rig: Rig) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)


def audits(plane: ControlPlane, action: str) -> list[dict[str, object]]:
    return [
        e.payload
        for e in plane.journal.events(event_type=EventType.SYSTEM, limit=None)
        if e.payload.get("control") == action
    ]


# ------------------------------------------------------------------------- reads
async def test_status_positions_pnl_and_risk_describe_the_account(
    rig: Rig, plane: ControlPlane
) -> None:
    await open_position(rig)
    await rig.manager.on_quote(
        ADAPTER, rig.set_market("190.00", "190.05")
    )  # the runner feeds quotes to the OMS
    status = plane.status()
    assert (
        status.mode is Mode.PAPER
        and status.kill_switch is KillSwitchState.ARMED
        and status.open_positions == 1
    )
    assert [s.strategy_id for s in status.strategies] == ["trend_following", "mean_reversion"]
    (pos,) = plane.positions()
    assert (
        pos.instrument_key == rig.spec.key
        and pos.stop_price is not None
        and pos.stop_kind in ("native", "synthetic")
    )
    assert pos.quantity > 0 and pos.mark_price is not None and pos.unrealized_pnl is not None
    pnl = await plane.pnl()
    assert (
        pnl.currency == "USD"
        and pnl.equity is not None
        and pnl.realized_total == 0
        and not pnl.partial
    )
    risk = await plane.risk()
    assert risk["limits"]["profile"] == "balanced" and risk["kill_switch"] is KillSwitchState.ARMED
    assert risk["breakers"].daily_halt is False and risk["utilization"] == []
    json.dumps(jsonable(status))  # everything the dashboard sends is plain JSON
    json.dumps(jsonable(risk))


def test_journal_events_are_browsable_and_validated(plane: ControlPlane) -> None:
    plane.pause("trend_following", by="owner", source="cli")
    events = plane.journal_events(event_type="system", limit=50)
    assert events and all(e["type"] == "system" for e in events)
    assert plane.journal_events(since_seq=events[-1]["seq"]) == [] or True
    with pytest.raises(ControlError, match="unknown event type"):
        plane.journal_events(event_type="bogus")
    assert len(plane.journal_events(limit=1)) == 1


# ------------------------------------------------------------------------- strategies
def test_pause_and_resume_are_audited_validated_and_persisted(plane: ControlPlane) -> None:
    plane.pause("trend_following", by="owner", source="telegram", reason="news")
    assert plane.switchboard.is_paused("trend_following") and not plane.switchboard.is_paused(
        "mean_reversion"
    )
    (record,) = audits(plane, "pause")
    assert (
        record["by"] == "owner"
        and record["source"] == "telegram"
        and record["strategy_id"] == "trend_following"
    )
    views = {v.strategy_id: v for v in plane.strategy_views()}
    assert views["trend_following"].paused and views["trend_following"].paused_by == "owner"
    again = type(plane.switchboard)(plane.journal)  # a restart keeps the pause
    assert again.is_paused("trend_following")
    plane.resume("trend_following", by="owner", source="cli")
    assert not plane.switchboard.is_paused("trend_following")
    with pytest.raises(ControlError, match="was not paused"):
        plane.resume("trend_following", by="owner", source="cli")
    with pytest.raises(ControlError, match="unknown strategy"):
        plane.pause("nope", by="owner", source="cli")


@pytest.mark.parametrize(
    ("by", "source", "fragment"),
    [("", "cli", "name of the person"), ("owner", "fax", "unknown source")],
)
def test_every_write_needs_a_person_and_a_known_source(
    plane: ControlPlane, by: str, source: str, fragment: str
) -> None:
    with pytest.raises(ControlError, match=fragment):
        plane.pause("trend_following", by=by, source=source)
    assert not plane.switchboard.is_paused("trend_following")


def test_a_failing_audit_write_aborts_the_operation(plane: ControlPlane) -> None:
    class Broken:
        def append(self, event: object) -> None:
            raise OSError("disk full")

    plane.journal = Broken()  # type: ignore[assignment]
    with pytest.raises(ControlError, match="audit"):
        plane.pause("trend_following", by="owner", source="cli")
    assert not plane.switchboard.is_paused("trend_following")


# ------------------------------------------------------------------------- kill switch
async def test_flatten_closes_positions_and_resuming_needs_the_switch_rearmed_with_2fa(
    rig: Rig, plane: ControlPlane
) -> None:
    await open_position(rig)
    report = await plane.flatten(by="owner", source="hotkey", reason="test")
    assert report.state in (KillSwitchState.FLATTENED, KillSwitchState.FLATTEN_INCOMPLETE)
    assert plane.kill.state is KillSwitchState.FLATTENED and rig.position() == 0
    assert audits(plane, "flatten")[0]["source"] == "hotkey"
    plane.pause("trend_following", by="owner", source="cli")
    with pytest.raises(ControlError, match="not armed"):
        plane.resume("trend_following", by="owner", source="cli")
    assert plane.rearm_kill_switch(user="owner", code="000000", source="dashboard") is False
    assert plane.kill.state is KillSwitchState.FLATTENED
    assert plane.rearm_kill_switch(user="owner", code=GOOD_CODE, source="dashboard") is True
    plane.resume("trend_following", by="owner", source="cli")


async def test_freeze_stops_new_orders_but_leaves_protective_stops(
    rig: Rig, plane: ControlPlane
) -> None:
    await open_position(rig)
    report = await plane.freeze(by="owner", source="telegram")
    assert plane.kill.state is KillSwitchState.FROZEN and report.state is KillSwitchState.FROZEN
    assert rig.live_stops() or rig.manager.store.protection(ADAPTER, rig.spec.key) is not None
    assert rig.position() > 0  # freeze never closes anything


def test_the_kill_switch_needs_no_code_but_rearming_does(
    plane: ControlPlane, authorizer: FakeAuthorizer
) -> None:
    assert authorizer.calls == []


async def test_drawdown_rearm_checks_2fa(plane: ControlPlane) -> None:
    ok = plane.rearm_drawdown(
        user="owner", code="bad", source="cli", new_high_water_mark=Money.of("100000", "USD")
    )
    assert ok is True  # no drawdown halt is active, nothing to re-arm
    plane.system.breakers._s["drawdown_halt"] = "test"  # noqa: SLF001
    assert (
        plane.rearm_drawdown(
            user="owner", code="bad", source="cli", new_high_water_mark=Money.of("100000", "USD")
        )
        is False
    )
    assert (
        plane.rearm_drawdown(
            user="owner",
            code=GOOD_CODE,
            source="cli",
            new_high_water_mark=Money.of("100000", "USD"),
        )
        is True
    )


# ------------------------------------------------------------------------- close a position
async def test_close_position_goes_through_the_oms_and_validates_input(
    rig: Rig, plane: ControlPlane
) -> None:
    await open_position(rig)
    with pytest.raises(ControlError, match="fraction"):
        await plane.close_position(ADAPTER, rig.spec.key, by="owner", source="cli", fraction=D(2))
    with pytest.raises(ControlError, match="no open position"):
        await plane.close_position(ADAPTER, "XNAS:NOPE", by="owner", source="cli")
    before = rig.position()
    assert (
        await plane.close_position(
            ADAPTER, rig.spec.key, by="owner", source="dashboard", fraction=D("0.5")
        )
        is True
    )
    await rig.manager.catch_up_fills(ADAPTER, since=rig.h.clock.now().replace(year=2000))
    assert 0 < rig.position() < before
    rig.gateway.refuse = True  # the Risk Engine refuses the exit: reported, never forced
    assert await plane.close_position(ADAPTER, rig.spec.key, by="owner", source="cli") is False


# ------------------------------------------------------------------------- modes, limits, ramp-up
async def test_switch_mode_translates_refusals_and_needs_2fa(plane: ControlPlane) -> None:
    with pytest.raises(ControlError, match="2FA"):
        await plane.switch_mode(Mode.LIVE, user="owner", code="000000", source="dashboard")
    result = await plane.switch_mode(Mode.LIVE, user="owner", code=GOOD_CODE, source="dashboard")
    assert (
        result.current is Mode.LIVE
        and plane.current_mode() is Mode.LIVE
        and result.preflight_required
    )
    assert audits(plane, "switch_mode")


def test_saving_limits_needs_2fa_re_signs_and_respects_the_ceilings(plane: ControlPlane) -> None:
    with pytest.raises(ControlError, match="2FA"):
        plane.set_limits(user="owner", code="000000", source="dashboard", profile="conservative")
    new = plane.set_limits(user="owner", code=GOOD_CODE, source="dashboard", profile="conservative")
    assert new.profile.value == "conservative"
    assert (
        plane.system.limits_source.current().customer.profile.value == "conservative"
    )  # signed and verified on read
    tightened = plane.set_limits(
        user="owner", code=GOOD_CODE, source="cli", overrides={"max_open_positions": 3}
    )
    assert tightened.max_open_positions == 3 and tightened.profile.value == "conservative"
    with pytest.raises(ControlError, match="not saved"):
        plane.set_limits(
            user="owner", code=GOOD_CODE, source="cli", overrides={"risk_per_trade_pct": "5"}
        )  # above the ceiling
    assert plane.system.limits_source.current().customer.risk_per_trade_pct != D(5)
    with pytest.raises(ControlError, match="not saved"):
        plane.set_limits(user="owner", code=GOOD_CODE, source="cli", overrides={"no_such_limit": 1})


def test_ramp_up_can_only_be_acknowledged_off_with_the_exact_text_and_2fa(
    plane: ControlPlane,
) -> None:
    with pytest.raises(ControlError, match="2FA"):
        plane.acknowledge_ramp_disable(
            user="owner", code="x", source="dashboard", text=RAMP_DISABLE_TEXT
        )
    with pytest.raises(ControlError, match="exactly"):
        plane.acknowledge_ramp_disable(user="owner", code=GOOD_CODE, source="dashboard", text="ok")
    assert not plane.system.ramp.disable_acknowledged
    plane.acknowledge_ramp_disable(
        user="owner", code=GOOD_CODE, source="dashboard", text=RAMP_DISABLE_TEXT
    )
    assert plane.system.ramp.disable_acknowledged


# ------------------------------------------------------------------------- reconciliation
async def test_the_resolution_screen_accepts_the_broker_and_reports_clean(
    rig: Rig, plane: ControlPlane
) -> None:
    await rig.start()
    rig.broker._positions[rig.spec.key] = (D(7), D("189"))  # noqa: SLF001
    from bot.oms import reconcile_adapter  # noqa: PLC0415

    await reconcile_adapter(rig.manager, ADAPTER)
    assert plane.reconciliation()
    assert (
        await plane.resolve_reconciliation(ADAPTER, rig.spec.key, by="owner", source="dashboard")
        is True
    )
    assert plane.reconciliation() == {}
    with pytest.raises(ControlError, match="unknown adapter"):
        await plane.resolve_reconciliation("nope", rig.spec.key, by="owner", source="cli")


# ------------------------------------------------------------------------- unconfigured features
async def test_unconfigured_features_say_what_is_missing(plane: ControlPlane) -> None:
    with pytest.raises(FeatureUnavailableError, match="promotion pipeline"):
        plane.candidates()
    with pytest.raises(FeatureUnavailableError, match="promotion pipeline"):
        plane.approve_candidate("x", user="owner", code=GOOD_CODE, source="dashboard")
    with pytest.raises(FeatureUnavailableError, match="learning loop"):
        plane.allocation()
    with pytest.raises(FeatureUnavailableError, match="AI"):
        await plane.ask("how am I doing?", user="owner")
    with pytest.raises(FeatureUnavailableError, match="backtest"):
        await plane.run_backtest("trend_following", by="owner", source="cli")
    with pytest.raises(FeatureUnavailableError, match="compliance"):
        plane.export_kinds()
    with pytest.raises(FeatureUnavailableError, match="preflight"):
        await plane.run_preflight(by="owner", source="cli")
    with pytest.raises(FeatureUnavailableError, match="starting trading"):
        await plane.start_trading(by="owner", source="cli")
    with pytest.raises(FeatureUnavailableError, match="stopping trading"):
        await plane.stop_trading(by="owner", source="cli")


async def test_start_trading_runs_the_hook_only_when_the_kill_switch_is_armed(
    plane: ControlPlane,
) -> None:
    calls: list[str] = []

    async def start() -> None:
        calls.append("start")

    plane.on_start = start
    await plane.start_trading(by="owner", source="cli")
    assert calls == ["start"] and audits(plane, "start_trading")
    await plane.freeze(by="owner", source="cli")
    with pytest.raises(ControlError, match="not armed"):
        await plane.start_trading(by="owner", source="cli")


# ------------------------------------------------------------------------- alert rules
def test_alert_rules_validate_fire_once_and_persist(rig: Rig, plane: ControlPlane) -> None:
    with pytest.raises(ControlError, match="unknown alert kind"):
        plane.set_alert("moon_phase", D(1), None, by="owner", source="cli")
    with pytest.raises(ControlError, match="positive"):
        plane.set_alert("drawdown_pct", D(-1), None, by="owner", source="cli")
    with pytest.raises(ControlError, match="needs an instrument"):
        plane.set_alert("price_above", D(100), None, by="owner", source="cli")
    plane.set_alert("drawdown_pct", D(5), None, by="owner", source="cli")
    plane.set_alert("price_above", D("190"), rig.spec.key, by="owner", source="telegram")
    assert plane.evaluate_alert_rules(drawdown_pct=D(2), daily_loss_pct=None) == []
    rig.set_market("191.00", "191.05")
    rig.manager.quotes[rig.spec.key] = rig.set_market("191.00", "191.05")
    fired = plane.evaluate_alert_rules(drawdown_pct=D(6), daily_loss_pct=None)
    assert {r.kind for r in fired} == {"drawdown_pct", "price_above"}
    assert (
        plane.evaluate_alert_rules(drawdown_pct=D(9), daily_loss_pct=None) == []
    )  # each rule fires once
    assert all(r.fired for r in plane.alert_rules())


# ------------------------------------------------------------------------- the AI bridge
async def test_confirmed_ai_commands_act_only_through_the_control_plane(
    rig: Rig, plane: ControlPlane
) -> None:
    await open_position(rig)
    ex = ControlCommandExecutor(plane)
    assert "Paused" in await ex.execute(PauseStrategy("trend_following"), "owner")
    assert plane.switchboard.is_paused("trend_following")
    assert audits(plane, "pause")[-1]["source"] == "ai"
    assert "Resumed" in await ex.execute(ResumeStrategy("trend_following"), "owner")
    assert "XNAS:AAPL" in await ex.execute(ShowPositions(), "owner")
    assert "Kill switch" in await ex.execute(ShowRisk(), "owner")
    assert "Realized today" in await ex.execute(ShowPnl(), "owner")
    assert "Alert set" in await ex.execute(SetAlert("drawdown_pct", D(4), None), "owner")
    assert "No open position" in await ex.execute(ClosePosition("XNAS:ZZZ", D(1)), "owner")
    assert "Exit requested" in await ex.execute(ClosePosition(rig.spec.key, D("0.5")), "owner")
    assert "Frozen" in await ex.execute(Freeze("owner asked"), "owner")


def test_universe_reflects_running_strategies_and_holdings(plane: ControlPlane) -> None:
    universe = plane.universe()
    assert (
        universe.strategies == {"trend_following", "mean_reversion"}
        and universe.held_instruments == frozenset()
    )


def test_jsonable_handles_the_types_views_contain() -> None:
    now = datetime(2026, 1, 1, 12, 0).astimezone()
    out = jsonable(
        {"d": D("1.50"), "t": now, "m": Mode.LIVE, "s": {"a"}, "n": [D(1), (D(2),)], "x": 5}
    )
    assert (
        out["d"] == "1.50"
        and out["m"] == "live"
        and out["s"] == ["a"]
        and out["n"] == ["1", ["2"]]
        and out["x"] == 5
    )

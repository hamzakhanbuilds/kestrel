"""The accounts API (Task 9): the overview with a combined total of verified accounts, and the kill switch at three levels from the
page - each answer one row per account, each action audited, 2FA to re-arm."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from bot.accounts import Account, AccountRegistry, AccountStatus, Attestation
from bot.core.enums import Mode
from bot.risk.state import MemoryStateStore
from bot.risk.switch_state import KillSwitchState
from tests.interfaces.test_dashboard import Site
from tests.oms.rig import Rig
from tests.risk.harness import ADAPTER

NOW = datetime(2026, 10, 19, 9, 0, tzinfo=UTC)

# the dashboard `authed` / `site` fixtures come from test_dashboard
from tests.interfaces.test_dashboard import authed, site  # noqa: E402,F401,I001


def with_registry(authed: Site, rig: Rig) -> AccountRegistry:
    mode = rig.h.system.mode
    reg = AccountRegistry(
        MemoryStateStore(), mode=mode, license_check=lambda _e: None, now=lambda: NOW
    )
    attest = Attestation(who="Sam", at=NOW) if mode is Mode.LIVE else None
    reg.add(
        Account(
            account_id=ADAPTER,
            broker="paper",
            display_name="Main",
            mode=mode,
            owner_attestation=attest,
            created_at=NOW,
        )
    )
    reg.add(
        Account(
            account_id="zerodha",
            broker="zerodha",
            display_name="India",
            mode=mode,
            owner_attestation=attest,
            created_at=NOW,
            status=AccountStatus.DISABLED,
        )
    )
    authed.plane.accounts = reg
    return reg


async def test_the_overview_lists_every_account_and_totals_only_the_verified(
    rig: Rig, authed: Site
) -> None:
    await rig.start()
    with_registry(authed, rig)
    body = authed.client.get("/api/accounts").json()
    by_id = {a["account_id"]: a for a in body["accounts"]}
    assert by_id[ADAPTER]["verified"] and by_id[ADAPTER]["equity_base"] is not None
    other = by_id["zerodha"]
    assert not other["verified"] and other["reason"]  # shown, with the reason, never dropped
    assert body["combined"]["accounts_counted"] == 1 and body["combined"]["excluded"] == ["zerodha"]
    assert body["combined"]["note"] and body["mode"] == authed.plane.modes.current.value


async def test_without_a_registry_the_overview_says_so(rig: Rig, authed: Site) -> None:
    res = authed.client.get("/api/accounts")
    assert res.status_code >= 400


async def test_freeze_one_account_from_the_page_is_audited_and_reported_per_account(
    rig: Rig, authed: Site
) -> None:
    await rig.start()
    res = authed.post("/api/kill", {"action": "freeze", "scope": "account", "target": ADAPTER})
    assert res.status_code == 200
    body = res.json()
    assert body["scope"] == f"account:{ADAPTER}" and list(body["accounts"]) == [ADAPTER]
    assert authed.plane.system.kill_holder.account_state(ADAPTER) is KillSwitchState.FROZEN
    assert authed.plane.kill.state is KillSwitchState.ARMED
    events = authed.plane.journal_events(event_type="system", limit=200)
    assert any(
        e["payload"].get("scope") == "account" and e["payload"].get("target") == ADAPTER
        for e in events
    )


async def test_scoped_actions_reject_a_missing_or_unknown_target(rig: Rig, authed: Site) -> None:
    await rig.start()
    assert authed.post("/api/kill", {"action": "freeze", "scope": "account"}).status_code >= 400
    assert (
        authed.post(
            "/api/kill", {"action": "freeze", "scope": "account", "target": "nope"}
        ).status_code
        >= 400
    )
    assert authed.post("/api/kill", {"action": "freeze", "scope": "planet"}).status_code == 422
    assert authed.plane.system.kill_holder.holds == {}


async def test_rearming_an_account_needs_a_fresh_code(rig: Rig, authed: Site) -> None:
    await rig.start()
    authed.post("/api/kill", {"action": "freeze", "scope": "account", "target": ADAPTER})
    assert authed.post(
        "/api/rearm/scope", {"scope": "account", "target": ADAPTER, "code": "000000"}
    ).json() == {"ok": False}
    assert authed.plane.system.kill_holder.account_state(ADAPTER) is KillSwitchState.FROZEN
    code = authed.code()
    assert authed.post(
        "/api/rearm/scope", {"scope": "account", "target": ADAPTER, "code": code}
    ).json() == {"ok": True}
    assert authed.plane.system.kill_holder.account_state(ADAPTER) is KillSwitchState.ARMED


async def test_flatten_everything_through_the_scoped_route_matches_the_old_one(
    rig: Rig, authed: Site
) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    res = authed.post("/api/kill", {"action": "flatten", "scope": "all"})
    assert res.status_code == 200 and rig.position() == 0
    assert res.json()["accounts"][ADAPTER]["status"] in ("done", "partial")
    assert authed.plane.kill.state is KillSwitchState.FLATTENED


async def test_the_control_socket_and_cli_can_narrow_freeze_and_rearm_to_one_account(
    rig: Rig, plane
) -> None:  # type: ignore[no-untyped-def]
    from bot.interfaces.ops import Caller, run_op
    from bot.interfaces.service import ControlError

    await rig.start()
    caller = Caller("owner", "cli")
    report = await run_op(plane, "freeze", {"account": ADAPTER}, caller)
    assert report["scope"] == f"account:{ADAPTER}"
    assert plane.system.kill_holder.account_state(ADAPTER) is KillSwitchState.FROZEN
    assert plane.kill.state is KillSwitchState.ARMED
    with pytest.raises(ControlError, match="not both"):
        await run_op(plane, "freeze", {"account": ADAPTER, "broker": "x"}, caller)
    rows = await run_op(plane, "positions", {"account": ADAPTER}, caller)
    assert rows == []

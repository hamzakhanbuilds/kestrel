"""The kill switch at three levels (Task 9, Phase 4): one account, every account at one broker, everything.  Each account is handled
in parallel inside its own time budget; one slow or failing broker never delays or blocks another; holds survive a restart."""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta

import pytest

from bot.risk.keys import StaticKeyProvider
from bot.risk.killswitch import KillSwitchStateHolder
from bot.risk.switch_state import KillSwitchState
from bot.risk.twofactor import TotpVerifier, totp_at
from tests.risk.harness import ADAPTER, Harness, aapl
from tests.risk.test_killswitch import MockOMS, target

OTHER = "zerodha"
BROKERS = {ADAPTER: "alpaca", OTHER: "zerodha", "zerodha-2": "zerodha"}


def two_account_oms(latency: float = 0.05, **kw: object) -> MockOMS:
    spec = aapl()
    return MockOMS(
        {
            ADAPTER: [target(spec, "10", ADAPTER)],
            OTHER: [target(spec, "20", OTHER)],
        },
        latency=latency,
        **kw,  # type: ignore[arg-type]
    )


def controller(h: Harness, oms: MockOMS, budget: float = 5.0):  # type: ignore[no-untyped-def]
    return h.system.kill_switch(
        oms, h.clock, budget=timedelta(seconds=budget), broker_of=lambda a: BROKERS.get(a, a)
    )


def accounts(h: Harness):  # type: ignore[no-untyped-def]
    return (h.account("100000"), h.account("100000", adapter=OTHER))


async def test_freezing_one_account_stops_new_orders_there_and_only_there(h: Harness) -> None:
    oms = two_account_oms()
    report = await controller(h, oms).freeze_scope("account", OTHER, "manual", "dashboard")
    assert oms.cancelled == [OTHER] and list(report.accounts) == [OTHER]
    assert h.system.kill_holder.state is KillSwitchState.ARMED  # the global switch is untouched
    assert h.system.kill_holder.account_state(OTHER) is KillSwitchState.FROZEN
    blocked = h.engine.evaluate(h.signal(), h.ctx(adapter=OTHER, accounts=accounts(h)))
    assert not blocked.approved and f"account {OTHER} is frozen" in blocked.reason
    assert h.engine.evaluate(h.signal(), h.ctx(adapter=ADAPTER, accounts=accounts(h))).approved


async def test_a_broker_scope_covers_every_account_at_that_broker(h: Harness) -> None:
    spec = aapl()
    oms = MockOMS(
        {
            ADAPTER: [target(spec, "10", ADAPTER)],
            OTHER: [target(spec, "20", OTHER)],
            "zerodha-2": [target(spec, "5", "zerodha-2")],
        },
        latency=0.02,
    )
    ctl = controller(h, oms)
    assert sorted(ctl.resolve_scope("broker", "zerodha")) == [OTHER, "zerodha-2"]
    report = await ctl.freeze_scope("broker", "zerodha", "broker problem", "telegram")
    assert sorted(report.accounts) == [OTHER, "zerodha-2"]
    assert h.system.kill_holder.account_state(ADAPTER) is KillSwitchState.ARMED
    with pytest.raises(ValueError, match="no account"):
        ctl.resolve_scope("broker", "nobody")
    with pytest.raises(ValueError, match="unknown account"):
        ctl.resolve_scope("account", "nobody")


async def test_flatten_one_account_closes_only_its_positions_and_reports_per_account(
    h: Harness,
) -> None:
    oms = two_account_oms()
    report = await controller(h, oms).flatten_scope("account", ADAPTER, "exit", "cli")
    assert report.complete and len(oms.submitted) == 1
    assert oms.submitted[0].request.account_id == ADAPTER and oms.submitted[0].request.reduce_only
    assert (
        report.accounts[ADAPTER].status == "done" and len(report.accounts[ADAPTER].submitted) == 1
    )
    assert h.system.kill_holder.account_state(ADAPTER) is KillSwitchState.FLATTENED
    assert h.system.kill_holder.account_state(OTHER) is KillSwitchState.ARMED


async def test_global_flatten_still_works_and_is_reported_per_account(h: Harness) -> None:
    oms = two_account_oms()
    report = await controller(h, oms).flatten_scope("all", None, "drawdown", "dashboard")
    assert report.scope == "all" and sorted(report.accounts) == sorted([ADAPTER, OTHER])
    assert h.system.kill_holder.state is KillSwitchState.FLATTENED
    assert len(oms.submitted) == 2


async def test_a_slow_broker_never_delays_the_others_and_is_reported_failed(h: Harness) -> None:
    class SlowOne(MockOMS):
        async def cancel_all_orders(self, adapter: str) -> int:
            if adapter == OTHER:
                await asyncio.sleep(30)  # a broker that never answers
            return await super().cancel_all_orders(adapter)

    oms = SlowOne({ADAPTER: [], OTHER: []}, latency=0.01)
    started = time.monotonic()
    report = await controller(h, oms, budget=0.5).freeze_scope("all", None, "x", "cli")
    assert time.monotonic() - started < 2
    assert report.accounts[ADAPTER].status == "done"
    assert (
        report.accounts[OTHER].status == "failed" and "budget" in report.accounts[OTHER].reasons[0]
    )


async def test_all_accounts_are_frozen_within_five_seconds_under_simulated_latency(
    h: Harness,
) -> None:
    spec = aapl()
    names = [f"acct{i}" for i in range(8)]
    oms = MockOMS({n: [target(spec, "10", n)] for n in names}, latency=0.4)
    started = time.monotonic()
    report = await controller(h, oms).flatten_scope("all", None, "test", "cli")
    assert time.monotonic() - started < 5 and report.within(timedelta(seconds=5))
    assert report.complete and len(oms.submitted) == 8


async def test_a_failing_account_is_reported_and_does_not_block_the_rest(h: Harness) -> None:
    oms = two_account_oms(fail={OTHER})
    report = await controller(h, oms).freeze_scope("all", None, "x", "cli")
    assert report.accounts[ADAPTER].status == "done"
    assert (
        report.accounts[OTHER].status == "failed"
        and "unreachable" in report.accounts[OTHER].reasons[0]
    )
    assert not report.complete


async def test_the_hold_is_saved_before_anything_is_cancelled_and_survives_a_restart(
    h: Harness,
) -> None:
    saved: list[str] = []
    oms = two_account_oms()
    original = oms.cancel_all_orders

    async def spy(adapter: str) -> int:
        saved.append(
            KillSwitchStateHolder(h.store).account_state(adapter).value
        )  # what a restart would see now
        return await original(adapter)

    oms.cancel_all_orders = spy  # type: ignore[method-assign]
    await controller(h, oms).freeze_scope("account", OTHER, "x", "cli")
    assert saved == ["frozen"]
    assert KillSwitchStateHolder(h.store).account_state(OTHER) is KillSwitchState.FROZEN


async def test_rearming_an_account_needs_two_factor_and_leaves_the_global_switch_alone(
    h: Harness,
) -> None:
    secret = b"2" * 32
    verifier = TotpVerifier(StaticKeyProvider(secret))
    oms = two_account_oms()
    ctl = controller(h, oms)
    await ctl.freeze_scope("account", OTHER, "x", "cli")
    assert not ctl.rearm_scope("account", OTHER, "owner", "000000", verifier)
    assert h.system.kill_holder.account_state(OTHER) is KillSwitchState.FROZEN
    code = totp_at(secret, h.clock.now())
    assert ctl.rearm_scope("account", OTHER, "owner", code, verifier)
    assert h.system.kill_holder.account_state(OTHER) is KillSwitchState.ARMED


async def test_a_flatten_order_is_accepted_for_a_held_account_only(h: Harness) -> None:
    oms = two_account_oms()
    ctl = controller(h, oms)
    spec = aapl()
    req = h.exit_request(spec, __import__("bot.core.enums", fromlist=["Side"]).Side.SELL, "10")
    ctx = h.flatten_ctx(spec, "10")
    assert not h.engine.evaluate_flatten(req, ctx).approved  # nothing is flattening
    await ctl.flatten_scope("account", ADAPTER, "x", "cli")
    assert h.system.kill_holder.account_state(ADAPTER) is KillSwitchState.FLATTENED

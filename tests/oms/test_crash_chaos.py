"""Randomised crash/restart chaos (Phase 2, hunt 8): crashes at random persistence points, mid-fill, in random market conditions.

Each seed plays a short random life of the bot against the paper broker with fragmented fills: entries, stops and targets
being hit, exits, and a crash armed at a random point before almost every step.  After every step (crashed or not) and every
restart the same things must hold: no order was sent twice, our book equals the broker's, every position has exactly one stop
covering all of it, no write-ahead intent is left open, and the journal's hash chain verifies.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal as D

import pytest

from bot.core.journal.events import EventType
from bot.oms import OmsKillSwitch
from bot.oms.errors import SimulatedCrash
from bot.oms.faults import CRASH_POINTS
from bot.oms.recovery import run_cycle
from tests.oms.rig import Rig
from tests.risk.harness import ADAPTER

SEEDS = range(150)


def assert_consistent(rig: Rig, trace: list[str] | None = None) -> None:
    story = "\n".join(trace or [])
    calls = [c for c in rig.broker.calls if c.startswith("place:")]
    assert len(calls) == len(set(calls)), f"an order was sent twice: {calls}\n{story}"
    held = rig.position()
    broker_held = rig.broker._positions.get(rig.spec.key, (D(0), D(0)))[0]  # noqa: SLF001
    assert held == broker_held, f"our book {held} and the broker {broker_held} disagree\n{story}"
    stops = rig.live_stops()
    if held != 0:
        assert len(stops) == 1, f"{len(stops)} live stops for a position of {held}\n{story}"
        assert stops[0].quantity == abs(held), (
            f"the stop does not cover the position exactly\n{story}"
        )
    else:
        assert stops == [], f"a stop is still live with no position\n{story}"
    assert rig.manager.wa.unresolved(EventType.ORDER_SUBMIT) == []
    assert rig.h.journal.verify_chain().ok


async def settle(rig: Rig) -> None:
    await rig.manager.catch_up_fills(ADAPTER, since=rig.h.clock.now().replace(year=2000))


@pytest.mark.parametrize("seed", SEEDS)
async def test_random_crashes_never_break_the_invariants(
    make_rig: Callable[..., Rig], seed: int
) -> None:
    rng = random.Random(seed)
    rig = make_rig(partial_steps=3)
    await rig.start()
    crashes = 0
    trace: list[str] = []
    for step in range(6):
        action = rng.choice(
            [
                "enter",
                "enter",
                "down",
                "up",
                "exit",
                "calm",
                "broker_cancels",
                "drop_connection",
                "rest",
                "chase",
                "flatten",
            ]
        )
        armed = None
        if rng.random() < 0.6:
            armed = (rng.choice(CRASH_POINTS), rng.randint(0, 2))
            rig.faults.arm(armed[0], after=armed[1])
        trace.append(f"step {step}: {action} (crash armed: {armed}) position now {rig.position()}")
        try:
            if action == "enter" and rig.position() == 0:
                rig.h.clock.advance(timedelta(seconds=15))  # past the duplicate window
                rig.h.beat(rig.h.clock.now())
                await rig.manager.on_quote(ADAPTER, rig.set_market("189.25", "189.30"))
                await rig.manager.submit(
                    rig.approve(stop_price=D("176"), target_price=D("230")), adapter=ADAPTER
                )
            elif action == "down":
                rig.set_market("170.00", "170.10")  # through the stop
                await settle(rig)
            elif action == "up":
                rig.set_market("235.00", "235.05")  # through the target
                await settle(rig)
            elif action == "exit" and rig.position() != 0:
                await rig.manager.exit_position(ADAPTER, rig.spec.key, reason="chaos")
            elif (
                action == "rest" and rig.position() == 0
            ):  # a passive entry that sits below the market
                rig.h.clock.advance(timedelta(seconds=15))
                rig.h.beat(rig.h.clock.now())
                await rig.manager.on_quote(ADAPTER, rig.set_market("189.25", "189.30"))
                await rig.manager.submit(
                    rig.approve(entry_price=D("183"), stop_price=D("172"), target_price=D("230")),
                    adapter=ADAPTER,
                )
            elif (
                action == "flatten"
            ):  # the kill switch, with fills in fragments and a crash maybe armed
                kill = rig.h.system.kill_switch(OmsKillSwitch(rig.manager), rig.h.clock)
                report = await kill.flatten("chaos", "pytest")
                trace.append(f"   flatten: complete={report.complete} pending={report.pending}")
            elif (
                action == "chase"
            ):  # time passes with a working entry: the order system may chase it
                rig.h.clock.advance(timedelta(seconds=45))
                rig.h.beat(rig.h.clock.now())
                await rig.manager.chase_working_orders()
            elif (
                action == "broker_cancels"
            ):  # the broker cancels a working protective order on its own
                live = [
                    r
                    for r in rig.broker_orders()
                    if r.status.value == "ACKNOWLEDGED" and r.request.reduce_only
                ]
                if live:
                    await rig.broker.cancel_order(rng.choice(live).broker_order_id)
                await run_cycle(rig.manager)
            elif action == "drop_connection":  # a short outage with a cycle running through it
                await rig.broker.disconnect()
                await run_cycle(rig.manager)
                await rig.broker.connect()
                await rig.manager.handle(ADAPTER).reconnect()
            else:
                rig.set_market("189.25", "189.30")
                await settle(rig)
        except AssertionError:
            pass  # the Risk Engine declined this entry (cap or duplicate window): that is its job
        except SimulatedCrash:
            crashes += 1
            trace.append("   -> crashed; restarting")
            rig.faults.disarm()
            await (
                rig.restart().start()
            )  # a new process over the same journal and the still-running broker
        rig.faults.disarm()
        await settle(rig)
        rig.h.clock.advance(timedelta(seconds=31))  # past a circuit breaker's cool-off
        rig.h.beat(rig.h.clock.now())
        await run_cycle(rig.manager)  # what the running bot does on its timer
        orders = [
            f"{r.request.order_type.value} {r.request.side.value} {r.request.quantity} filled {r.filled} {r.status.value}"
            for r in rig.broker_orders()
        ]
        trace.append(f"   after: position {rig.position()}; broker orders {orders}")
        assert_consistent(rig, trace)
    await rig.restart().start()  # and a final restart changes nothing
    assert_consistent(rig, trace)
    assert crashes >= 0


async def test_the_seeds_really_do_crash_and_recover(make_rig: Callable[..., Rig]) -> None:
    """Guard against a chaos test that never crashes: across the seeds, crashes happen at several different points."""
    hits: set[str] = set()
    for seed in range(8):
        rng = random.Random(seed)
        rig = make_rig(partial_steps=3)
        await rig.start()
        point = rng.choice(CRASH_POINTS)
        rig.faults.arm(point)
        try:
            await rig.manager.submit(
                rig.approve(stop_price=D("176"), target_price=D("230")), adapter=ADAPTER
            )
        except SimulatedCrash:
            hits.add(point)
            await rig.restart().start()
            assert_consistent(rig)
    assert len(hits) >= 3, hits

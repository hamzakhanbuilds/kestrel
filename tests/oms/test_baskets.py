"""Baskets (Task 9, Phase 3): one idea, one independent order per account; failures are reported, never rerouted; filled legs are
protected; a restart never loses or repeats a leg."""

from __future__ import annotations

import contextlib

from dataclasses import replace
from decimal import Decimal as D
from typing import Any

import pytest

from bot.brokers.paper import PaperBroker
from bot.core.enums import Mode
from bot.oms.baskets import Basket, BasketError, BasketManager, BasketState, LegState
from tests.oms.rig import Rig
from tests.risk.harness import ADAPTER

OTHER = "zerodha"


class Two:
    """Two accounts (two paper brokers) under one OMS, with the real Risk Engine evaluating each leg."""

    def __init__(self, rig: Rig, equities: tuple[str, str] = ("100000", "100000")) -> None:
        self.rig = rig
        self.equities = equities
        self.b2 = PaperBroker(name=OTHER, clock=rig.h.clock, specs=rig.specs)
        self.b2.connected = True
        rig.manager = rig.new_manager(adapters=[rig.broker, self.b2])
        self.reconciled = {ADAPTER: True, OTHER: True}
        self.mode_of = lambda _a: Mode.LIVE
        self.mgr = BasketManager(
            rig.manager,
            evaluate=self.evaluate,
            mode_of=self._mode_of,
            now=rig.h.clock.now,
        )
        self.set_market()

    def _mode_of(self, account: str) -> Mode:
        return self.mode_of(account)

    def set_market(self) -> None:
        q = self.rig.set_market("189.25", "189.30")
        self.b2.set_quote(q)

    def evaluate(self, signal: Any, account: str, basket_id: str, weight: Any = 1) -> Any:
        h = self.rig.h
        h.beat(h.clock.now())
        accounts = (
            h.account(self.equities[0], reconciled=self.reconciled[ADAPTER]),
            h.account(self.equities[1], adapter=OTHER, reconciled=self.reconciled[OTHER]),
        )
        ctx = h.ctx(self.rig.spec, adapter=account, accounts=accounts)
        return h.engine.evaluate(signal, replace(ctx, basket_id=basket_id))

    def signal(self) -> Any:
        return self.rig.h.signal(self.rig.spec)


@pytest.fixture
async def two(rig: Rig) -> Two:
    t = Two(rig)
    await rig.start()
    return t


async def test_a_basket_sends_an_independent_order_to_each_account(two: Two) -> None:
    basket = await two.mgr.submit(two.signal(), [ADAPTER, OTHER])
    assert basket.state is BasketState.ALL_FILLED
    a, b = basket.legs
    assert (
        a.client_order_id != b.client_order_id and a.account_id == ADAPTER and b.account_id == OTHER
    )
    for leg, broker in ((a, two.rig.broker), (b, two.b2)):
        order = two.rig.manager.get_order(leg.client_order_id or "")
        assert order is not None and order.request.account_id == leg.account_id
        assert order.request.basket_id == basket.basket_id
        assert any(
            r.request.client_order_id == leg.client_order_id for r in broker._orders.values()
        )  # noqa: SLF001
        prot = two.rig.manager.store.protection(leg.account_id, two.rig.spec.key)
        assert prot is not None  # each filled leg has its own protective stop


async def test_each_account_is_sized_from_its_own_equity(rig: Rig) -> None:
    t = Two(rig, equities=("100000", "10000"))
    await rig.start()
    basket = await t.mgr.submit(t.signal(), [ADAPTER, OTHER])
    big, small = (D(leg.quantity or 0) for leg in basket.legs)
    assert big == D(55) and small == D(5)


async def test_a_refused_leg_is_reported_and_never_rerouted(two: Two) -> None:
    two.reconciled[OTHER] = (
        False  # the Risk Engine will refuse every leg while an account is unverified ...
    )
    basket = await two.mgr.submit(two.signal(), [ADAPTER, OTHER])
    assert [leg.state for leg in basket.legs] == [LegState.REFUSED, LegState.REFUSED]
    assert basket.state is BasketState.NONE_FILLED
    assert not two.rig.broker_orders() and not two.b2._orders  # noqa: SLF001  nothing went anywhere else


async def test_one_account_blocked_at_the_oms_does_not_stop_the_other_and_nothing_moves(
    two: Two,
) -> None:
    two.rig.manager.handles[OTHER].entries_blocked = "login expired"
    basket = await two.mgr.submit(two.signal(), [ADAPTER, OTHER])
    ok, blocked = basket.legs
    assert (
        ok.state is LegState.SENT
        and blocked.state is LegState.REFUSED
        and "login expired" in (blocked.reason or "")
    )
    await two.mgr.refresh()
    assert basket.state is BasketState.PARTIAL
    assert not two.b2._orders  # noqa: SLF001  the blocked account got nothing, not even a stop
    assert two.rig.live_stops()  # the account that filled is protected
    alerts = [a.code for a in two.rig.h.system.alerts.alerts]  # type: ignore[attr-defined]
    assert "basket.leg_refused" in alerts and "basket.partial" in alerts
    assert "Nothing was moved to another account" in basket.summary()


async def test_a_basket_cannot_mix_live_and_paper_or_repeat_an_account(two: Two) -> None:
    two.mode_of = lambda a: Mode.PAPER if a == OTHER else Mode.LIVE
    with pytest.raises(BasketError, match="LIVE and PAPER"):
        await two.mgr.submit(two.signal(), [ADAPTER, OTHER])
    with pytest.raises(BasketError, match="once"):
        await two.mgr.submit(two.signal(), [ADAPTER, ADAPTER])
    with pytest.raises(BasketError, match="at least one"):
        await two.mgr.submit(two.signal(), [])
    with pytest.raises(BasketError, match="unknown"):
        await two.mgr.submit(two.signal(), ["nope"])
    assert not two.rig.broker_orders()  # nothing was sent


async def test_sequential_sending_goes_in_the_chosen_order(two: Two) -> None:
    basket = await two.mgr.submit(two.signal(), [OTHER, ADAPTER], sequential=True)
    assert [leg.account_id for leg in basket.legs] == [OTHER, ADAPTER]
    assert basket.state is BasketState.ALL_FILLED


async def test_the_basket_is_on_record_before_any_leg_is_sent(two: Two) -> None:
    seen: list[list[str]] = []
    original = two.rig.manager.submit

    async def spy(approved: Any, **kw: Any) -> Any:
        saved = two.rig.h.journal.get_state("basket." + approved.request.basket_id)
        assert saved is not None  # written ahead of the send
        seen.append([leg["state"] for leg in saved[0]["legs"]])
        return await original(approved, **kw)

    two.rig.manager.submit = spy  # type: ignore[method-assign]
    await two.mgr.submit(two.signal(), [ADAPTER, OTHER])
    assert seen and all("planned" in states or "sent" in states for states in seen)


async def test_after_a_restart_a_planned_leg_is_never_sent_and_a_sent_leg_is_followed(
    two: Two,
) -> None:
    basket = await two.mgr.submit(two.signal(), [ADAPTER])
    sent_cid = basket.legs[0].client_order_id
    ghost = Basket(
        basket_id="BK-GHOST", created_at=two.rig.h.clock.now(), instrument_key=basket.instrument_key,
        side="BUY", mode="live", label="t", legs=[replace(basket.legs[0], state=LegState.PLANNED, client_order_id=None), replace(basket.legs[0], account_id=OTHER, state=LegState.PLANNED, client_order_id=sent_cid)],
    )  # fmt: skip
    two.mgr._save(ghost)  # noqa: SLF001
    fresh = BasketManager(
        two.rig.manager,
        evaluate=two.evaluate,
        mode_of=lambda _a: Mode.LIVE,
        now=two.rig.h.clock.now,
    )
    recovered = {b.basket_id: b for b in fresh.recover()}
    legs = recovered["BK-GHOST"].legs
    assert legs[0].state is LegState.NOT_SENT and "restarted" in (legs[0].reason or "")
    assert legs[1].state is LegState.SENT  # its order exists, so it is followed, not sent again
    before = len(two.rig.broker_orders())
    await fresh.refresh()
    assert len(two.rig.broker_orders()) == before  # recovery sends nothing


async def test_cancel_stops_unsent_legs_and_leaves_filled_ones_protected(two: Two) -> None:
    basket = await two.mgr.submit(two.signal(), [ADAPTER])
    cancelled = await two.mgr.cancel(basket.basket_id)
    assert cancelled.cancelled and two.rig.live_stops()  # the fill stays, and so does its stop


@pytest.mark.parametrize("crash_at", range(1, 9))
async def test_a_crash_at_any_basket_step_leaves_no_duplicate_and_every_fill_protected(
    rig: Rig, crash_at: int
) -> None:
    two = Two(rig)
    await rig.start()
    calls = {"n": 0}
    original = two.mgr._save  # noqa: SLF001

    def crashing_save(basket: Any) -> None:
        calls["n"] += 1
        original(basket)
        if calls["n"] == crash_at:
            raise RuntimeError("the process died here")

    two.mgr._save = crashing_save  # type: ignore[method-assign]  # noqa: SLF001
    with contextlib.suppress(RuntimeError):
        await two.mgr.submit(two.signal(), [ADAPTER, OTHER])
    # a new process over the same journal and the same brokers
    rig.manager = rig.new_manager(adapters=[rig.broker, two.b2])
    await rig.manager.start()
    fresh = BasketManager(
        rig.manager, evaluate=two.evaluate, mode_of=lambda _a: Mode.LIVE, now=rig.h.clock.now
    )
    fresh.recover()
    await fresh.refresh()
    entries = [
        r.request.client_order_id
        for broker in (rig.broker, two.b2)
        for r in broker._orders.values()  # noqa: SLF001
        if not r.request.reduce_only
    ]
    assert len(entries) == len(set(entries)) <= 2  # never a second order for a leg
    for account in (ADAPTER, OTHER):
        position = rig.manager.store.position(account, rig.spec.key)
        if position is not None and position.quantity != 0:
            assert (
                rig.manager.store.protection(account, rig.spec.key) is not None
            )  # every fill protected

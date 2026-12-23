"""Baskets when something breaks: a leg that cannot be checked or sent is reported and never retried, cancelling is honest about
what it could not cancel, and a filled leg that lost its stop gets one again."""

from __future__ import annotations

from typing import Any

import pytest

from bot.oms import OmsKillSwitch
from bot.oms.baskets import BasketError, BasketState, LegState
from bot.oms.errors import OmsError
from tests.oms.rig import Rig
from tests.oms.test_baskets import OTHER, Two
from tests.risk.harness import ADAPTER


@pytest.fixture
async def two(rig: Rig) -> Two:
    t = Two(rig)
    await rig.start()
    return t


def boom(exc: Exception) -> Any:
    async def fail(*_a: Any, **_k: Any) -> Any:
        raise exc

    return fail


async def test_a_leg_whose_safety_check_breaks_is_not_sent(two: Two) -> None:
    def broken(*_a: Any) -> Any:
        raise RuntimeError("no data")

    two.mgr._evaluate = broken  # noqa: SLF001
    basket = await two.mgr.submit(two.signal(), [ADAPTER, OTHER])
    assert [leg.state for leg in basket.legs] == [LegState.FAILED, LegState.FAILED]
    assert all("safety check could not run" in (leg.reason or "") for leg in basket.legs)
    assert not two.rig.broker_orders() and not two.b2._orders  # noqa: SLF001


@pytest.mark.parametrize(
    ("error", "state", "words"),
    [
        (OmsError("account is blocked"), LegState.REFUSED, "account is blocked"),
        (RuntimeError("socket closed"), LegState.FAILED, "RuntimeError: socket closed"),
        (TimeoutError(), LegState.SENT, "not re-sent"),
    ],
)
async def test_a_leg_that_cannot_be_sent_says_why(
    two: Two, error: Exception, state: LegState, words: str
) -> None:
    two.rig.manager.submit = boom(error)  # type: ignore[method-assign]
    basket = await two.mgr.submit(two.signal(), [ADAPTER, OTHER])
    assert all(leg.state is state and words in (leg.reason or "") for leg in basket.legs)


async def test_cancel_reports_a_leg_it_could_not_cancel(two: Two) -> None:
    two.rig.set_market("189.00", "189.50")
    two.b2.set_quote(two.rig.set_market("189.00", "189.50"))
    basket = await two.mgr.submit(two.signal(), [ADAPTER, OTHER])
    two.rig.manager.cancel = boom(OmsError("broker said no"))  # type: ignore[method-assign]
    after = await two.mgr.cancel(basket.basket_id)
    assert after.cancelled
    assert [leg.reason for leg in after.legs] == ["could not cancel: broker said no"] * 2
    with pytest.raises(BasketError, match="unknown basket"):
        await two.mgr.cancel("nothing")


async def test_a_filled_leg_without_a_stop_is_protected_again_or_the_failure_is_recorded(
    two: Two,
) -> None:
    basket = await two.mgr.submit(two.signal(), [ADAPTER, OTHER])
    assert basket.state is BasketState.ALL_FILLED
    two.rig.manager.store.protection = lambda *_a: None  # type: ignore[method-assign]
    two.rig.manager.protection.sync = boom(RuntimeError("stop refused"))  # type: ignore[method-assign]
    await two.mgr.refresh()
    assert len(two.rig.alerts("basket.unprotected_leg")) == 2
    assert two.rig.alerts("basket.all_filled")


async def test_the_kill_switch_says_what_it_could_not_cancel_or_close(rig: Rig) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    switch = OmsKillSwitch(rig.manager)
    # the list of orders the broker holds cannot be read: reported, and the call still returns
    rig.manager.handle(ADAPTER).open_orders = boom(RuntimeError("down"))  # type: ignore[method-assign]
    await switch.cancel_all_orders(ADAPTER)
    assert rig.alerts("oms.freeze_orphans")
    # a position in an instrument the bot no longer knows is never dropped silently
    rig.manager.spec_for = lambda _key: None  # type: ignore[method-assign]
    assert await switch.flatten_targets(ADAPTER) == []
    assert rig.alerts("oms.flatten_no_spec")

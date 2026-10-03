"""Splits and bonuses rescale OMS positions and protective stops exactly once (bug class #20)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal as D

from bot.data.corporate_actions import ActionType, CorporateAction
from bot.oms.corporate import apply_corporate_action
from tests.oms.rig import Rig
from tests.risk.harness import ADAPTER, NOW


def action(
    kind: ActionType = ActionType.SPLIT, new: str = "2", old: str = "1", key: str = "XNAS:AAPL"
) -> CorporateAction:
    extra = (
        {"ratio_new": D(new), "ratio_old": D(old)}
        if kind in (ActionType.SPLIT, ActionType.BONUS)
        else {}
    )
    if kind is ActionType.DIVIDEND:
        extra = {"cash_amount": D("0.25")}
    if kind is ActionType.RIGHTS:
        extra = {"price_factor_override": D("0.95")}
    return CorporateAction(
        instrument_key=key, action_type=kind, ex_date=date(2026, 10, 2), effective_ts=NOW, **extra
    )  # type: ignore[arg-type]


async def holding(make_rig: Callable[..., Rig]) -> Rig:
    rig = make_rig()
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    assert rig.position() > 0 and len(rig.live_stops()) == 1
    return rig


async def test_a_split_rescales_position_average_and_the_native_stop(
    make_rig: Callable[..., Rig],
) -> None:
    rig = await holding(make_rig)
    pos = rig.manager.store.position(ADAPTER, rig.spec.key)
    prot = rig.manager.store.protection(ADAPTER, rig.spec.key)
    assert pos is not None and prot is not None
    assert await apply_corporate_action(rig.manager, action()) == [ADAPTER]
    after = rig.manager.store.position(ADAPTER, rig.spec.key)
    new_prot = rig.manager.store.protection(ADAPTER, rig.spec.key)
    assert after is not None and new_prot is not None
    assert after.quantity == pos.quantity * 2 and after.avg_price == pos.avg_price / 2
    ticks = rig.spec.tick_table
    expected = prot.stop_price / 2
    if ticks is not None:
        expected = ticks.round_for_side(expected, new_prot.protects.opposite())
    assert new_prot.stop_price == expected
    assert new_prot.quantity == after.quantity
    (stop,) = rig.live_stops()  # the broker's stop now covers the new quantity at the new price
    assert stop.quantity == after.quantity and stop.stop_price == new_prot.stop_price
    assert rig.alerts("oms.corporate_action")


async def test_applying_the_same_action_twice_changes_nothing(make_rig: Callable[..., Rig]) -> None:
    rig = await holding(make_rig)
    await apply_corporate_action(rig.manager, action())
    once = rig.manager.store.position(ADAPTER, rig.spec.key)
    assert await apply_corporate_action(rig.manager, action()) == []
    assert rig.manager.store.position(ADAPTER, rig.spec.key) == once


async def test_a_ratio_leaving_a_fraction_rounds_down_and_alerts(
    make_rig: Callable[..., Rig],
) -> None:
    rig = await holding(make_rig)
    before = rig.position()
    await apply_corporate_action(rig.manager, action(new="3", old="2"))
    assert rig.position() == (before * D(3) / D(2)).to_integral_value(rounding="ROUND_DOWN")
    assert rig.alerts("oms.corporate_action_fraction")


async def test_a_bonus_issue_adds_shares(make_rig: Callable[..., Rig]) -> None:
    rig = await holding(make_rig)
    before = rig.position()
    await apply_corporate_action(rig.manager, action(ActionType.BONUS, new="1", old="1"))
    assert rig.position() == before * 2


async def test_dividends_and_rights_only_alert(make_rig: Callable[..., Rig]) -> None:
    rig = await holding(make_rig)
    before = rig.position()
    assert await apply_corporate_action(rig.manager, action(ActionType.DIVIDEND)) == []
    assert await apply_corporate_action(rig.manager, action(ActionType.RIGHTS)) == []
    assert rig.position() == before
    assert len(rig.alerts("oms.corporate_action")) == 2


async def test_no_position_means_nothing_to_adjust(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    await rig.start()
    assert await apply_corporate_action(rig.manager, action()) == []


async def test_with_rule_packs_the_rescaled_stop_lands_on_a_valid_tick(make_rig, registry) -> None:  # type: ignore[no-untyped-def]
    rig = make_rig()
    rig.manager = rig.new_manager(registry=registry)
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    await apply_corporate_action(rig.manager, action(new="3", old="1"))
    prot = rig.manager.store.protection(ADAPTER, rig.spec.key)
    ticks = registry.pack_for_exchange("XNAS").tick_table(rig.spec)  # type: ignore[union-attr]
    assert prot is not None and ticks is not None and ticks.is_valid(prot.stop_price)

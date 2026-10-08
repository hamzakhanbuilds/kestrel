"""The market rules again, immediately before an order is sent (SPEC §4.2, gap G-13).

The Risk Engine validates what it approves; the order system then builds orders of its own (slices, reprices, protective stops
and targets).  Every one of them passes the rule pack's structural check (order type, lot, freeze quantity, tick grid) right
before the adapter call, and protective prices are put on the tick grid the safe way first.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal as D

from bot.core.enums import OrderStatus, OrderType, Side, TimeInForce
from bot.core.ids import new_client_order_id
from bot.core.orders import OrderRequest
from bot.oms.store import OrderMeta
from tests.oms.rig import Rig
from tests.risk.harness import ADAPTER, aapl

S = OrderStatus


def ruled(make_rig: Callable[..., Rig], **kw: object) -> Rig:
    rig = make_rig(**kw)
    rig.manager = rig.restart(registry=rig.h.registry)
    return rig


def request(rig: Rig, **kw: object) -> OrderRequest:
    base: dict[str, object] = dict(
        client_order_id=new_client_order_id(rig.h.journal.mode),
        mode=rig.h.journal.mode,
        instrument=rig.spec.instrument,
        side=Side.SELL,
        order_type=OrderType.STOP,
        quantity=D(10),
        stop_price=D("180.01"),
        time_in_force=TimeInForce.GTC,
        reduce_only=True,
        strategy_id="trend",
        strategy_version="protect",
        created_at=rig.h.clock.now(),
    )
    base.update(kw)
    return OrderRequest(**base)  # type: ignore[arg-type]


async def test_an_off_grid_price_is_refused_before_it_reaches_the_broker(
    make_rig: Callable[..., Rig],
) -> None:
    rig = ruled(make_rig)
    await rig.start()
    req = request(rig, stop_price=D("180.005"))
    meta = OrderMeta(req.client_order_id, ADAPTER, "stop", rig.spec.key, "trend")
    order = await rig.manager._send(req, ADAPTER, meta)  # noqa: SLF001
    assert order.status is S.REJECTED and (order.reject_reason or "").startswith("RULES:")
    assert "tick" in (order.reject_reason or "")
    assert rig.broker_orders() == []  # nothing was sent
    stored = rig.manager.get_order(req.client_order_id)
    assert stored is not None and stored.status is S.REJECTED  # and the refusal is on record
    assert rig.alerts("oms.presend_rejected")


async def test_an_order_above_the_freeze_quantity_is_refused_before_sending(
    make_rig: Callable[..., Rig],
) -> None:
    rig = ruled(make_rig, spec=aapl(freeze_quantity=D(20)))
    await rig.start()
    req = request(rig, quantity=D(25))
    meta = OrderMeta(req.client_order_id, ADAPTER, "stop", rig.spec.key, "trend")
    order = await rig.manager._send(req, ADAPTER, meta)  # noqa: SLF001
    assert order.status is S.REJECTED and "freeze" in (order.reject_reason or "")
    assert rig.broker_orders() == []


async def test_a_well_formed_order_is_sent_as_before(make_rig: Callable[..., Rig]) -> None:
    rig = ruled(make_rig)
    await rig.start()
    order = await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    assert order.status in (S.FILLED, S.ACKNOWLEDGED)
    assert len(rig.live_stops()) == 1


def test_protective_prices_are_put_on_the_tick_grid_the_safe_way(
    make_rig: Callable[..., Rig],
) -> None:
    """Signal stops are already on the grid (the Risk Engine checks it); trailed and adjusted
    stops (corporate actions, trailing) may not be, so the protection manager rounds them."""
    rig = ruled(make_rig)
    grid = rig.manager.protection._on_tick_grid  # noqa: SLF001
    assert grid(rig.spec, Side.SELL, D("180.355")) == D("180.36")  # a long's stop fires earlier
    assert grid(rig.spec, Side.BUY, D("180.355")) == D("180.35")  # a short's stop too
    assert grid(rig.spec, Side.SELL, D("180.36")) == D("180.36")


async def test_bug_047_a_reduce_only_exit_is_not_blocked_by_missing_instrument_data(
    make_rig: Callable[..., Rig],
) -> None:
    """If the instrument left the daily files the rules cannot be checked - but a position must still be
    closable.  Entries stay refused; a reduce-only order goes out and the gap is alerted."""
    rig = ruled(make_rig)
    await rig.start()
    rig.manager.specs.pop(rig.spec.key)  # the instrument master no longer knows it
    exit_req = request(
        rig, order_type=OrderType.MARKET, stop_price=None, time_in_force=TimeInForce.DAY
    )
    meta = OrderMeta(exit_req.client_order_id, ADAPTER, "flatten", rig.spec.key, "trend")
    order = await rig.manager._send(exit_req, ADAPTER, meta)  # noqa: SLF001
    assert not (order.reject_reason or "").startswith("RULES:")
    assert len(rig.broker_orders()) == 1  # it reached the broker
    assert rig.alerts("oms.presend_unchecked")
    entry = request(rig, side=Side.BUY, order_type=OrderType.LIMIT, stop_price=None,
                    limit_price=D("180"), reduce_only=False, time_in_force=TimeInForce.DAY)  # fmt: skip
    refused = await rig.manager._send(  # noqa: SLF001
        entry, ADAPTER, OrderMeta(entry.client_order_id, ADAPTER, "entry", rig.spec.key, "trend")
    )
    assert refused.status is S.REJECTED and len(rig.broker_orders()) == 1

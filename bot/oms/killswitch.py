"""The OMS side of the kill switch (the ``KillSwitchOMS`` protocol of Task 2).

* **Freeze** cancels every open order on every adapter *except protective stops and targets*: a
  frozen account must not be left with naked positions.  (``cancel_protective_on_freeze`` can change
  that.)  Flatten removes the protective orders for the positions it closes.
* **Flatten** closes positions with orders the Risk Engine approved as ``FLATTEN`` (market rules and
  freeze-quantity slicing are handled by the manager like any order).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from bot.core.enums import AssetClass, ProductType
from bot.core.orders import Order
from bot.markets.types import MarketState
from bot.oms.manager import OrderManager
from bot.risk.alerts import AlertLevel
from bot.risk.killswitch import FlattenTarget
from bot.risk.tokens import ApprovedOrder

__all__ = ["OmsKillSwitch"]

_PROTECTIVE = ("stop", "target")


class OmsKillSwitch:
    def __init__(self, manager: OrderManager) -> None:
        self.m = manager

    def adapters(self) -> Sequence[str]:
        return list(self.m.handles)

    async def cancel_all_orders(self, adapter: str) -> int:
        """Cancel everything that is not protecting a position.  Returns how many were cancelled."""
        m = self.m
        metas = m.store.metas_for(adapter)
        targets: list[Order] = []
        for order in m.journal.open_orders():
            meta = metas.get(order.client_order_id)
            if meta is None or meta.kind == "parent":
                continue
            if meta.kind in _PROTECTIVE and not m.config.cancel_protective_on_freeze:
                continue
            targets.append(order)

        async def one(order: Order) -> int:
            try:
                await m.cancel(order.client_order_id)
                return 1
            except Exception as exc:
                m.alert(
                    AlertLevel.CRITICAL,
                    "oms.freeze_cancel_failed",
                    f"{order.client_order_id}: {exc}",
                    adapter=adapter,
                )
                return 0

        cancelled = sum(await asyncio.gather(*(one(o) for o in targets)))
        # orders the broker has that we never recorded
        handle = m.handle(adapter)
        try:
            known = {m.handle(adapter).adapter.client_ref(c) for c in metas}
            orphans = [
                bo
                for bo in await handle.open_orders()
                if bo.client_ref not in known and (adapter, bo.broker_order_id) not in m._boid_index
            ]
        except Exception as exc:
            m.alert(
                AlertLevel.WARNING,
                "oms.freeze_orphans",
                f"{adapter}: could not list unknown orders: {exc}",
            )
            return cancelled
        for bo in orphans:  # each on its own: one that cannot be cancelled does not hide the rest
            try:
                await handle.cancel_order(bo.broker_order_id)
                cancelled += 1
            except Exception as exc:
                m.alert(
                    AlertLevel.WARNING,
                    "oms.freeze_orphans",
                    f"{adapter}: could not cancel unknown order {bo.broker_order_id}: {exc}",
                )
        return cancelled

    async def flatten_targets(self, adapter: str) -> list[FlattenTarget]:
        m, out = self.m, []
        for pos in m.store.positions(adapter):
            spec = m.spec_for(pos.instrument_key)
            if spec is None:
                m.alert(
                    AlertLevel.CRITICAL,
                    "oms.flatten_no_spec",
                    f"cannot flatten {pos.instrument_key}: unknown instrument",
                    adapter=adapter,
                )
                continue
            quote = m.quotes.get(pos.instrument_key)
            last = quote.last if quote is not None else None
            market = MarketState(
                as_of=m.clock.now(),
                last_price=last,
                best_bid=quote.bid if quote else None,
                best_ask=quote.ask if quote else None,
                broker=adapter,
            )
            out.append(
                FlattenTarget(adapter, spec, pos.quantity, ProductType(pos.product), market, quote)
            )
        # short options first: a spread's long leg must never be sold while its short leg is open
        out.sort(
            key=lambda t: (
                0
                if t.position_quantity < 0 and t.spec.instrument.asset_class is AssetClass.OPTION
                else 1
            )
        )
        return out

    async def submit(self, approved: ApprovedOrder, adapter: str) -> None:
        """Send a flatten order to the adapter that holds the position being closed."""
        m, req = self.m, approved.request
        spread = m.spreads.leg_of(adapter, req.instrument.key)
        if spread is not None and req.instrument.key == spread.long_key:
            short = m.store.position(adapter, spread.short_key)
            if short is not None and short.quantity < 0:
                m.alert(
                    AlertLevel.CRITICAL,
                    "oms.spread_long_kept",
                    f"{req.instrument.key}: kept while its short leg {spread.short_key} is open "
                    "(a lone short option is not defined risk); flatten again once it is closed",
                    adapter=adapter,
                )
                return
        async with m.locks.hold(adapter, req.instrument.key):
            prot = m.store.protection(adapter, req.instrument.key)
            await m.protection._cancel_orders(prot)  # the stop must not fight the flatten order
        await m.submit(approved, adapter=adapter)

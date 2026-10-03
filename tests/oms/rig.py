"""A fully wired OMS over the real Risk Engine, a real journal and the in-memory PaperBroker."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

from bot.brokers.base import AmbiguousError, NotSupportedError, OrderChanges
from bot.brokers.paper import PaperBroker
from bot.core.enums import OrderType, ProductType, Side
from bot.core.instruments import InstrumentSpec
from bot.core.market import Quote
from bot.core.orders import Fill, OrderRequest
from bot.markets import RulePackRegistry
from bot.oms import OmsConfig, OrderManager
from bot.oms.faults import FaultInjector
from bot.risk.tokens import ApprovedOrder
from tests.risk.harness import ADAPTER, NOW, Harness, aapl

FAST = OmsConfig(backoff_base=timedelta(milliseconds=1), backoff_cap=timedelta(milliseconds=2))


async def no_sleep(_: float) -> None:
    await asyncio.sleep(0)


class Gateway:
    """The strategy runner's side of exits: the Risk Engine approves reduce-only orders."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.refuse = False

    async def approve_exit(self, request: OrderRequest, adapter: str) -> ApprovedOrder | None:
        if self.refuse:
            return None
        rig = self.rig
        book = tuple(
            rig.h.position(
                rig.specs[p.instrument_key],
                str(p.quantity),
                str(p.avg_price),
                product=ProductType(p.product),
                adapter=adapter,
            )
            for p in rig.manager.store.positions(adapter)
            if p.instrument_key in rig.specs
        )
        spec = rig.specs[request.instrument.key]
        decision = rig.h.engine.evaluate_exit(
            request, rig.h.ctx(spec, book=book, product=request.product)
        )
        return decision.approved_order if decision.approved else None


class Rig:
    def __init__(
        self,
        tmp_path: Path,
        registry: RulePackRegistry,
        *,
        config: OmsConfig = FAST,
        partial_steps: int = 1,
        spec: InstrumentSpec | None = None,
        adapters: int = 1,
    ) -> None:
        self.h = Harness(tmp_path, registry)
        self.spec = spec or aapl()
        self.specs = {self.spec.key: self.spec}
        self.config = config
        self.faults = FaultInjector()
        self.broker = PaperBroker(
            name=ADAPTER, clock=self.h.clock, specs=self.specs, partial_fill_steps=partial_steps
        )
        self.broker.capabilities = self.broker.capabilities
        self.gateway = Gateway(self)
        self.hold_fills = False
        self._orig_since = self.broker.executions_since
        self.broker.executions_since = self._since  # type: ignore[method-assign]
        self.manager = self.new_manager()
        self.broker.connected = True
        self.set_market("189.25", "189.30")

    async def _since(self, since: datetime) -> list[Fill]:
        if self.hold_fills:
            return []
        return await self._orig_since(since)

    def new_manager(self, *, adapters: Any = None, **kw: Any) -> OrderManager:
        mgr = OrderManager(
            risk=self.h.system,
            journal=self.h.journal,
            adapters=adapters or [self.broker],
            clock=self.h.clock,
            config=kw.pop("config", self.config),
            specs=self.specs,
            exit_gateway=self.gateway,
            faults=self.faults,
            sleep=no_sleep,
            **kw,
        )
        self.h.beat(self.h.clock.now())
        return mgr

    def restart(self, **kw: Any) -> OrderManager:
        """A new process over the same journal and the same (still running) broker."""
        self.faults.disarm()
        self.manager = self.new_manager(**kw)
        self.h.beat(self.h.clock.now())
        return self.manager

    # ------------------------------------------------------------------ market
    def set_market(
        self, bid: str, ask: str, last: str | None = None, spec: InstrumentSpec | None = None
    ) -> Quote:
        spec = spec or self.spec
        now = self.h.clock.now()
        q = Quote(
            instrument_key=spec.key,
            bid=D(bid),
            ask=D(ask),
            last=D(last or ask),
            exchange_ts=now,
            receive_ts=now,
        )
        self.broker.set_quote(q)
        return q

    # ------------------------------------------------------------------ approvals
    def approve(self, **signal: Any) -> ApprovedOrder:
        self.h.beat(self.h.clock.now())
        sig = self.h.signal(self.spec, **signal)
        ctx_kw: dict[str, Any] = {}
        book = tuple(
            self.h.position(
                self.specs[p.instrument_key],
                str(p.quantity),
                str(p.avg_price),
                product=ProductType(p.product),
                adapter=ADAPTER,
            )
            for p in self.manager.store.positions(ADAPTER)
            if p.instrument_key in self.specs
        )
        if book:
            ctx_kw["book"] = book
        decision = self.h.engine.evaluate(sig, self.h.ctx(self.spec, **ctx_kw))
        assert decision.approved and decision.approved_order is not None, decision.reason
        return decision.approved_order

    async def start(self) -> Any:
        return await self.manager.start()

    # ------------------------------------------------------------------ broker views
    def broker_orders(self, kind: str | None = None) -> list[Any]:
        recs = list(self.broker._orders.values())  # noqa: SLF001
        return [
            r
            for r in recs
            if kind is None
            or (kind == "stop" and r.request.order_type is OrderType.STOP)
            or (kind == "entry" and r.request.order_type is not OrderType.STOP)
        ]

    def live_stops(self) -> list[Any]:
        return [
            r
            for r in self.broker_orders("stop")
            if r.status.value in ("ACKNOWLEDGED", "PARTIALLY_FILLED")
        ]

    def position(self) -> D:
        p = self.manager.store.position(ADAPTER, self.spec.key)
        return p.quantity if p else D(0)

    def alerts(self, code: str) -> list[Any]:
        return [a for a in self.h.system.alerts.alerts if a.code == code]  # type: ignore[attr-defined]


class FlakyBroker(PaperBroker):
    """A PaperBroker whose ``place_order`` can fail in the ways real brokers do."""

    def __post_init__(self) -> None:
        super().__post_init__()
        self.swallow = (
            0  # next N place_order calls: raise AmbiguousError WITHOUT accepting the order
        )
        self.no_stops = False  # refuse STOP orders (a broker without native stops)
        self.status_failures = 0  # next N order_status calls raise AmbiguousError
        self.latency = 0.0

    async def place_order(self, req: OrderRequest) -> Any:
        if self.latency:
            await asyncio.sleep(self.latency)
        if self.no_stops and req.order_type is OrderType.STOP:
            raise NotSupportedError("this broker has no stop orders")
        if self.swallow > 0:
            self.swallow -= 1
            self.calls.append(f"swallowed:{req.client_order_id}")
            raise AmbiguousError("timed out; the order never arrived")
        return await super().place_order(req)

    async def order_status(self, client_order_id: str) -> Any:
        if self.status_failures > 0:
            self.status_failures -= 1
            raise AmbiguousError("status endpoint timed out")
        return await super().order_status(client_order_id)

    async def cancel_order(self, broker_order_id: str) -> None:
        if self.latency:
            await asyncio.sleep(self.latency)
        await super().cancel_order(broker_order_id)

    async def modify_order(self, broker_order_id: str, changes: OrderChanges) -> Any:
        return await super().modify_order(broker_order_id, changes)


def side_of(q: D) -> Side:
    return Side.BUY if q > 0 else Side.SELL


_ = (NOW,)

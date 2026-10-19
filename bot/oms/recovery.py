"""Start-up recovery and periodic reconciliation (SPEC §9.4; bug classes #10 and #11).

On start-up (also after a crash), per adapter and *before any new signal is accepted*:

1. reconnect (the handle is the single reconnect owner) and load the instrument master;
2. rebuild the id indexes from the journal;
3. resolve every unfinished write-ahead intent by asking the broker (never by resending);
4. mark orders that were approved but never sent as rejected;
5. recover fills from the broker's execution history;
6. synchronise working orders and handle **orphans** (orders at the broker we do not know) according
   to ``orphan_policy`` (cancel or adopt);
7. compare positions with the broker: any difference sets the adapter's reconciliation flag, which
   the Risk Engine turns into "no new orders on this adapter";
8. rebuild the protection of every open position (a position with no recorded stop is flattened).

The same comparison runs every 30-60 s as :func:`reconcile_adapter`.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from bot.brokers.base import AdapterError, BrokerOrder
from bot.core.decimals import ZERO
from bot.core.enums import OrderStatus, OrderType, ProductType, TimeInForce
from bot.core.ids import new_client_order_id
from bot.core.journal.events import EventType, NewEvent
from bot.core.orders import Order, OrderRequest
from bot.oms.errors import AdapterBlockedError
from bot.oms.store import OrderMeta
from bot.risk.alerts import AlertLevel

if TYPE_CHECKING:
    from bot.oms.manager import OrderManager

__all__ = [
    "Mismatch",
    "ReconcileReport",
    "StartupReport",
    "accept_broker_position",
    "reconcile_adapter",
    "run_cycle",
    "startup_recovery",
]

S = OrderStatus
_WORKING = (S.ACKNOWLEDGED, S.PARTIALLY_FILLED)


@dataclass(frozen=True)
class Mismatch:
    kind: str  # position_quantity | orphan_order | missing_order
    instrument_key: str
    ours: str
    broker: str
    detail: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "kind": self.kind,
            "instrument": self.instrument_key,
            "ours": self.ours,
            "broker": self.broker,
            "detail": self.detail,
        }


@dataclass
class ReconcileReport:
    adapter: str
    mismatches: list[Mismatch] = field(default_factory=list)
    cancelled_orphans: list[str] = field(default_factory=list)
    adopted_orders: list[str] = field(default_factory=list)
    fills_recovered: int = 0

    @property
    def clean(self) -> bool:
        return not self.mismatches


@dataclass
class StartupReport:
    reconciled: dict[str, ReconcileReport] = field(default_factory=dict)
    resolved_intents: int = 0
    abandoned_unsent: int = 0
    rebuilt_protections: list[str] = field(default_factory=list)
    flattened_unprotected: list[str] = field(default_factory=list)
    failed_adapters: dict[str, str] = field(default_factory=dict)
    ready: bool = False


# ---------------------------------------------------------------------- reconciliation
async def reconcile_adapter(m: OrderManager, adapter: str) -> ReconcileReport:
    """Compare our orders and positions with the broker's; flag or clear the adapter."""
    handle = m.handle(adapter)
    report = ReconcileReport(adapter)
    since = m.clock.now() - m.config.fill_recovery_overlap
    open_ours = [
        o
        for o in m.journal.open_orders()
        if (meta := m.store.meta(o.client_order_id)) and meta.adapter == adapter
    ]
    if open_ours:
        since = min(since, min(o.created_at for o in open_ours) - m.config.fill_recovery_overlap)
    report.fills_recovered = await m.catch_up_fills(adapter, since=since)
    try:
        broker_orders = await handle.open_orders()
        broker_positions = await handle.positions()
    except (AdapterError, AdapterBlockedError) as exc:
        if handle.restart_window:  # a scheduled restart is not a mismatch: wait it out (bug #16)
            m.beat()
            return report
        report.mismatches.append(Mismatch("unreachable", "*", "", "", str(exc)))
        _finish(m, adapter, report)
        return report
    await _sync_orders(m, adapter, broker_orders, report)
    if m.settlement is not None:
        try:
            summary = await handle.call(handle.adapter.account_summary, op="account_summary")
        except (AdapterError, AdapterBlockedError) as exc:
            # not a position mismatch (exits stay possible), but cash buys stop until a good read
            m.settlement.unreadable(adapter, str(exc))
        else:
            m.settlement.sync(adapter, summary, m.clock.now().date())
    ours = {p.instrument_key: p.quantity for p in m.store.positions(adapter)}
    theirs = {p.instrument.key: p.quantity for p in broker_positions}
    for key in sorted(set(ours) | set(theirs)):
        a, b = ours.get(key, ZERO), theirs.get(key, ZERO)
        if a != b:
            report.mismatches.append(Mismatch("position_quantity", key, str(a), str(b)))
    _finish(m, adapter, report)
    return report


def _finish(m: OrderManager, adapter: str, report: ReconcileReport) -> None:
    flags = m.risk.reconciliation
    m.beat()
    if report.mismatches:
        reason = "; ".join(
            f"{x.kind} {x.instrument_key} (ours {x.ours}, broker {x.broker})"
            for x in report.mismatches[:5]
        )
        newly = flags.reason(adapter) != reason
        # "unreachable" alone means we could not compare, not that the books differ: protective
        # exits stay possible (DECISIONS 93); any real difference blocks them too.
        flags.flag(
            adapter,
            reason,
            exits_allowed=all(x.kind == "unreachable" for x in report.mismatches),
        )
        m.journal.append(
            NewEvent(
                event_type=EventType.RECONCILIATION,
                entity_type="adapter",
                entity_id=adapter,
                payload={"clean": False, "mismatches": [x.as_dict() for x in report.mismatches]},
            )
        )
        if newly:
            m.alert(
                AlertLevel.CRITICAL,
                "oms.reconciliation_mismatch",
                f"{adapter} halted: {reason}",
                adapter=adapter,
            )
    elif flags.reason(adapter) is not None and flags.reason(adapter) != "manual":
        flags.clear(adapter)
        m.alert(
            AlertLevel.INFO,
            "oms.reconciliation_clean",
            f"{adapter} reconciles again",
            adapter=adapter,
        )


async def _sync_orders(
    m: OrderManager, adapter: str, broker_orders: list[BrokerOrder], report: ReconcileReport
) -> None:
    known_refs = set()
    metas = m.store.metas_for(adapter)
    for known_cid in metas:
        known_refs.add(m.handle(adapter).adapter.client_ref(known_cid))
    seen_cids: set[str] = set()
    for bo in broker_orders:
        cid: str | None = m._ref_index.get((adapter, bo.client_ref or "")) or m._boid_index.get(
            (adapter, bo.broker_order_id)
        )
        if cid is None and bo.client_ref in known_refs:
            cid = next(
                (c for c in metas if m.handle(adapter).adapter.client_ref(c) == bo.client_ref), None
            )
        if cid is not None:
            seen_cids.add(cid)
            continue
        # an order the broker has and we do not: an orphan
        if m.config.orphan_policy == "cancel":
            handle = m.handle(adapter)
            try:
                await handle.cancel_order(bo.broker_order_id)
                report.cancelled_orphans.append(bo.broker_order_id)
                m.alert(
                    AlertLevel.WARNING,
                    "oms.orphan_cancelled",
                    f"{adapter}: cancelled orphan order {bo.broker_order_id} ({bo.instrument_key})",
                )
            except (AdapterError, AdapterBlockedError):
                report.mismatches.append(
                    Mismatch(
                        "orphan_order",
                        bo.instrument_key,
                        "",
                        bo.broker_order_id,
                        "could not cancel",
                    )
                )
        else:
            adopted = _adopt(m, adapter, bo)
            if adopted:
                report.adopted_orders.append(adopted)
                seen_cids.add(adopted)
            else:
                report.mismatches.append(
                    Mismatch(
                        "orphan_order", bo.instrument_key, "", bo.broker_order_id, "could not adopt"
                    )
                )
    # orders we think are working that the broker does not list
    for order in m.journal.open_orders():
        meta = metas.get(order.client_order_id)
        if (
            meta is None
            or meta.kind == "parent"
            or order.status not in _WORKING
            or order.client_order_id in seen_cids
        ):
            continue
        found = await m._status_of(m.handle(adapter), order.client_order_id)
        if found is None:
            report.mismatches.append(
                Mismatch(
                    "missing_order",
                    order.instrument.key,
                    order.client_order_id,
                    "absent",
                    "working here, unknown at the broker",
                )
            )
            continue
        if found.status.is_terminal and found.status is not S.FILLED:
            async with m.locks.hold(adapter, order.instrument.key):
                current = m.get_order(order.client_order_id)
                if current and not current.status.is_terminal:
                    m.store.save_order(
                        current.with_update(status=found.status, updated_at=m.clock.now())
                    )
            if meta.kind in (
                "stop",
                "target",
            ):  # a protective order died at the broker: put it back
                async with m.locks.hold(adapter, order.instrument.key):
                    await m.protection.sync(adapter, order.instrument.key)
        elif found.status is S.FILLED and order.filled_quantity < order.request.quantity:
            n = await m.catch_up_fills(
                adapter, since=order.created_at - m.config.fill_recovery_overlap
            )
            current = m.get_order(order.client_order_id)
            if (
                n == 0
                and current is not None
                and current.filled_quantity < current.request.quantity
            ):
                report.mismatches.append(
                    Mismatch(
                        "missing_order",
                        order.instrument.key,
                        order.client_order_id,
                        "filled",
                        "filled at the broker, executions not found",
                    )
                )


def _adopt(m: OrderManager, adapter: str, bo: BrokerOrder) -> str | None:
    """Take over an order the broker has: a journal row so fills attach and stops can protect."""
    spec = m.spec_for(bo.instrument_key)
    if spec is None or bo.order_type not in (OrderType.LIMIT, OrderType.STOP, OrderType.MARKET):
        return None
    try:
        req = OrderRequest(
            client_order_id=new_client_order_id(m.journal.mode),
            mode=m.journal.mode,
            instrument=spec.instrument,
            side=bo.side,
            order_type=bo.order_type,
            quantity=bo.quantity,
            limit_price=bo.limit_price,
            stop_price=bo.stop_price,
            time_in_force=bo.time_in_force or TimeInForce.GTC,
            product=ProductType.CASH,
            strategy_id="orphan",
            strategy_version="adopted",
            account_id=adapter,
            created_at=m.clock.now(),
        )
    except ValueError:
        return None
    now = m.clock.now()
    order = Order(
        request=req,
        status=S.ACKNOWLEDGED,
        broker_order_id=bo.broker_order_id,
        created_at=now,
        updated_at=now,
    )
    approved = Order(request=req, status=S.APPROVED, created_at=now, updated_at=now)
    m.store.save_order(
        approved, OrderMeta(req.client_order_id, adapter, "entry", spec.key, "orphan")
    )
    m.store.save_order(approved.with_update(status=S.SUBMITTING))
    m.store.save_order(order)
    m._ref_index[(adapter, bo.client_ref or req.client_order_id)] = req.client_order_id
    m._boid_index[(adapter, bo.broker_order_id)] = req.client_order_id
    m.alert(
        AlertLevel.WARNING,
        "oms.orphan_adopted",
        f"{adapter}: adopted order {bo.broker_order_id} as {req.client_order_id}",
    )
    return req.client_order_id


async def accept_broker_position(m: OrderManager, adapter: str, key: str) -> bool:
    """Resolution for a position mismatch: the broker is right, take over its quantity and price.
    The resolution screen (Task 4) calls this after the operator confirms.  The protection is
    re-synchronised; a position with no known stop is reported."""
    handle = m.handle(adapter)
    theirs = {p.instrument.key: p for p in await handle.positions()}
    pos = theirs.get(key)
    async with m.locks.hold(adapter, key):
        mine = m.store.position(adapter, key)
        qty = pos.quantity if pos else ZERO
        avg = pos.avg_price if pos else ZERO
        strategy = mine.strategy_id if mine else "reconciled"
        product = mine.product if mine else "CASH"
        m.store.set_position(
            adapter, key, qty, avg, strategy_id=strategy, product=product, now=m.clock.now()
        )
        m.journal.append(
            NewEvent(
                event_type=EventType.RECONCILIATION,
                entity_type="position",
                entity_id=key,
                payload={"resolved": "accept_broker", "quantity": str(qty), "adapter": adapter},
            )
        )
        if qty == ZERO:
            await m.protection.teardown(adapter, key)
        elif m.store.protection(adapter, key) is not None or await m.protection.recover(
            adapter, key
        ):
            await m.protection.sync(adapter, key)
        else:
            m.alert(
                AlertLevel.CRITICAL,
                "oms.unprotected",
                f"{key}: accepted the broker's position but no stop is known",
                adapter=adapter,
            )
    report = await reconcile_adapter(m, adapter)
    return report.clean


# ---------------------------------------------------------------------- start-up
async def startup_recovery(m: OrderManager) -> StartupReport:
    report = StartupReport()
    m.ready = False
    for name, handle in m.handles.items():
        if not await handle.reconnect():
            report.failed_adapters[name] = handle.blocked_reason or "could not connect"
            handle.block(handle.blocked_reason or "could not connect at start-up")
            m.risk.reconciliation.flag(name, "not reconciled at start-up")
            continue
        try:
            if not m.specs:
                for spec in await handle.instrument_master():
                    m.specs[spec.key] = spec
            else:
                for spec in await handle.instrument_master():
                    m.specs.setdefault(spec.key, spec)
        except (AdapterError, AdapterBlockedError) as exc:
            report.failed_adapters[name] = f"instrument master: {exc}"
            continue
        for order in m.journal.open_orders():
            meta = m.store.meta(order.client_order_id)
            if meta and meta.adapter == name:
                m._index(name, order)
    # 3/4: unfinished intents and approved-but-unsent orders
    report.resolved_intents = await m.resolve_unknown_orders()
    for ev in m.wa.unresolved(EventType.ORDER_SUBMIT):
        pending = m.get_order(ev.entity_id or "")
        meta = m.store.meta(ev.entity_id or "")
        if pending is not None and meta is not None and pending.status in (S.SUBMITTING, S.UNKNOWN):
            async with m.locks.hold(meta.adapter, pending.instrument.key):
                if await m._resolve_one(meta.adapter, pending):
                    report.resolved_intents += 1
    with m.journal.transaction() as tx:
        approved = tx.orders_with_status([S.APPROVED])
    for order in approved:
        meta = m.store.meta(order.client_order_id)
        if meta is None or meta.kind == "parent":
            continue
        m.store.save_order(
            order.with_update(
                status=S.REJECTED,
                reject_reason="process stopped before the order was sent",
                updated_at=m.clock.now(),
            )
        )
        report.abandoned_unsent += 1
    # 5-7: fills, orders, orphans, positions
    for name in m.handles:
        if name in report.failed_adapters:
            continue
        report.reconciled[name] = await reconcile_adapter(m, name)
    # 8: protection of every open position, before accepting anything
    await m.protection.clear_orphans()  # ... and none left against a position that is gone
    to_flatten: list[tuple[str, str]] = []
    for pos in m.store.positions():
        if pos.adapter in report.failed_adapters:
            continue
        if m.spreads.covers(pos.adapter, pos.instrument_key):
            continue  # a spread leg: the spread guard resumes it (spreads.py)
        async with m.locks.hold(pos.adapter, pos.instrument_key):
            prot = m.store.protection(pos.adapter, pos.instrument_key)
            if prot is None and await m.protection.recover(pos.adapter, pos.instrument_key):
                report.rebuilt_protections.append(pos.instrument_key)
                continue
            if prot is None:
                m.alert(
                    AlertLevel.CRITICAL,
                    "oms.unprotected_at_start",
                    f"{pos.instrument_key} has no recorded stop",
                    adapter=pos.adapter,
                )
                if m.config.flatten_unprotected_on_start:
                    to_flatten.append((pos.adapter, pos.instrument_key))
                continue
            await m.protection.sync(pos.adapter, pos.instrument_key)
            report.rebuilt_protections.append(pos.instrument_key)
    for adapter, key in to_flatten:  # outside the lock: the exit takes it itself
        await m.exit_position(adapter, key, reason="no protective stop after restart")
        report.flattened_unprotected.append(key)
    m.protection.beat()
    m.beat()
    m.ready = True
    report.ready = True
    m.journal.append(
        NewEvent(
            event_type=EventType.SYSTEM,
            entity_type="oms",
            entity_id="startup",
            payload={
                "ready": True,
                "failed_adapters": report.failed_adapters,
                "resolved_intents": report.resolved_intents,
                "rebuilt": report.rebuilt_protections,
            },
        )
    )
    return report


# ---------------------------------------------------------------------- the periodic cycle
async def run_cycle(m: OrderManager) -> dict[str, Any]:
    """One pass of everything the OMS does on a timer.  Call every ``reconcile_interval``."""
    out: dict[str, Any] = {}
    m.forget_extremes()  # positions set outside fills (adoption, corporate actions) are picked up
    out["unknown_resolved"] = await m.resolve_unknown_orders()
    out["spreads"] = await m.spreads.check()
    for name, handle in m.handles.items():
        if handle.blocked_reason is not None:
            continue
        out[name] = await reconcile_adapter(m, name)
    out["orphan_protection"] = await m.protection.clear_orphans()
    await m.protection.tick()
    out["watchdog"] = await m.protection.watchdog()
    out["chased"] = await m.chase_working_orders()
    return out


async def run_forever(m: OrderManager) -> None:
    while True:
        await run_cycle(m)
        await asyncio.sleep(m.config.reconcile_interval.total_seconds())


_ = Decimal

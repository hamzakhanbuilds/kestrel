"""Protective stops (SPEC §9.3/§9.4, bug classes #9 and #11).

* A stop's quantity always equals the *current* position, re-synchronised after every fill.
* Native stops are broker orders (reduce-only); where the broker cannot place one the stop is
  *synthetic*: the OMS watches quotes and sends an exit (through the Risk Engine's exit approval).
* A target and a stop form an OCO pair: the OMS emulates it by cancelling the survivor when the
  position is gone, and by keeping both sized to the position meanwhile.
* The stop manager beats a heartbeat; if it goes silent the watchdog flattens the positions that
  depend on synthetic stops.
* Everything needed to rebuild the protection is persisted (``oms_protection``), so after a crash
  it is restored *before* new signals are accepted.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from bot.brokers.base import AdapterError, NotSupportedError, OrderChanges
from bot.core.decimals import ZERO
from bot.core.enums import OrderStatus, OrderType, ProductType, Side, TimeInForce
from bot.core.ids import new_client_order_id
from bot.core.instruments import InstrumentSpec
from bot.core.market import Quote
from bot.core.orders import Order, OrderRequest
from bot.oms.errors import AdapterBlockedError
from bot.oms.store import FillOutcome, OrderMeta, PositionRow, ProtectionRow
from bot.risk.alerts import AlertLevel
from bot.risk.stops import (
    ProtectiveStopRegistry,
    StopAction,
    StopKind,
    StopPolicy,
    StopRecord,
    SyntheticStop,
    check_synthetic_stop,
    trail_stop,
)

if TYPE_CHECKING:
    from bot.oms.manager import OrderManager

__all__ = ["ProtectionManager"]

S = OrderStatus
STOP_HEARTBEAT = "oms.stops"
MAX_SYNC_PASSES = 5


class _PositionGone(Exception):
    """The position closed while its protection was being adjusted: nothing is left to protect."""


def _closing(qty: Decimal) -> Side:
    return Side.SELL if qty > 0 else Side.BUY


def _protects(qty: Decimal) -> Side:
    return Side.BUY if qty > 0 else Side.SELL


def _tighter(protects: Side, new: Decimal, old: Decimal) -> bool:
    return new > old if protects is Side.BUY else new < old


class ProtectionManager:
    def __init__(self, manager: OrderManager) -> None:
        self.m = manager
        try:
            grace = timedelta(seconds=manager.risk.effective_limits().stop_protection_grace_seconds)
        except Exception:  # limits unreadable: the engine fails closed elsewhere; use a short grace
            grace = timedelta(seconds=10)
        self.registry = ProtectiveStopRegistry(grace=grace)
        self._best: dict[tuple[str, str], Decimal] = {}  # favourable extreme, for trailing
        self._syncing: set[tuple[str, str]] = set()  # instruments being synchronised right now
        self._dirty: set[tuple[str, str]] = (
            set()
        )  # ... whose position changed while that was going on
        if STOP_HEARTBEAT not in manager.risk.heartbeats.components:
            manager.risk.heartbeats.register(
                STOP_HEARTBEAT, max_silence=manager.config.stop_heartbeat_max_silence
            )

    # ------------------------------------------------------------------ fills drive the stop
    async def on_position_change(
        self, adapter: str, key: str, meta: OrderMeta, outcome: FillOutcome
    ) -> None:
        """Called (with the instrument lock held) after every fill."""
        pos = outcome.position
        if pos is None:
            return
        if self.m.spreads.covers(adapter, key):  # a spread leg: guarded as a spread (spreads.py)
            return
        if pos.quantity == 0:
            await self.teardown(adapter, key)
            return
        existing = self.m.store.protection(adapter, key)
        flipped = outcome.previous_quantity != 0 and (outcome.previous_quantity > 0) != (
            pos.quantity > 0
        )
        opening = outcome.previous_quantity == 0 or flipped
        if meta.kind in ("entry", "child") and meta.stop_price is not None:
            if existing is None or opening or existing.protects is not _protects(pos.quantity):
                await self._cancel_orders(existing)  # a flip: the old protection protects nothing
                existing = None
                stop_price = meta.stop_price
            else:  # adding to a position: the stop may tighten, never loosen
                stop_price = (
                    meta.stop_price
                    if _tighter(existing.protects, meta.stop_price, existing.stop_price)
                    else existing.stop_price
                )
            kind = existing.kind if existing else await self._decide_kind(adapter)
            self.m.store.save_protection(
                ProtectionRow(
                    adapter,
                    key,
                    _protects(pos.quantity),
                    stop_price,
                    meta.target_price
                    if meta.target_price is not None
                    else (existing.target_price if existing else None),
                    abs(pos.quantity),
                    kind,
                    existing.stop_cid if existing else None,
                    existing.target_cid if existing else None,
                    meta.strategy_id,
                    pos.product,
                    existing.policy if existing else None,
                    self.m.clock.now(),
                )
            )
        await self.sync(adapter, key)

    async def tighten(self, adapter: str, key: str, new_stop: Decimal) -> bool:
        """Move the protective stop closer to the market (a strategy's trailing stop).

        A stop never loosens: a looser or equal price, or an instrument without protection,
        changes nothing and returns ``False``.
        """
        async with self.m.locks.hold(adapter, key):
            prot = self.m.store.protection(adapter, key)
            if prot is None or not _tighter(prot.protects, new_stop, prot.stop_price):
                return False
            self.m.store.save_protection(
                ProtectionRow(
                    **{**prot.__dict__, "stop_price": new_stop, "updated_at": self.m.clock.now()}
                )
            )
            await self.sync(adapter, key)
            return True

    async def _decide_kind(self, adapter: str) -> str:
        return "native" if self.m.config.prefer_native_stops else "synthetic"

    # ----------------------------------------------------------- stop equals position
    async def sync(self, adapter: str, key: str) -> None:
        """Make the protection match the position *now*.  The caller holds the instrument lock.

        Placing or resizing a protective order awaits the broker, and the order system may process
        further fills while it waits (``_send`` catches up fills).  A second ``sync`` arriving
        then must not run alongside the first with an older view of the position, so it only
        marks the instrument dirty and the running one goes round again.
        """
        token = (adapter, key)
        if token in self._syncing:
            self._dirty.add(token)
            return
        self._syncing.add(token)
        try:
            for _ in range(MAX_SYNC_PASSES):
                self._dirty.discard(token)
                try:
                    await self._sync_once(adapter, key)
                except _PositionGone:
                    return
                if token not in self._dirty:
                    return
            self.m.alert(
                AlertLevel.WARNING,
                "oms.sync_unsettled",
                f"{key}: the position kept changing while its protection was adjusted",
                adapter=adapter,
            )
        finally:
            self._syncing.discard(token)
            self._dirty.discard(token)

    async def _sync_once(self, adapter: str, key: str) -> None:
        if self.m.spreads.covers(adapter, key):
            # spread legs carry no per-leg stop: one on the long leg could leave the short naked
            return
        pos = self.m.store.position(adapter, key)
        prot = self.m.store.protection(adapter, key)
        if pos is None or pos.quantity == 0:
            await self.teardown(adapter, key)
            return
        if prot is None:
            self.m.alert(
                AlertLevel.CRITICAL,
                "oms.unprotected",
                f"{key} has a position and no stop recorded",
                adapter=adapter,
                quantity=str(pos.quantity),
            )
            return
        qty = abs(pos.quantity)
        if prot.protects is not _protects(pos.quantity):
            await self._cancel_orders(prot)
            self.m.store.delete_protection(adapter, key)
            self.registry.remove(adapter, key)
            self.m.alert(
                AlertLevel.CRITICAL,
                "oms.unprotected",
                f"{key} reversed: the old stop no longer protects it",
                adapter=adapter,
            )
            return
        if prot.kind == "native":
            prot = await self._ensure_native(adapter, key, pos, prot, qty)
        prot = ProtectionRow(**{**prot.__dict__, "quantity": qty, "updated_at": self.m.clock.now()})
        self.m.store.save_protection(prot)
        self.registry.upsert(
            StopRecord(
                adapter,
                key,
                prot.protects,
                prot.stop_price,
                qty,
                StopKind.NATIVE if prot.kind == "native" else StopKind.SYNTHETIC,
                prot.stop_cid,
                self.m.clock.now(),
            )
        )

    async def _ensure_native(
        self, adapter: str, key: str, pos: PositionRow, prot: ProtectionRow, qty: Decimal
    ) -> ProtectionRow:
        stop_cid = await self._ensure_order(
            adapter, key, pos, prot, qty, prot.stop_cid, OrderType.STOP, prot.stop_price
        )
        if stop_cid is None:  # the broker cannot hold it: fall back to a synthetic stop
            self.m.alert(
                AlertLevel.WARNING,
                "oms.synthetic_stop",
                f"{key}: no native stop possible, watching prices instead",
                adapter=adapter,
            )
            return ProtectionRow(**{**prot.__dict__, "kind": "synthetic", "stop_cid": None})
        target_cid = prot.target_cid
        if prot.target_price is not None:
            target_cid = await self._ensure_order(
                adapter, key, pos, prot, qty, prot.target_cid, OrderType.LIMIT, prot.target_price
            )
        self.m.faults.hit("after_stop_placed")
        await self._cancel_extras(adapter, key, "stop", keep=stop_cid)
        await self._cancel_extras(adapter, key, "target", keep=target_cid)
        return ProtectionRow(**{**prot.__dict__, "stop_cid": stop_cid, "target_cid": target_cid})

    async def _cancel_extras(self, adapter: str, key: str, kind: str, *, keep: str | None) -> None:
        """At most one live stop and one live target per instrument (two would sell twice)."""
        for _, order in self.m.store.orders_of_kind(kind, adapter):
            if (
                order.instrument.key == key
                and order.client_order_id != keep
                and order.status in (S.ACKNOWLEDGED, S.PARTIALLY_FILLED, S.UNKNOWN)
            ):
                self.m.alert(
                    AlertLevel.WARNING,
                    "oms.duplicate_protection_cancelled",
                    f"{key}: a second live {kind} was found and cancelled",
                    adapter=adapter,
                )
                try:
                    await self.m._cancel_locked(order.client_order_id)
                except (AdapterError, AdapterBlockedError) as exc:
                    self.m.alert(
                        AlertLevel.CRITICAL,
                        "oms.cancel_failed",
                        f"could not cancel the extra {kind} {order.client_order_id}: {exc}",
                    )

    async def _ensure_order(
        self,
        adapter: str,
        key: str,
        pos: PositionRow,
        prot: ProtectionRow,
        qty: Decimal,
        cid: str | None,
        otype: OrderType,
        price: Decimal,
    ) -> str | None:
        """Place or resize one protective order.  Returns its client id, or ``None`` if the broker
        cannot hold this order type (the caller falls back to a synthetic stop)."""
        kind = "stop" if otype is OrderType.STOP else "target"
        spec = self.m.spec_for(key)
        if spec is not None and pos.quantity != 0:
            price = self._on_tick_grid(spec, _closing(pos.quantity), price)
        existing = self.m.get_order(cid) if cid else None
        if existing is None or existing.status.is_terminal:
            # a crash (or the broker) may have left a live order the protection row does not
            # name: adopt it rather than placing a second one next to it
            live = self._find_working(adapter, key, kind)
            if live is not None:
                existing, cid = live, live.client_order_id
        if existing is not None and existing.status in (S.ACKNOWLEDGED, S.PARTIALLY_FILLED):
            same_qty = existing.request.quantity - existing.filled_quantity == qty
            ref_price = (
                existing.request.stop_price
                if otype is OrderType.STOP
                else existing.request.limit_price
            )
            if same_qty and ref_price == price:
                return cid
            if await self._resize(adapter, existing, qty, price, otype):
                return cid
            # The modify failed: the order may be gone (filled) or edits may be refused.
            # Learn what happened first (fills in flight change the position), then replace
            # it with numbers that are current.
            await self.m.catch_up_fills(
                adapter,
                since=existing.created_at - self.m.config.fill_recovery_overlap,
                held_key=key,
            )
            self._dirty.add((adapter, key))
            if self.m.store.protection(adapter, key) is None:
                raise _PositionGone
            fresh = self.m.get_order(existing.client_order_id)
            if fresh is not None and not fresh.status.is_terminal:
                await self.m._cancel_locked(fresh.client_order_id)
        elif existing is not None and existing.status in (S.SUBMITTING, S.UNKNOWN, S.APPROVED):
            await self.m._resolve_one(adapter, existing)  # find out what happened to it first
            again = self.m.get_order(cid or "")
            if again is not None and again.status in (S.ACKNOWLEDGED, S.PARTIALLY_FILLED):
                return await self._ensure_order(adapter, key, pos, prot, qty, cid, otype, price)
        return await self._place(adapter, key, pos, prot, qty, otype, price)

    def _find_working(self, adapter: str, key: str, kind: str) -> Order | None:
        """The newest live protective order of ``kind`` for this instrument (extras are cancelled
        by the caller's resize/replace path, so two stops can never both survive)."""
        live = [
            o
            for _, o in self.m.store.orders_of_kind(kind, adapter)
            if o.instrument.key == key
            and o.status in (S.ACKNOWLEDGED, S.PARTIALLY_FILLED, S.SUBMITTING, S.UNKNOWN)
        ]
        live.sort(key=lambda o: o.created_at)
        return live[-1] if live else None

    async def recover(self, adapter: str, key: str) -> bool:
        """Rebuild the protection of a position that has none recorded, from the entry order that
        created it (its approved stop and target were persisted with it).  True if rebuilt."""
        pos = self.m.store.position(adapter, key)
        if pos is None or pos.quantity == 0:
            return False
        sources = [
            (meta, order)
            for kind in ("entry", "child")
            for meta, order in self.m.store.orders_of_kind(kind, adapter)
            if meta.instrument_key == key
            and meta.stop_price is not None
            and order.filled_quantity > 0
        ]
        if not sources:
            return False
        meta, _ = max(sources, key=lambda t: t[1].created_at)
        self.m.store.save_protection(
            ProtectionRow(
                adapter,
                key,
                _protects(pos.quantity),
                meta.stop_price or Decimal(0),
                meta.target_price,
                abs(pos.quantity),
                await self._decide_kind(adapter),
                None,
                None,
                meta.strategy_id,
                pos.product,
                None,
                self.m.clock.now(),
            )
        )
        await self.sync(adapter, key)
        return True

    async def _place(
        self,
        adapter: str,
        key: str,
        pos: PositionRow,
        prot: ProtectionRow,
        qty: Decimal,
        otype: OrderType,
        price: Decimal,
    ) -> str | None:
        spec = self.m.spec_for(key)
        if spec is None:
            self.m.alert(
                AlertLevel.CRITICAL,
                "oms.no_spec",
                f"cannot protect {key}: instrument not in the master",
            )
            return None
        pos = (
            self.m.store.position(adapter, key) or pos
        )  # the position *now*, not as it was when this pass began
        if pos.quantity == 0:
            raise _PositionGone
        closing = _closing(pos.quantity)
        qty = min(qty, abs(pos.quantity))  # never larger than the position (bug class #9)
        request = OrderRequest(
            client_order_id=new_client_order_id(self.m.journal.mode),
            mode=self.m.journal.mode,
            instrument=spec.instrument,
            side=closing,
            order_type=otype,
            quantity=qty,
            limit_price=price if otype is OrderType.LIMIT else None,
            stop_price=price if otype is OrderType.STOP else None,
            time_in_force=TimeInForce.GTC,
            product=ProductType(pos.product),
            reduce_only=True,
            strategy_id=prot.strategy_id,
            strategy_version="protect",
            account_id=adapter,
            created_at=self.m.clock.now(),
        )
        kind = "stop" if otype is OrderType.STOP else "target"
        meta = OrderMeta(request.client_order_id, adapter, kind, key, prot.strategy_id)
        self.m.faults.hit("after_stop_intent")
        order = await self.m._send(request, adapter, meta)
        if order.status in (S.ACKNOWLEDGED, S.PARTIALLY_FILLED, S.FILLED):
            return order.client_order_id
        reason = order.reject_reason or ""
        if "NOT_SUPPORTED" in reason or "UNKNOWN_INSTRUMENT" in reason:
            return None
        if order.status is S.UNKNOWN:
            return order.client_order_id  # outcome pending: resolved by the next reconciliation
        self.m.alert(
            AlertLevel.CRITICAL,
            "oms.stop_rejected",
            f"{key}: the broker refused the {kind} ({reason}); the position is unprotected",
            adapter=adapter,
        )
        return None

    def _on_tick_grid(self, spec: InstrumentSpec, closing: Side, price: Decimal) -> Decimal:
        """The exchange's tick grid, rounded the safe way for the closing side: a sell stop rounds
        up and a buy stop down, so the stop fires earlier, never later (``safe_direction``)."""
        registry = self.m.registry
        pack = registry.pack_for_exchange(spec.instrument.exchange) if registry else None
        table = pack.tick_table(spec) if pack is not None else None
        if table is None or price <= 0:
            return price  # nothing known: the pre-send check refuses an off-grid price
        return table.round_for_side(price, closing)

    async def _resize(
        self, adapter: str, order: Order, qty: Decimal, price: Decimal, otype: OrderType
    ) -> bool:
        handle = self.m.handle(adapter)
        total = (
            order.filled_quantity + qty
        )  # a broker's quantity is the order's total, fills included
        changes = OrderChanges(
            quantity=total,
            stop_price=price if otype is OrderType.STOP else None,
            limit_price=price if otype is OrderType.LIMIT else None,
        )
        try:
            ack = await handle.call(
                lambda: handle.adapter.modify_order(order.broker_order_id or "", changes),
                op="modify_order",
            )
        except (AdapterError, AdapterBlockedError, NotSupportedError):
            return False
        req = order.request.model_copy(
            update={
                "quantity": total,
                "stop_price": price if otype is OrderType.STOP else order.request.stop_price,
                "limit_price": price if otype is OrderType.LIMIT else order.request.limit_price,
            }
        )
        updated = Order(
            request=req,
            status=order.status,
            broker_order_id=ack.broker_order_id or order.broker_order_id,
            filled_quantity=order.filled_quantity,
            avg_fill_price=order.avg_fill_price,
            created_at=order.created_at,
            updated_at=self.m.clock.now(),
        )
        self.m.store.save_order(updated)
        self.m._index(adapter, updated)
        return True

    # ------------------------------------------------------------------ position closed
    async def _cancel_orders(self, prot: ProtectionRow | None) -> None:
        if prot is None:
            return
        for cid in (prot.stop_cid, prot.target_cid):
            if cid is None:
                continue
            order = self.m.get_order(cid)
            if order is not None and not order.status.is_terminal:
                try:
                    await self.m._cancel_locked(cid)
                except (AdapterError, AdapterBlockedError) as exc:
                    self.m.alert(
                        AlertLevel.WARNING,
                        "oms.cancel_failed",
                        f"could not cancel protective order {cid}: {exc}",
                    )

    async def teardown(self, adapter: str, key: str) -> None:
        """The position is gone: cancel the surviving stop/target (OCO) and forget it."""
        prot = self.m.store.protection(adapter, key)
        await self._cancel_orders(prot)
        if prot is not None:
            self.m.store.delete_protection(adapter, key)
        self.registry.remove(adapter, key)
        self._best.pop((adapter, key), None)

    async def clear_orphans(self) -> int:
        """Cancel protection that outlived its position (crash between closing fill and teardown).

        A stop or target left working at the broker against a position that is gone is not
        protection: if the market reaches it, it *opens* a position the bot does not know about.
        Returns how many instruments were cleaned up.
        """
        cleaned = 0
        flat = {
            (p.adapter, p.instrument_key)
            for p in self.m.store.protections()
            if (pos := self.m.store.position(p.adapter, p.instrument_key)) is None
            or pos.quantity == 0
        }
        for adapter in self.m.handles:
            for kind in ("stop", "target"):
                for meta, order in self.m.store.orders_of_kind(kind, adapter):
                    if order.status.is_terminal:
                        continue
                    pos = self.m.store.position(adapter, meta.instrument_key)
                    if pos is None or pos.quantity == 0:
                        flat.add((adapter, meta.instrument_key))
        for adapter, key in sorted(flat):
            async with self.m.locks.hold(adapter, key):
                pos = self.m.store.position(adapter, key)
                if pos is not None and pos.quantity != 0:
                    continue  # it opened again while we waited for the lock
                await self.teardown(adapter, key)
                for kind in ("stop", "target"):  # orders the protection row no longer names
                    for _, order in self.m.store.orders_of_kind(kind, adapter):
                        if order.instrument.key == key and not order.status.is_terminal:
                            await self.m._cancel_locked(order.client_order_id)
            self.m.alert(
                AlertLevel.WARNING,
                "oms.orphan_protection_cleared",
                f"{key}: cancelled protective orders left behind by a closed position",
                adapter=adapter,
            )
            cleaned += 1
        return cleaned

    # ------------------------------------------------------- synthetic stops and watchdog
    def beat(self) -> None:
        self.m.risk.heartbeats.beat(STOP_HEARTBEAT, self.m.clock.now())

    async def on_quote(
        self, adapter: str, quote: Quote, *, session_open: Decimal | None = None
    ) -> None:
        """Watch a price for synthetic stops (and trail them)."""
        key = quote.instrument_key
        price = (
            quote.last
            if quote.last is not None
            else quote.bid
            if quote.bid is not None
            else quote.ask
        )
        if price is None:
            return
        async with self.m.locks.hold(adapter, key):
            prot = self.m.store.protection(adapter, key)
            pos = self.m.store.position(adapter, key)
            if prot is None or pos is None or pos.quantity == 0 or prot.kind != "synthetic":
                return
            policy = StopPolicy.model_validate_json(prot.policy) if prot.policy else StopPolicy()
            best = self._best.get((adapter, key), pos.avg_price)
            stop = SyntheticStop(prot.protects, prot.stop_price, pos.opened_at, best)
            trailed = trail_stop(stop, price, policy)
            self._best[(adapter, key)] = trailed.best_price
            if trailed.stop_price != prot.stop_price:
                prot = ProtectionRow(
                    **{
                        **prot.__dict__,
                        "stop_price": trailed.stop_price,
                        "updated_at": self.m.clock.now(),
                    }
                )
                self.m.store.save_protection(prot)
            spec = self.m.spec_for(key)
            tick = spec.tick_table.tick_for(price) if spec is not None and spec.tick_table else None
            instruction = check_synthetic_stop(
                trailed,
                price=price,
                now=self.m.clock.now(),
                policy=policy,
                session_open_price=session_open,
                tick=tick,
            )
        if instruction is not None:
            self.m.alert(
                AlertLevel.WARNING,
                "oms.synthetic_stop_triggered",
                f"{key}: {instruction.reason}",
                adapter=adapter,
            )
            await self.m.exit_position(
                adapter,
                key,
                reason=instruction.reason,
                order_type=instruction.order_type,
                limit_price=instruction.limit_price,
            )

    async def tick(self) -> None:
        """One watchdog pass: beat, audit stops against positions, act on the verdicts."""
        now = self.m.clock.now()
        self.beat()
        positions = [
            (p.adapter, p.instrument_key, p.quantity)
            for p in self.m.store.positions()
            if not self.m.spreads.covers(p.adapter, p.instrument_key)
        ]
        for audit in self.registry.audit(positions, now):
            if audit.action is StopAction.OK:
                continue
            if audit.action is StopAction.FLATTEN:
                self.m.alert(
                    AlertLevel.CRITICAL,
                    "oms.unprotected_flatten",
                    f"{audit.instrument_key}: {audit.message}",
                    adapter=audit.adapter,
                )
                await self.m.exit_position(
                    audit.adapter,
                    audit.instrument_key,
                    reason="unprotected beyond the grace period",
                )
            elif audit.action is StopAction.RESIZE:
                async with self.m.locks.hold(audit.adapter, audit.instrument_key):
                    await self.sync(audit.adapter, audit.instrument_key)
            else:
                self.m.alert(
                    AlertLevel.WARNING,
                    "oms.stop_pending",
                    f"{audit.instrument_key}: {audit.message}",
                    adapter=audit.adapter,
                )

    async def watchdog(self, now: datetime | None = None) -> list[str]:
        """If the stop manager itself went silent, flatten what synthetic stops were guarding."""
        now = now or self.m.clock.now()
        status = self.m.risk.heartbeats.status(now)
        if STOP_HEARTBEAT not in status.missing:
            return []
        flattened: list[str] = []
        # The watchdog takes over the stop manager's duty now; the Risk Engine refuses exits
        # while any heartbeat is missing, so record this one before asking for approvals.
        self.beat()
        self.m.alert(
            AlertLevel.CRITICAL,
            "oms.stop_manager_silent",
            "the stop manager missed its heartbeat: flattening positions on synthetic stops",
        )
        for prot in self.m.store.protections():
            if prot.kind != "synthetic":
                continue
            await self.m.exit_position(
                prot.adapter, prot.instrument_key, reason="stop manager heartbeat lost"
            )
            flattened.append(prot.instrument_key)
        return flattened

    _ = ZERO

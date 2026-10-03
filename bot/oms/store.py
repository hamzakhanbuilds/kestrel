"""OMS persistence: order metadata, net positions and protection rows, on top of the journal.

Position and protection updates are written in the *same transaction* as the fill / order change
that caused them, so a crash can never leave a recorded fill without its position (or vice versa).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import sqlalchemy as sa

from bot.core.decimals import ZERO
from bot.core.enums import Side
from bot.core.journal import Journal
from bot.core.journal.journal import JournalTx
from bot.core.journal.models import FillRow, OmsOrderRow, OmsPositionRow, OmsProtectionRow
from bot.core.orders import Fill, Order

__all__ = [
    "FillOutcome",
    "OmsStore",
    "OrderMeta",
    "PositionRow",
    "ProtectionRow",
    "apply_fill_to_position",
]


@dataclass(frozen=True)
class OrderMeta:
    client_order_id: str
    adapter: str
    kind: str  # entry | exit | flatten | stop | target | child | parent
    instrument_key: str
    strategy_id: str
    parent_id: str | None = None
    decision_id: str | None = None
    stop_price: Decimal | None = None
    target_price: Decimal | None = None
    risk_amount: Decimal | None = None
    freeze_quantity: Decimal | None = None
    group_id: str | None = None
    expected_price: Decimal | None = (
        None  # entries: the touch when the order went out (for slippage)
    )


@dataclass(frozen=True)
class PositionRow:
    adapter: str
    instrument_key: str
    quantity: Decimal  # signed
    avg_price: Decimal
    strategy_id: str
    product: str
    opened_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ProtectionRow:
    adapter: str
    instrument_key: str
    protects: Side  # BUY = protects a long
    stop_price: Decimal
    target_price: Decimal | None
    quantity: Decimal
    kind: str  # native | synthetic
    stop_cid: str | None
    target_cid: str | None
    strategy_id: str
    product: str
    policy: str | None
    updated_at: datetime


@dataclass(frozen=True)
class FillOutcome:
    applied: bool  # False for a duplicate fill
    order: Order | None
    position: PositionRow | None  # after the fill (quantity may be 0)
    previous_quantity: Decimal
    realized_pnl: Decimal  # instrument currency, gross of fees, for the closed part
    closed_quantity: Decimal
    opened_at: datetime | None  # when the position being closed was opened
    previous_avg_price: Decimal = (
        ZERO  # the average entry price before this fill (what a closing fill closes)
    )
    previous_expected_price: Decimal | None = None  # ... and the price that was expected for it


def apply_fill_to_position(
    old_qty: Decimal, old_avg: Decimal, side: Side, qty: Decimal, price: Decimal
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """New (quantity, average price, realized P&L per unit-weighted total, closed quantity).

    Realized P&L is in price terms times quantity (the caller multiplies by contract multiplier).
    """
    signed = qty if side is Side.BUY else -qty
    new_qty = old_qty + signed
    if old_qty == 0 or (old_qty > 0) == (signed > 0):  # opening or adding
        total = abs(new_qty)
        avg = (abs(old_qty) * old_avg + qty * price) / total
        return new_qty, avg, ZERO, ZERO
    closing = min(abs(old_qty), qty)
    pnl = closing * (price - old_avg) * (1 if old_qty > 0 else -1)
    if new_qty == 0:
        return ZERO, ZERO, pnl, closing
    if (new_qty > 0) == (old_qty > 0):  # partially closed: the average of the rest is unchanged
        return new_qty, old_avg, pnl, closing
    return new_qty, price, pnl, closing  # flipped through zero: the remainder opened at this price


class OmsStore:
    def __init__(self, journal: Journal) -> None:
        self.journal = journal

    # ------------------------------------------------------------------ order metadata
    @staticmethod
    def _meta_row(m: OrderMeta, now: datetime) -> OmsOrderRow:
        return OmsOrderRow(
            client_order_id=m.client_order_id,
            adapter=m.adapter,
            kind=m.kind,
            parent_id=m.parent_id,
            instrument_key=m.instrument_key,
            strategy_id=m.strategy_id,
            decision_id=m.decision_id,
            stop_price=m.stop_price,
            target_price=m.target_price,
            risk_amount=m.risk_amount,
            freeze_quantity=m.freeze_quantity,
            group_id=m.group_id,
            expected_price=m.expected_price,
            created_at=now,
        )

    @staticmethod
    def _meta(r: OmsOrderRow) -> OrderMeta:
        return OrderMeta(
            r.client_order_id,
            r.adapter,
            r.kind,
            r.instrument_key,
            r.strategy_id,
            r.parent_id,
            r.decision_id,
            r.stop_price,
            r.target_price,
            r.risk_amount,
            r.freeze_quantity,
            r.group_id,
            r.expected_price,
        )

    def save_order(
        self, order: Order, meta: OrderMeta | None = None, tx: JournalTx | None = None
    ) -> None:
        def run(t: JournalTx) -> None:
            t.upsert_order(order)
            if meta is not None and t.session.get(OmsOrderRow, meta.client_order_id) is None:
                t.session.add(self._meta_row(meta, order.created_at))

        if tx is not None:
            run(tx)
            return
        with self.journal.transaction() as t:
            run(t)

    def meta(self, client_order_id: str) -> OrderMeta | None:
        with self.journal.transaction() as t:
            row = t.session.get(OmsOrderRow, client_order_id)
            return self._meta(row) if row else None

    def children(self, parent_id: str) -> list[Order]:
        with self.journal.transaction() as t:
            ids = (
                t.session.execute(
                    sa.select(OmsOrderRow.client_order_id).where(OmsOrderRow.parent_id == parent_id)
                )
                .scalars()
                .all()
            )
            orders = [t.get_order(i) for i in ids]
        return [o for o in orders if o is not None]

    def orders_of_kind(
        self, kind: str, adapter: str | None = None
    ) -> list[tuple[OrderMeta, Order]]:
        with self.journal.transaction() as t:
            q = sa.select(OmsOrderRow).where(OmsOrderRow.kind == kind)
            if adapter:
                q = q.where(OmsOrderRow.adapter == adapter)
            rows = t.session.execute(q).scalars().all()
            out = []
            for r in rows:
                o = t.get_order(r.client_order_id)
                if o is not None:
                    out.append((self._meta(r), o))
            return out

    def metas_for(self, adapter: str) -> dict[str, OrderMeta]:
        with self.journal.transaction() as t:
            rows = (
                t.session.execute(sa.select(OmsOrderRow).where(OmsOrderRow.adapter == adapter))
                .scalars()
                .all()
            )
            return {r.client_order_id: self._meta(r) for r in rows}

    def has_fill(self, broker: str, fill_id: str) -> bool:
        with self.journal.transaction() as t:
            found = t.session.execute(
                sa.select(FillRow.id).where(FillRow.broker == broker, FillRow.fill_id == fill_id)
            ).first()
            return found is not None

    # ------------------------------------------------------------------ positions
    @staticmethod
    def _pos(r: OmsPositionRow) -> PositionRow:
        return PositionRow(
            r.adapter,
            r.instrument_key,
            r.quantity,
            r.avg_price,
            r.strategy_id,
            r.product,
            r.opened_at,
            r.updated_at,
        )

    def position(self, adapter: str, key: str) -> PositionRow | None:
        with self.journal.transaction() as t:
            row = t.session.get(OmsPositionRow, (adapter, key))
            return self._pos(row) if row else None

    def positions(self, adapter: str | None = None) -> list[PositionRow]:
        with self.journal.transaction() as t:
            q = sa.select(OmsPositionRow).where(OmsPositionRow.quantity != "0")
            rows = t.session.execute(q).scalars().all()
            return [self._pos(r) for r in rows if adapter in (None, r.adapter) and r.quantity != 0]

    def record_fill(
        self,
        adapter: str,
        fill: Fill,
        order: Order,
        *,
        strategy_id: str,
        product: str,
        multiplier: Decimal,
        now: datetime,
        expected_price: Decimal | None = None,
    ) -> FillOutcome:
        """Atomically: insert the fill (dedupe), update the order and the net position."""
        with self.journal.transaction() as t:
            if not t.add_fill(fill):
                return FillOutcome(False, None, None, ZERO, ZERO, ZERO, None)
            t.upsert_order(order)
            row = t.session.get(OmsPositionRow, (adapter, fill.instrument_key))
            old_q = row.quantity if row else ZERO
            old_avg = row.avg_price if row else ZERO
            new_q, avg, pnl, closed = apply_fill_to_position(
                old_q, old_avg, fill.side, fill.quantity, fill.price
            )
            opened = row.opened_at if row and old_q != 0 else fill.exchange_ts
            old_expected = row.expected_price if row and old_q != 0 else None
            signed = fill.quantity if fill.side is Side.BUY else -fill.quantity
            if new_q == 0:
                new_expected = None
            elif old_q == 0 or (new_q > 0) != (old_q > 0):  # opened, or flipped through zero
                new_expected = expected_price
            elif (old_q > 0) == (
                signed > 0
            ):  # added to the position: weight like the average price
                new_expected = (
                    (abs(old_q) * old_expected + fill.quantity * expected_price) / abs(new_q)
                    if old_expected is not None and expected_price is not None
                    else None
                )
            else:  # partly closed: the rest keeps its expectation
                new_expected = old_expected
            if row is None:
                row = OmsPositionRow(
                    adapter=adapter,
                    instrument_key=fill.instrument_key,
                    quantity=new_q,
                    avg_price=avg,
                    strategy_id=strategy_id,
                    product=product,
                    opened_at=fill.exchange_ts,
                    updated_at=now,
                    expected_price=new_expected,
                )
                t.session.add(row)
            else:
                if old_q == 0 or (new_q != 0 and (new_q > 0) != (old_q > 0)):
                    row.opened_at, row.strategy_id, row.product = (
                        fill.exchange_ts,
                        strategy_id,
                        product,
                    )
                row.quantity, row.avg_price, row.updated_at = new_q, avg, now
                row.expected_price = new_expected
            t.session.flush()
            return FillOutcome(
                True,
                order,
                self._pos(row),
                old_q,
                pnl * multiplier,
                closed,
                opened,
                old_avg,
                old_expected,
            )

    def set_position(
        self,
        adapter: str,
        key: str,
        qty: Decimal,
        avg: Decimal,
        *,
        strategy_id: str,
        product: str = "CASH",
        now: datetime,
    ) -> None:
        """Used by reconciliation resolution/adoption only."""
        with self.journal.transaction() as t:
            row = t.session.get(OmsPositionRow, (adapter, key))
            if row is None:
                t.session.add(
                    OmsPositionRow(
                        adapter=adapter,
                        instrument_key=key,
                        quantity=qty,
                        avg_price=avg,
                        strategy_id=strategy_id,
                        product=product,
                        opened_at=now,
                        updated_at=now,
                    )
                )
            else:
                row.quantity, row.avg_price, row.updated_at = qty, avg, now

    # ------------------------------------------------------------------ protection
    @staticmethod
    def _prot(r: OmsProtectionRow) -> ProtectionRow:
        return ProtectionRow(
            r.adapter,
            r.instrument_key,
            Side(r.protects),
            r.stop_price,
            r.target_price,
            r.quantity,
            r.kind,
            r.stop_cid,
            r.target_cid,
            r.strategy_id,
            r.product,
            r.policy,
            r.updated_at,
        )

    def protection(self, adapter: str, key: str) -> ProtectionRow | None:
        with self.journal.transaction() as t:
            row = t.session.get(OmsProtectionRow, (adapter, key))
            return self._prot(row) if row else None

    def protections(self, adapter: str | None = None) -> list[ProtectionRow]:
        with self.journal.transaction() as t:
            rows = t.session.execute(sa.select(OmsProtectionRow)).scalars().all()
            return [self._prot(r) for r in rows if adapter in (None, r.adapter)]

    def save_protection(self, p: ProtectionRow) -> None:
        with self.journal.transaction() as t:
            row = t.session.get(OmsProtectionRow, (p.adapter, p.instrument_key))
            values: dict[str, Any] = {
                "protects": p.protects.value,
                "stop_price": p.stop_price,
                "target_price": p.target_price,
                "quantity": p.quantity,
                "kind": p.kind,
                "stop_cid": p.stop_cid,
                "target_cid": p.target_cid,
                "strategy_id": p.strategy_id,
                "product": p.product,
                "policy": p.policy,
                "updated_at": p.updated_at,
            }
            if row is None:
                t.session.add(
                    OmsProtectionRow(adapter=p.adapter, instrument_key=p.instrument_key, **values)
                )
            else:
                for k, v in values.items():
                    setattr(row, k, v)

    def delete_protection(self, adapter: str, key: str) -> None:
        with self.journal.transaction() as t:
            row = t.session.get(OmsProtectionRow, (adapter, key))
            if row is not None:
                t.session.delete(row)

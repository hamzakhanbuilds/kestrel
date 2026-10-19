"""The journal: durable, mode-pinned, append-only history plus normalised order/fill tables.

Use :meth:`Journal.transaction` to group several writes atomically (for example an order state
change *and* its audit event).  Convenience methods cover the common single writes.

Write-ahead discipline (SPEC §9.1): persist first, then act.  See ``writeahead.py`` for the
helper the OMS uses so a crash between "decided" and "done" is always recoverable.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from bot.core.clock import Clock, SystemClock
from bot.core.config import AppConfig
from bot.core.dataio import dump_json, parse_json
from bot.core.enums import Mode, OrderStatus, Side
from bot.core.ids import new_ulid
from bot.core.journal.engine import (
    JournalError,
    ModeMismatchError,
    create_journal_engine,
    ensure_mode,
    migrate,
)
from bot.core.journal.events import EventType, NewEvent, Phase, StoredEvent, compute_hash
from bot.core.journal.models import (
    GENESIS_HASH,
    EventRow,
    FillRow,
    KvStateRow,
    MetaRow,
    NonceRow,
    OrderRow,
    PositionSnapshotRow,
    TradeRow,
)
from bot.core.journal.records import PositionSnapshotEntry, TradeRecord
from bot.core.money import Money
from bot.core.orders import Fill, Liquidity, Order, OrderRequest, Position

__all__ = [
    "ChainVerification",
    "Journal",
    "JournalHealth",
    "JournalTx",
    "stored_event_from_row",
]

_PG_CHAIN_LOCK_KEY = 7_301_001


@dataclass(frozen=True)
class ChainVerification:
    ok: bool
    checked: int
    first_bad_seq: int | None
    detail: str
    head: str | None = None  # the last event's hash when the chain verified


@dataclass(frozen=True)
class JournalHealth:
    ok: bool
    detail: str
    event_count: int = 0


def stored_event_from_row(row: EventRow) -> StoredEvent:
    return StoredEvent(
        seq=row.seq,
        event_id=row.event_id,
        ts=row.ts,
        mode=Mode(row.mode),
        event_type=EventType(row.event_type),
        phase=Phase(row.phase) if row.phase else None,
        intent_id=row.intent_id,
        entity_type=row.entity_type,
        entity_id=row.entity_id,
        strategy_id=row.strategy_id,
        account_id=row.account_id,
        basket_id=row.basket_id,
        payload=parse_json(row.payload),
        prev_hash=row.prev_hash,
        hash=row.hash,
    )


def _trade_from_row(row: TradeRow) -> TradeRecord:
    return TradeRecord(
        trade_id=row.trade_id,
        account_id=row.account_id,
        basket_id=row.basket_id,
        strategy_id=row.strategy_id,
        strategy_version=row.strategy_version,
        parameters_hash=row.parameters_hash,
        instrument_key=row.instrument_key,
        market=row.market,
        regime_label=row.regime_label,
        side=Side(row.side),
        quantity=row.quantity,
        signal_ts=row.signal_ts,
        order_ts=row.order_ts,
        entry_fill_ts=row.entry_fill_ts,
        closed_at=row.closed_at,
        expected_entry_price=row.expected_entry_price,
        actual_entry_price=row.actual_entry_price,
        exit_price=row.exit_price,
        slippage=(
            Money(amount=row.slippage, currency=row.instrument_currency)
            if row.slippage is not None
            else None
        ),
        costs=Money(amount=row.costs, currency=row.base_currency),
        mae=row.mae,
        mfe=row.mfe,
        holding_seconds=row.holding_seconds,
        ai_verdict=row.ai_verdict,
        ai_thesis=row.ai_thesis,
        exit_reason=row.exit_reason,
        pnl_instrument=Money(amount=row.pnl_instrument, currency=row.instrument_currency),
        pnl_base=Money(amount=row.pnl_base, currency=row.base_currency),
    )


def _order_from_row(row: OrderRow) -> Order:
    return Order(
        request=OrderRequest.model_validate_json(row.request_json),
        status=OrderStatus(row.status),
        broker_order_id=row.broker_order_id,
        filled_quantity=row.filled_quantity,
        avg_fill_price=row.avg_fill_price,
        reject_reason=row.reject_reason,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class JournalTx:
    """Operations available inside one journal transaction."""

    def __init__(self, journal: Journal, session: Session) -> None:
        self._journal = journal
        self._session = session

    @property
    def session(self) -> Session:
        return self._session

    # ------------------------------------------------------------------ events
    def append(self, event: NewEvent) -> StoredEvent:
        """Append an event, extending the hash chain."""
        session = self._session
        if session.bind is not None and session.bind.dialect.name == "postgresql":
            session.execute(sa.text("SELECT pg_advisory_xact_lock(:k)"), {"k": _PG_CHAIN_LOCK_KEY})
        prev = session.execute(
            sa.select(EventRow.hash).order_by(EventRow.seq.desc()).limit(1)
        ).scalar()
        prev_hash = prev if prev is not None else GENESIS_HASH
        ts = event.ts or self._journal.clock.now()
        payload_text = dump_json(event.payload)
        mode = self._journal.mode.value
        digest = compute_hash(
            prev_hash=prev_hash,
            event_id=event.event_id,
            ts=ts,
            mode=mode,
            event_type=event.event_type.value,
            phase=event.phase.value if event.phase else None,
            intent_id=event.intent_id,
            entity_type=event.entity_type,
            entity_id=event.entity_id,
            strategy_id=event.strategy_id,
            payload_text=payload_text,
            account_id=event.account_id,
            basket_id=event.basket_id,
        )
        row = EventRow(
            event_id=event.event_id,
            ts=ts,
            mode=mode,
            event_type=event.event_type.value,
            phase=event.phase.value if event.phase else None,
            intent_id=event.intent_id,
            entity_type=event.entity_type,
            entity_id=event.entity_id,
            strategy_id=event.strategy_id,
            account_id=event.account_id,
            basket_id=event.basket_id,
            payload=payload_text,
            prev_hash=prev_hash,
            hash=digest,
        )
        session.add(row)
        session.flush()
        return stored_event_from_row(row)

    # ------------------------------------------------------------------ orders
    def upsert_order(self, order: Order) -> None:
        """Insert or update an order's normalised row.  Enforces mode isolation and finality."""
        request = order.request
        if request.mode is not self._journal.mode:
            raise ModeMismatchError(
                f"order {request.client_order_id} is a {request.mode.value} order; this journal "
                f"is {self._journal.mode.value}"
            )
        row = self._session.get(OrderRow, request.client_order_id)
        if row is None:
            row = OrderRow(client_order_id=request.client_order_id, mode=request.mode.value)
            self._session.add(row)
        else:
            previous = OrderStatus(row.status)
            if previous.is_terminal and previous is not order.status:
                raise JournalError(
                    f"order {request.client_order_id} is already {previous.value}; "
                    f"refusing to move it to {order.status.value}"
                )
        row.broker_order_id = order.broker_order_id
        row.status = order.status.value
        row.instrument_key = request.instrument.key
        row.side = request.side.value
        row.order_type = request.order_type.value
        row.time_in_force = request.time_in_force.value
        row.product = request.product.value
        row.quantity = request.quantity
        row.limit_price = request.limit_price
        row.stop_price = request.stop_price
        row.filled_quantity = order.filled_quantity
        row.avg_fill_price = order.avg_fill_price
        row.strategy_id = request.strategy_id
        row.strategy_version = request.strategy_version
        row.signal_id = request.signal_id
        row.parent_client_order_id = request.parent_client_order_id
        row.account_id = request.account_id
        row.basket_id = request.basket_id
        row.reject_reason = order.reject_reason
        row.request_json = request.model_dump_json()
        row.created_at = order.created_at
        row.updated_at = order.updated_at
        self._session.flush()

    def get_order(self, client_order_id: str) -> Order | None:
        row = self._session.get(OrderRow, client_order_id)
        return _order_from_row(row) if row is not None else None

    def orders_with_status(self, statuses: Sequence[OrderStatus]) -> list[Order]:
        rows = self._session.execute(
            sa.select(OrderRow)
            .where(OrderRow.status.in_([s.value for s in statuses]))
            .order_by(OrderRow.created_at, OrderRow.client_order_id)
        ).scalars()
        return [_order_from_row(r) for r in rows]

    # ------------------------------------------------------------------ fills
    def add_fill(self, fill: Fill) -> bool:
        """Insert a fill; returns ``False`` and changes nothing if ``(broker, fill_id)`` exists."""
        row = FillRow(
            broker=fill.broker,
            fill_id=fill.fill_id,
            client_order_id=fill.client_order_id,
            broker_order_id=fill.broker_order_id,
            instrument_key=fill.instrument_key,
            side=fill.side.value,
            quantity=fill.quantity,
            price=fill.price,
            fees_amount=fill.fees.amount if fill.fees else None,
            fees_currency=fill.fees.currency if fill.fees else None,
            fee_breakdown_json=dump_json(
                {
                    k: {"amount": v.amount, "currency": v.currency}
                    for k, v in fill.fee_breakdown.items()
                }
            ),
            liquidity=fill.liquidity.value if fill.liquidity else None,
            exchange_ts=fill.exchange_ts,
            receive_ts=fill.receive_ts,
            recorded_at=self._journal.clock.now(),
        )
        try:
            with self._session.begin_nested():
                self._session.add(row)
                self._session.flush()
        except IntegrityError:
            return False
        return True

    def fills_for_order(self, client_order_id: str) -> list[Fill]:
        rows = self._session.execute(
            sa.select(FillRow)
            .where(FillRow.client_order_id == client_order_id)
            .order_by(FillRow.id)
        ).scalars()
        result: list[Fill] = []
        for row in rows:
            breakdown = {
                name: Money(amount=item["amount"], currency=item["currency"])
                for name, item in parse_json(row.fee_breakdown_json).items()
            }
            result.append(
                Fill(
                    fill_id=row.fill_id,
                    broker=row.broker,
                    client_order_id=row.client_order_id,
                    broker_order_id=row.broker_order_id,
                    instrument_key=row.instrument_key,
                    side=Side(row.side),
                    quantity=row.quantity,
                    price=row.price,
                    fees=Money(amount=row.fees_amount, currency=row.fees_currency)
                    if row.fees_amount is not None and row.fees_currency
                    else None,
                    fee_breakdown=breakdown,
                    liquidity=Liquidity(row.liquidity) if row.liquidity else None,
                    exchange_ts=row.exchange_ts,
                    receive_ts=row.receive_ts,
                )
            )
        return result

    # ------------------------------------------------------------------ positions / trades
    def add_position_snapshot(
        self,
        broker: str,
        account_id: str,
        positions: Sequence[Position],
        ts: datetime | None = None,
    ) -> str:
        snapshot_id = new_ulid()
        stamp = ts or self._journal.clock.now()
        for position in positions:
            self._session.add(
                PositionSnapshotRow(
                    snapshot_id=snapshot_id,
                    ts=stamp,
                    broker=broker,
                    account_id=account_id,
                    instrument_key=position.instrument.key,
                    quantity=position.quantity,
                    avg_price=position.avg_price,
                    mark_price=position.mark_price,
                    currency=position.instrument.currency,
                    unrealized_pnl=position.unrealized_pnl.amount
                    if position.unrealized_pnl
                    else None,
                    realized_pnl=position.realized_pnl.amount if position.realized_pnl else None,
                    product=position.product.value,
                )
            )
        self._session.flush()
        return snapshot_id

    def add_trade(self, trade: TradeRecord) -> None:
        self._session.add(
            TradeRow(
                trade_id=trade.trade_id,
                account_id=trade.account_id,
                basket_id=trade.basket_id,
                strategy_id=trade.strategy_id,
                strategy_version=trade.strategy_version,
                parameters_hash=trade.parameters_hash,
                instrument_key=trade.instrument_key,
                market=trade.market,
                regime_label=trade.regime_label,
                side=trade.side.value,
                quantity=trade.quantity,
                signal_ts=trade.signal_ts,
                order_ts=trade.order_ts,
                entry_fill_ts=trade.entry_fill_ts,
                closed_at=trade.closed_at,
                expected_entry_price=trade.expected_entry_price,
                actual_entry_price=trade.actual_entry_price,
                exit_price=trade.exit_price,
                slippage=trade.slippage.amount if trade.slippage else None,
                costs=trade.costs.amount,
                mae=trade.mae,
                mfe=trade.mfe,
                holding_seconds=trade.holding_seconds,
                ai_verdict=trade.ai_verdict,
                ai_thesis=trade.ai_thesis,
                exit_reason=trade.exit_reason,
                instrument_currency=trade.pnl_instrument.currency,
                base_currency=trade.pnl_base.currency,
                pnl_instrument=trade.pnl_instrument.amount,
                pnl_base=trade.pnl_base.amount,
            )
        )
        self._session.flush()

    # ------------------------------------------------------------------ component state
    def get_state(self, key: str) -> tuple[dict[str, Any], int] | None:
        """Latest persisted value and its version for ``key`` (``None`` if never written)."""
        row = self._session.get(KvStateRow, key)
        if row is None:
            return None
        return parse_json(row.value), row.version

    def put_state(
        self, key: str, value: dict[str, Any], *, expected_version: int | None = None
    ) -> int:
        """Store ``value`` for ``key`` and audit the change; returns the new version.

        ``expected_version`` gives optimistic concurrency: a mismatch raises ``JournalError``.
        """
        row = self._session.get(KvStateRow, key)
        current = row.version if row is not None else 0
        if expected_version is not None and expected_version != current:
            raise JournalError(
                f"state '{key}' changed concurrently "
                f"(expected v{expected_version}, found v{current})"
            )
        text = dump_json(value)
        now = self._journal.clock.now()
        if row is None:
            row = KvStateRow(key=key, value=text, version=1, updated_at=now)
            self._session.add(row)
        else:
            row.value = text
            row.version = current + 1
            row.updated_at = now
        self._session.flush()
        self.append(
            NewEvent(
                event_type=EventType.STATE_CHANGE,
                entity_type="state",
                entity_id=key,
                payload={"version": row.version, "value": value},
            )
        )
        return row.version

    # ------------------------------------------------------------------ single-use nonces
    def consume_nonce(self, nonce: str, client_order_id: str, expires_at: datetime) -> bool:
        """Record ``nonce`` as used.  ``False`` if it was already consumed (a replay)."""
        row = NonceRow(
            nonce=nonce,
            client_order_id=client_order_id,
            expires_at=expires_at,
            consumed_at=self._journal.clock.now(),
        )
        try:
            with self._session.begin_nested():
                self._session.add(row)
                self._session.flush()
        except IntegrityError:
            return False
        return True


class Journal:
    """Mode-pinned journal bound to one database."""

    def __init__(
        self,
        engine: sa.Engine,
        mode: Mode,
        *,
        clock: Clock | None = None,
        apply_migrations: bool = True,
    ) -> None:
        self._engine = engine
        self.mode = mode
        self.clock: Clock = clock or SystemClock()
        self._lock = threading.RLock()
        if apply_migrations:
            migrate(engine)
        ensure_mode(engine, mode)

    @classmethod
    def open(
        cls, config: AppConfig, mode: Mode | None = None, *, clock: Clock | None = None
    ) -> Journal:
        """Open (creating if needed) the journal for ``mode`` using ``config``."""
        chosen = mode or config.mode
        if config.database.backend.value == "sqlite":
            config.db_path(chosen).parent.mkdir(parents=True, exist_ok=True)
        engine = create_journal_engine(
            config.database_url(chosen), synchronous=config.database.sqlite_synchronous
        )
        return cls(engine, chosen, clock=clock)

    @property
    def engine(self) -> sa.Engine:
        return self._engine

    def dispose(self) -> None:
        self._engine.dispose()

    # ------------------------------------------------------------------ transactions
    @contextmanager
    def transaction(self) -> Iterator[JournalTx]:
        """One atomic unit of work; commits on success, rolls back on any exception."""
        with self._lock, Session(self._engine, expire_on_commit=False) as session, session.begin():
            yield JournalTx(self, session)

    # ------------------------------------------------------------------ convenience writes
    def append(self, event: NewEvent) -> StoredEvent:
        with self.transaction() as tx:
            return tx.append(event)

    def record_order(self, order: Order, event: NewEvent | None = None) -> StoredEvent | None:
        """Upsert the order row and (optionally) its audit event atomically."""
        with self.transaction() as tx:
            tx.upsert_order(order)
            return tx.append(event) if event is not None else None

    def record_fill(self, fill: Fill) -> bool:
        """Store a fill and its FILL event once; duplicates are ignored (returns False)."""
        with self.transaction() as tx:
            if not tx.add_fill(fill):
                return False
            tx.append(
                NewEvent(
                    event_type=EventType.FILL,
                    entity_type="order",
                    entity_id=fill.client_order_id or fill.broker_order_id,
                    payload=fill.model_dump(mode="json"),
                )
            )
            return True

    def snapshot_positions(
        self,
        broker: str,
        account_id: str,
        positions: Sequence[Position],
        ts: datetime | None = None,
    ) -> str:
        with self.transaction() as tx:
            snapshot_id = tx.add_position_snapshot(broker, account_id, positions, ts)
            tx.append(
                NewEvent(
                    event_type=EventType.POSITION_SNAPSHOT,
                    entity_type="account",
                    entity_id=account_id,
                    payload={
                        "snapshot_id": snapshot_id,
                        "broker": broker,
                        "positions": {p.instrument.key: p.quantity for p in positions},
                    },
                )
            )
            return snapshot_id

    def record_trade(self, trade: TradeRecord) -> None:
        with self.transaction() as tx:
            tx.add_trade(trade)
            tx.append(
                NewEvent(
                    event_type=EventType.SYSTEM,
                    entity_type="trade",
                    entity_id=trade.trade_id,
                    strategy_id=trade.strategy_id,
                    payload={
                        "kind": "trade_closed",
                        "pnl_base": trade.pnl_base.model_dump(mode="json"),
                    },
                )
            )

    def get_state(self, key: str) -> tuple[dict[str, Any], int] | None:
        with self.transaction() as tx:
            return tx.get_state(key)

    def put_state(
        self, key: str, value: dict[str, Any], *, expected_version: int | None = None
    ) -> int:
        with self.transaction() as tx:
            return tx.put_state(key, value, expected_version=expected_version)

    def consume_nonce(self, nonce: str, client_order_id: str, expires_at: datetime) -> bool:
        with self.transaction() as tx:
            return tx.consume_nonce(nonce, client_order_id, expires_at)

    # ------------------------------------------------------------------ reads
    def get_order(self, client_order_id: str) -> Order | None:
        with self.transaction() as tx:
            return tx.get_order(client_order_id)

    def open_orders(self) -> list[Order]:
        """Orders that may still produce fills (used by startup recovery)."""
        working = [s for s in OrderStatus if s.is_working or s is OrderStatus.APPROVED]
        with self.transaction() as tx:
            return tx.orders_with_status(working)

    def fills_for_order(self, client_order_id: str) -> list[Fill]:
        with self.transaction() as tx:
            return tx.fills_for_order(client_order_id)

    def events(
        self,
        *,
        event_type: EventType | None = None,
        entity_id: str | None = None,
        since_seq: int = 0,
        limit: int | None = 1000,
    ) -> list[StoredEvent]:
        query = sa.select(EventRow).where(EventRow.seq > since_seq).order_by(EventRow.seq)
        if event_type is not None:
            query = query.where(EventRow.event_type == event_type.value)
        if entity_id is not None:
            query = query.where(EventRow.entity_id == entity_id)
        if limit is not None:
            query = query.limit(limit)
        with self.transaction() as tx:
            return [stored_event_from_row(r) for r in tx.session.execute(query).scalars()]

    def count_events(self) -> int:
        with self.transaction() as tx:
            return int(tx.session.execute(sa.select(sa.func.count(EventRow.seq))).scalar_one())

    def position_snapshot(self, snapshot_id: str) -> list[PositionSnapshotEntry]:
        with self.transaction() as tx:
            rows = tx.session.execute(
                sa.select(PositionSnapshotRow)
                .where(PositionSnapshotRow.snapshot_id == snapshot_id)
                .order_by(PositionSnapshotRow.id)
            ).scalars()
            return [
                PositionSnapshotEntry(
                    snapshot_id=r.snapshot_id,
                    ts=r.ts,
                    broker=r.broker,
                    account_id=r.account_id,
                    instrument_key=r.instrument_key,
                    quantity=r.quantity,
                    avg_price=r.avg_price,
                    mark_price=r.mark_price,
                    currency=r.currency,
                    unrealized_pnl=r.unrealized_pnl,
                    realized_pnl=r.realized_pnl,
                    product=r.product,
                )
                for r in rows
            ]

    def trades(
        self,
        *,
        strategy_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
    ) -> list[TradeRecord]:
        """Completed round trips, oldest close first (``since`` inclusive, ``until`` exclusive)."""
        query = sa.select(TradeRow).order_by(TradeRow.closed_at, TradeRow.trade_id)
        if strategy_id is not None:
            query = query.where(TradeRow.strategy_id == strategy_id)
        if since is not None:
            query = query.where(TradeRow.closed_at >= since)
        if until is not None:
            query = query.where(TradeRow.closed_at < until)
        if limit is not None:
            query = query.limit(limit)
        with self.transaction() as tx:
            return [_trade_from_row(r) for r in tx.session.execute(query).scalars()]

    def trade_count(self) -> int:
        with self.transaction() as tx:
            return int(tx.session.execute(sa.select(sa.func.count(TradeRow.trade_id))).scalar_one())

    # ------------------------------------------------------------------ integrity & health
    def verify_chain(self, batch_size: int = 1000) -> ChainVerification:
        """Recompute every event hash and check the links; reports the first bad sequence."""
        checked = 0
        prev_hash = GENESIS_HASH
        last_seq = 0
        while True:
            with self.transaction() as tx:
                rows = list(
                    tx.session.execute(
                        sa.select(EventRow)
                        .where(EventRow.seq > last_seq)
                        .order_by(EventRow.seq)
                        .limit(batch_size)
                    ).scalars()
                )
            if not rows:
                return ChainVerification(
                    True, checked, None, f"{checked} events verified", prev_hash
                )
            for row in rows:
                expected = compute_hash(
                    prev_hash=prev_hash,
                    event_id=row.event_id,
                    ts=row.ts,
                    mode=row.mode,
                    event_type=row.event_type,
                    phase=row.phase,
                    intent_id=row.intent_id,
                    entity_type=row.entity_type,
                    entity_id=row.entity_id,
                    strategy_id=row.strategy_id,
                    payload_text=row.payload,
                    account_id=row.account_id,
                    basket_id=row.basket_id,
                )
                if (
                    row.prev_hash != prev_hash
                    or row.hash != expected
                    or row.mode != self.mode.value
                ):
                    return ChainVerification(
                        False, checked, row.seq, f"hash chain broken at event seq {row.seq}"
                    )
                prev_hash = row.hash
                last_seq = row.seq
                checked += 1

    def health(self) -> JournalHealth:
        """Write and read back a heartbeat; used by the preflight (DB and journal writable)."""
        try:
            stamp = self.clock.now().isoformat()
            with self.transaction() as tx:
                row = tx.session.get(MetaRow, "heartbeat")
                if row is None:
                    tx.session.add(MetaRow(key="heartbeat", value=stamp))
                else:
                    row.value = stamp
                tx.session.flush()
            return JournalHealth(True, "journal writable", self.count_events())
        except Exception as exc:
            return JournalHealth(False, f"journal not writable: {exc}")

    def database_file(self) -> Path | None:
        """Path of the SQLite file, if this journal uses one."""
        database = self._engine.url.database
        return Path(database) if self._engine.dialect.name == "sqlite" and database else None

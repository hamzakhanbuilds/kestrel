"""Write-ahead helper (SPEC §9.1, §9.2; bug classes #2, #10, #11).

The rule: **persist the intent, then perform the side effect, then persist the outcome.**
If the process dies between the first and last step, the intent is still in the journal, and
startup recovery (Task 3) finds it with :meth:`WriteAhead.unresolved` and resolves it by asking
the counterparty (for orders: ``order_status(client_order_id)``) - never by blindly retrying.

Typical use::

    wa = WriteAhead(journal)
    ack = wa.run(
        EventType.ORDER_SUBMIT,
        {"client_order_id": cid, ...},
        lambda: adapter.place_order(request),
        entity_type="order", entity_id=cid,
        order_before=order_submitting,          # persisted atomically with the intent
        ambiguous=(TimeoutError, ConnectionError),
    )
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, TypeVar

import sqlalchemy as sa

from bot.core.ids import new_ulid
from bot.core.journal.events import EventType, NewEvent, Phase, StoredEvent
from bot.core.journal.journal import Journal, stored_event_from_row
from bot.core.journal.models import EventRow
from bot.core.orders import Order

__all__ = ["Intent", "WriteAhead"]

T = TypeVar("T")


@dataclass(frozen=True)
class Intent:
    """Handle for a persisted-but-unfinished side effect."""

    intent_id: str
    event: StoredEvent


class WriteAhead:
    def __init__(self, journal: Journal) -> None:
        self._journal = journal

    # ------------------------------------------------------------------ low level
    def begin(
        self,
        event_type: EventType,
        payload: dict[str, Any],
        *,
        entity_type: str | None = None,
        entity_id: str | None = None,
        strategy_id: str | None = None,
        order: Order | None = None,
    ) -> Intent:
        """Durably record the intent (and optionally the order row) *before* acting."""
        intent_id = new_ulid()
        with self._journal.transaction() as tx:
            if order is not None:
                tx.upsert_order(order)
            stored = tx.append(
                NewEvent(
                    event_type=event_type,
                    payload=payload,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    strategy_id=strategy_id,
                    phase=Phase.INTENT,
                    intent_id=intent_id,
                )
            )
        return Intent(intent_id, stored)

    def _close(
        self,
        intent: Intent,
        phase: Phase,
        payload: dict[str, Any],
        order: Order | None,
    ) -> StoredEvent:
        with self._journal.transaction() as tx:
            if order is not None:
                tx.upsert_order(order)
            return tx.append(
                NewEvent(
                    event_type=intent.event.event_type,
                    payload=payload,
                    entity_type=intent.event.entity_type,
                    entity_id=intent.event.entity_id,
                    strategy_id=intent.event.strategy_id,
                    phase=phase,
                    intent_id=intent.intent_id,
                )
            )

    def complete(
        self, intent: Intent, payload: dict[str, Any] | None = None, *, order: Order | None = None
    ) -> StoredEvent:
        return self._close(intent, Phase.DONE, payload or {}, order)

    def fail(
        self, intent: Intent, error: str | BaseException, *, order: Order | None = None
    ) -> StoredEvent:
        """The side effect definitely did not happen."""
        return self._close(intent, Phase.FAILED, {"error": str(error)}, order)

    def mark_unknown(
        self, intent: Intent, error: str | BaseException, *, order: Order | None = None
    ) -> StoredEvent:
        """Outcome ambiguous (timeout/disconnect).  The intent stays *unresolved*."""
        return self._close(intent, Phase.UNKNOWN, {"error": str(error)}, order)

    # ------------------------------------------------------------------ high level
    def run(
        self,
        event_type: EventType,
        payload: dict[str, Any],
        action: Callable[[], T],
        *,
        entity_type: str | None = None,
        entity_id: str | None = None,
        strategy_id: str | None = None,
        order_before: Order | None = None,
        outcome: Callable[[T], dict[str, Any]] | None = None,
        order_after: Callable[[T], Order | None] | None = None,
        ambiguous: tuple[type[BaseException], ...] = (),
    ) -> T:
        """persist intent -> ``action()`` -> persist outcome.  Exceptions are re-raised.

        Exceptions in ``ambiguous`` leave the intent unresolved (recovery must query the
        counterparty); any other exception records a definite failure.
        """
        intent = self.begin(
            event_type,
            payload,
            entity_type=entity_type,
            entity_id=entity_id,
            strategy_id=strategy_id,
            order=order_before,
        )
        try:
            result = action()
        except ambiguous as exc:
            self.mark_unknown(intent, exc)
            raise
        except BaseException as exc:
            self.fail(intent, exc)
            raise
        self.complete(
            intent,
            outcome(result) if outcome else {},
            order=order_after(result) if order_after else None,
        )
        return result

    async def arun(
        self,
        event_type: EventType,
        payload: dict[str, Any],
        action: Callable[[], Awaitable[T]],
        *,
        entity_type: str | None = None,
        entity_id: str | None = None,
        strategy_id: str | None = None,
        order_before: Order | None = None,
        outcome: Callable[[T], dict[str, Any]] | None = None,
        order_after: Callable[[T], Order | None] | None = None,
        ambiguous: tuple[type[BaseException], ...] = (),
    ) -> T:
        """Async variant: journal writes run in a worker thread so the event loop never blocks."""
        intent = await asyncio.to_thread(
            self.begin,
            event_type,
            payload,
            entity_type=entity_type,
            entity_id=entity_id,
            strategy_id=strategy_id,
            order=order_before,
        )
        try:
            result = await action()
        except ambiguous as exc:
            await asyncio.to_thread(self.mark_unknown, intent, exc)
            raise
        except BaseException as exc:
            await asyncio.to_thread(self.fail, intent, exc)
            raise
        await asyncio.to_thread(
            self.complete,
            intent,
            outcome(result) if outcome else {},
            order=order_after(result) if order_after else None,
        )
        return result

    # ------------------------------------------------------------------ recovery
    def unresolved(self, event_type: EventType | None = None) -> list[StoredEvent]:
        """Intents that were persisted but never closed with DONE or FAILED.

        After a crash these are the side effects whose outcome is unknown.  Returned oldest first.
        """
        closing = [p.value for p in Phase if p.closes_intent]
        closed = (
            sa.select(EventRow.intent_id)
            .where(EventRow.intent_id.is_not(None), EventRow.phase.in_(closing))
            .scalar_subquery()
        )
        query = (
            sa.select(EventRow)
            .where(EventRow.phase == Phase.INTENT.value, EventRow.intent_id.not_in(closed))
            .order_by(EventRow.seq)
        )
        if event_type is not None:
            query = query.where(EventRow.event_type == event_type.value)
        with self._journal.transaction() as tx:
            return [stored_event_from_row(r) for r in tx.session.execute(query).scalars()]

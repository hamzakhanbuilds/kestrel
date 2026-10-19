"""The audit trail as CSV and JSON (TASK 5 Part A: orders, modifications, cancels, risk decisions, AI verdicts, parameter versions).

Every row is one journal event with its sequence number, UTC time, type, entity, strategy, phase and its position in the hash
chain, so an export can be checked against the journal and any gap or edit shows up.  Free text and credential-looking strings are
redacted on the way out.  The journal itself is append-only and nothing here deletes from it.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from bot.core.dataio import dump_json
from bot.core.journal import EventType, Journal
from bot.core.journal.events import StoredEvent
from bot.core.secrets import redact_secret_patterns

__all__ = ["AUDIT_EVENT_TYPES", "AuditExporter"]

AUDIT_EVENT_TYPES: tuple[EventType, ...] = (
    EventType.ORDER_SUBMIT,  # includes the compliance tags (Algo-ID) of the order
    EventType.ORDER_TRANSITION,  # acknowledgements, partial fills, modifications, expiries, rejections
    EventType.ORDER_CANCEL,
    EventType.FILL,
    EventType.RISK_DECISION,
    EventType.AI_VERDICT,
    EventType.PARAMETER_CHANGE,
    EventType.CONFIG_CHANGE,  # limit changes, mode switches, wizard steps, risk acknowledgments
    EventType.KILL_SWITCH,
    EventType.BREAKER,
    EventType.RECONCILIATION,
    EventType.CORPORATE_ACTION,
)
VERSION_PREFIXES = (
    "learning.version",
    "learning.candidate",
    "learning.versions",
)  # parameter versions are state changes
COLUMNS = (
    "seq",
    "timestamp_utc",
    "event_type",
    "entity_type",
    "entity_id",
    "strategy_id",
    "account_id",  # Task 9: the account each row belongs to ("" for events before accounts were recorded)
    "basket_id",
    "phase",
    "hash",
    "payload",
)


def _payload_account(payload: dict[str, Any]) -> str:
    """The account an older event recorded in its own data, when the journal column is empty."""
    for key in ("account_id", "adapter"):
        if isinstance(payload.get(key), str):
            return str(payload[key])
    return ""


class AuditExporter:
    def __init__(self, journal: Journal, *, page: int = 1000) -> None:
        self.journal, self._page = journal, page

    def events(
        self, since: datetime | None = None, until: datetime | None = None
    ) -> Iterator[StoredEvent]:
        """Audit-relevant events in order (``since`` inclusive, ``until`` exclusive)."""
        wanted = {*AUDIT_EVENT_TYPES, EventType.STATE_CHANGE}
        cursor = 0
        while True:
            batch = self.journal.events(since_seq=cursor, limit=self._page)
            if not batch:
                return
            cursor = batch[-1].seq
            for event in batch:
                if event.event_type not in wanted:
                    continue
                if event.event_type is EventType.STATE_CHANGE and not str(
                    event.entity_id or ""
                ).startswith(VERSION_PREFIXES):
                    continue
                if (since is not None and event.ts < since) or (
                    until is not None and event.ts >= until
                ):
                    continue
                yield event

    @staticmethod
    def _row(event: StoredEvent) -> dict[str, Any]:
        payload = json.loads(redact_secret_patterns(dump_json(event.payload)))
        return {
            "seq": event.seq,
            "timestamp_utc": event.ts.isoformat(),
            "event_type": event.event_type.value,
            "entity_type": event.entity_type or "",
            "entity_id": event.entity_id or "",
            "strategy_id": event.strategy_id or "",
            "account_id": event.account_id or _payload_account(event.payload),
            "basket_id": event.basket_id or "",
            "phase": event.phase.value if event.phase else "",
            "hash": event.hash,
            "payload": payload,
        }

    def csv(self, since: datetime | None = None, until: datetime | None = None) -> bytes:
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=COLUMNS, lineterminator="\n")
        writer.writeheader()
        for event in self.events(since, until):
            row = self._row(event)
            row["payload"] = dump_json(row["payload"])
            writer.writerow(row)
        return out.getvalue().encode("utf-8")

    def json(self, since: datetime | None = None, until: datetime | None = None) -> bytes:
        rows = [self._row(e) for e in self.events(since, until)]
        verification = self.journal.verify_chain()
        document = {
            "journal_mode": self.journal.mode.value,
            "events": rows,
            "chain_verified": bool(verification.ok),
            "note": "the hash chain covers every journal event, including those not exported here",
        }
        return dump_json(document).encode("utf-8")

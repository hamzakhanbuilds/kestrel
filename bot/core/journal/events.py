"""Journal event types and the tamper-evident hash chain.

Every signal, risk decision, order transition, fill, AI verdict, parameter change and config
change is one ``events`` row.  Each row's hash covers the previous row's hash, so editing or
deleting history breaks verification from that point on.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from bot.core.dataio import dump_json
from bot.core.enums import Mode
from bot.core.ids import new_ulid
from bot.core.types import UtcDatetime

__all__ = ["EventType", "NewEvent", "Phase", "StoredEvent", "compute_hash"]


class EventType(StrEnum):
    SIGNAL = "signal"
    RISK_DECISION = "risk_decision"
    ORDER_TRANSITION = "order_transition"
    ORDER_SUBMIT = "order_submit"
    ORDER_CANCEL = "order_cancel"
    FILL = "fill"
    POSITION_SNAPSHOT = "position_snapshot"
    RECONCILIATION = "reconciliation"
    AI_VERDICT = "ai_verdict"
    PARAMETER_CHANGE = "parameter_change"
    CONFIG_CHANGE = "config_change"
    KILL_SWITCH = "kill_switch"
    BREAKER = "breaker"
    STATE_CHANGE = "state_change"
    ALERT = "alert"
    PREFLIGHT = "preflight"
    CORPORATE_ACTION = "corporate_action"
    SYSTEM = "system"


class Phase(StrEnum):
    """Write-ahead phases: an INTENT is persisted before the side effect it describes."""

    INTENT = "intent"
    DONE = "done"
    FAILED = "failed"  # the side effect definitely did not happen
    UNKNOWN = "unknown"  # ambiguous (timeout/disconnect); resolve by querying the counterparty

    @property
    def closes_intent(self) -> bool:
        return self in (Phase.DONE, Phase.FAILED)


class NewEvent(BaseModel):
    """An event to be appended.  ``ts`` defaults to the journal's clock."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    event_type: EventType
    payload: dict[str, Any] = Field(default_factory=dict)
    entity_type: str | None = None
    entity_id: str | None = None
    strategy_id: str | None = None
    account_id: str | None = None  # the account this happened on (Task 9)
    basket_id: str | None = None  # the multi-account trade it was part of
    phase: Phase | None = None
    intent_id: str | None = None
    ts: UtcDatetime | None = None
    event_id: str = Field(default_factory=new_ulid)


class StoredEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int
    event_id: str
    ts: UtcDatetime
    mode: Mode
    event_type: EventType
    phase: Phase | None
    intent_id: str | None
    entity_type: str | None
    entity_id: str | None
    strategy_id: str | None
    account_id: str | None = None
    basket_id: str | None = None
    payload: dict[str, Any]
    prev_hash: str
    hash: str


def compute_hash(
    *,
    prev_hash: str,
    event_id: str,
    ts: datetime,
    mode: str,
    event_type: str,
    phase: str | None,
    intent_id: str | None,
    entity_type: str | None,
    entity_id: str | None,
    strategy_id: str | None,
    payload_text: str,
    account_id: str | None = None,
    basket_id: str | None = None,
) -> str:
    """SHA-256 over the previous hash and the canonical form of this event."""
    fields: dict[str, Any] = {
        "event_id": event_id,
        "ts": ts.isoformat(),
        "mode": mode,
        "event_type": event_type,
        "phase": phase,
        "intent_id": intent_id,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "strategy_id": strategy_id,
        "payload": payload_text,
    }
    # an event with no account hashes exactly as before accounts existed, so old chains still verify
    if account_id is not None:
        fields["account_id"] = account_id
    if basket_id is not None:
        fields["basket_id"] = basket_id
    canonical = dump_json(fields)
    return hashlib.sha256(f"{prev_hash}|{canonical}".encode()).hexdigest()

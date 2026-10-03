"""Journal database: append-only hash-chained events plus normalised orders/fills/trades."""

from bot.core.journal.engine import (
    JournalError,
    ModeMismatchError,
    create_journal_engine,
    ensure_mode,
    migrate,
)
from bot.core.journal.events import EventType, NewEvent, Phase, StoredEvent
from bot.core.journal.journal import ChainVerification, Journal, JournalHealth, JournalTx
from bot.core.journal.records import PositionSnapshotEntry, TradeRecord
from bot.core.journal.writeahead import Intent, WriteAhead

__all__ = [
    "ChainVerification",
    "EventType",
    "Intent",
    "Journal",
    "JournalError",
    "JournalHealth",
    "JournalTx",
    "ModeMismatchError",
    "NewEvent",
    "Phase",
    "PositionSnapshotEntry",
    "StoredEvent",
    "TradeRecord",
    "WriteAhead",
    "create_journal_engine",
    "ensure_mode",
    "migrate",
]

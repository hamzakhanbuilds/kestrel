"""Data-retention checks (TASK 5 Part A).

India's retail algo framework expects audit logs to be kept for five years, so ``retention.audit_retention_days`` defaults to 1825
and this module refuses a configuration that lowers it for an Indian customer (``jurisdiction: IN``, or an Indian broker).  The
journal is append-only: nothing in the product deletes events, and :func:`check_retention` also verifies the hash chain so a
tampered or truncated audit trail is noticed.  Log *files* rotate on their own schedule (``logging.retention_days``); they are
operational logs, not the audit record.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from bot.core.config import AppConfig
from bot.core.journal import Journal

__all__ = ["INDIA_MINIMUM_DAYS", "RetentionReport", "check_retention"]

INDIA_MINIMUM_DAYS = 1825
INDIA_ADAPTERS = frozenset({"zerodha", "upstox", "angelone", "fyers", "dhan", "breeze", "kotakneo"})


@dataclass
class RetentionReport:
    ok: bool = True
    problems: list[str] = field(default_factory=list)
    oldest_event: datetime | None = None
    events: int = 0
    retained_until: datetime | None = None  # the audit trail must not be removed before this date

    def fail(self, message: str) -> None:
        self.ok = False
        self.problems.append(message)


def check_retention(config: AppConfig, journal: Journal, now: datetime) -> RetentionReport:
    report = RetentionReport()
    days = config.retention.audit_retention_days
    indian = (config.jurisdiction == "IN") or any(
        b.adapter in INDIA_ADAPTERS for b in config.brokers
    )
    if indian and days < INDIA_MINIMUM_DAYS:
        report.fail(
            f"audit retention is {days} days; India requires at least {INDIA_MINIMUM_DAYS} (5 years): raise retention.audit_retention_days"
        )
    first = journal.events(limit=1)
    report.events = journal.count_events()
    if first:
        report.oldest_event = first[0].ts
    report.retained_until = now + timedelta(days=days)
    chain = journal.verify_chain()
    if not chain.ok:
        report.fail(
            f"the audit trail's hash chain is broken at event {chain.first_bad_seq}: it has been edited or truncated"
        )
    return report

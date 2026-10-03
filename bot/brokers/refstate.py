"""A write-ahead record of order sends for brokers whose APIs have no client order reference.

Kotak Neo and Schwab cannot answer "do you have the order I sent with this reference?".
The adapter therefore records every attempted send *before* the request leaves, adds the
broker's order number once it is acknowledged, and later resolves a send whose
acknowledgement was lost by matching the broker's order list on instrument, side,
quantity, type, price and time.  The file is rewritten atomically (temp file + rename).
Keep it on durable storage: without it, orders placed earlier appear without a client
reference after a restart.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path

from bot.core.dataio import dump_json, parse_json

__all__ = ["RefState", "SentOrder"]


@dataclass
class SentOrder:
    instrument: str  # adapter-specific identity of the instrument (e.g. "nse_cm|TCS-EQ", "AAPL")
    side: str
    quantity: str
    order_type: str
    price: str
    sent_at: str
    order_no: str | None = None

    @property
    def sent_time(self) -> datetime:
        return datetime.fromisoformat(self.sent_at)


class RefState:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.entries: dict[str, SentOrder] = {}
        if path.exists():
            raw = parse_json(path.read_text())
            self.entries = {k: SentOrder(**v) for k, v in raw.items()}

    def save(self) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(dump_json({k: asdict(v) for k, v in self.entries.items()}))
        os.replace(tmp, self.path)

    def prune(self, now: datetime, keep: timedelta = timedelta(days=3)) -> None:
        self.entries = {k: v for k, v in self.entries.items() if v.sent_time > now - keep}

    def record(self, ref: str, sent: SentOrder) -> None:
        """Write-ahead: persist the attempt before the request is sent."""
        self.entries[ref] = sent
        self.save()

    def forget(self, ref: str) -> None:
        self.entries.pop(ref, None)
        self.save()

    def bind(self, ref: str, order_no: str) -> None:
        self.entries[ref].order_no = order_no
        self.save()

    def ref_for(self, order_no: str) -> str | None:
        return next((r for r, s in self.entries.items() if s.order_no == order_no), None)

    def claimed(self) -> set[str]:
        return {s.order_no for s in self.entries.values() if s.order_no}

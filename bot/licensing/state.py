"""Local license state: the latest time ever seen, to detect a clock set back to extend an expired license."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

from bot.core.dataio import dump_json, parse_json

__all__ = ["LicenseState"]


class LicenseState:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.last_seen: datetime | None = None
        if path.exists():
            try:
                self.last_seen = datetime.fromisoformat(
                    str(parse_json(path.read_text())["last_seen"])
                )
            except (ValueError, KeyError, TypeError):
                self.last_seen = (
                    None  # a damaged state file is treated as "never seen", not as an error
                )

    def record(self, now: datetime) -> None:
        """Remember the latest time seen (never moves backwards)."""
        now = now.astimezone(UTC)
        if self.last_seen is not None and now <= self.last_seen:
            return
        self.last_seen = now
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(dump_json({"last_seen": now.isoformat()}))
        os.replace(tmp, self.path)

"""The desk's feed on disk: each look, veto and trade, so a restart doesn't lose what the AI did.

One JSON line per entry, readable by the owner only.  It is a record to read, not state: nothing
trades from it, and a disk that cannot be read or written never stops the desk.
"""

from __future__ import annotations

import json
import os
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any


class FeedStore:
    def __init__(self, path: Path | None, *, keep: int = 200) -> None:
        self.path, self.keep = path, keep

    def load(self) -> list[dict[str, Any]]:
        """The last ``keep`` entries, oldest first.  Older and damaged lines are dropped."""
        if self.path is None:
            return []
        try:
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        items: list[dict[str, Any]] = []
        for line in lines:
            with suppress(ValueError, KeyError, TypeError):
                item = json.loads(line)
                item["at"] = datetime.fromisoformat(item["at"])
                items.append(item)
        items = items[-self.keep :]
        if len(items) < len(lines):
            self._rewrite(items)
        return items

    def add(self, item: dict[str, Any]) -> None:
        if self.path is None:
            return
        with suppress(OSError):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._write(self.path, os.O_APPEND, [item])

    def _rewrite(self, items: list[dict[str, Any]]) -> None:
        assert self.path is not None
        temporary = self.path.with_name(self.path.name + ".new")
        with suppress(OSError):
            self._write(temporary, os.O_TRUNC, items)
            temporary.replace(self.path)

    @staticmethod
    def _write(path: Path, mode: int, items: list[dict[str, Any]]) -> None:
        def plain(value: Any) -> str:
            return value.isoformat() if isinstance(value, datetime) else str(value)

        handle = os.open(path, os.O_WRONLY | os.O_CREAT | mode, 0o600)
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.writelines(json.dumps(item, default=plain) + "\n" for item in items)

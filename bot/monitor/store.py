"""The monitor's database.  Its columns are the fields of ``bot.sharing.wire`` plus a name Hamza chose; there is nowhere to put
anything else.  Tokens are kept as hashes only."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import secrets
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bot.sharing.wire import ShareBatch

__all__ = ["TRADE_COLUMNS", "MonitorStore"]

TRADE_COLUMNS = (
    "ref", "symbol", "side", "quantity", "entry_price", "exit_price",
    "pnl", "costs", "currency", "opened_at", "closed_at",
)  # fmt: skip
MAX_TRADES_PER_TESTER = 100_000
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,31}$")

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS testers (
    name TEXT PRIMARY KEY, token_hash TEXT UNIQUE, created_at TEXT NOT NULL, last_seen_at TEXT
);
CREATE TABLE IF NOT EXISTS trades (
    tester TEXT NOT NULL, mode TEXT NOT NULL, {", ".join(f"{c} TEXT NOT NULL" for c in TRADE_COLUMNS)},
    PRIMARY KEY (tester, mode, ref)
);
"""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> str:
    return datetime.now(UTC).isoformat()


class MonitorStore:
    def __init__(self, data_dir: Path | str) -> None:
        self.path = Path(data_dir) / "monitor.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))
        with self._db() as db:
            db.executescript(_SCHEMA)

    @contextlib.contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    # ------------------------------------------------------------------ testers
    def invite(self, name: str) -> str:
        """Add a tester (or give an existing one a new token, which ends the old one) and return the token."""
        if not _NAME.match(name):
            raise ValueError("use 1-32 letters, digits, spaces, dots, dashes or underscores")
        token = secrets.token_urlsafe(32)
        with self._db() as db:
            db.execute(
                "INSERT INTO testers (name, token_hash, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET token_hash = excluded.token_hash",
                (name, _hash(token), _now()),
            )
        return token

    def revoke(self, name: str) -> bool:
        with self._db() as db:
            return (
                db.execute("UPDATE testers SET token_hash = NULL WHERE name = ?", (name,)).rowcount
                > 0
            )

    def remove(self, name: str) -> bool:
        """Delete a tester and every trade they shared."""
        with self._db() as db:
            db.execute("DELETE FROM trades WHERE tester = ?", (name,))
            return db.execute("DELETE FROM testers WHERE name = ?", (name,)).rowcount > 0

    def tester_for(self, token: str) -> str | None:
        with self._db() as db:
            row = db.execute(
                "SELECT name FROM testers WHERE token_hash = ?", (_hash(token),)
            ).fetchone()
        return str(row["name"]) if row else None

    def testers(self) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute(
                "SELECT name, token_hash IS NOT NULL AS active, last_seen_at FROM testers ORDER BY name"
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ trades
    def save(self, tester: str, batch: ShareBatch) -> None:
        columns = ", ".join(("tester", "mode", *TRADE_COLUMNS))
        marks = ", ".join("?" * (len(TRADE_COLUMNS) + 2))
        rows = [(tester, batch.mode, *(getattr(t, c) for c in TRADE_COLUMNS)) for t in batch.trades]
        with self._db() as db:
            db.executemany(f"INSERT OR REPLACE INTO trades ({columns}) VALUES ({marks})", rows)  # noqa: S608 - fixed column names
            count = db.execute(
                "SELECT COUNT(*) FROM trades WHERE tester = ?", (tester,)
            ).fetchone()[0]
            if count > MAX_TRADES_PER_TESTER:
                raise OverflowError("this tester has reached the stored-trade limit")
            db.execute("UPDATE testers SET last_seen_at = ? WHERE name = ?", (_now(), tester))

    def trades(self) -> list[dict[str, Any]]:
        """Every shared trade, newest close first."""
        with self._db() as db:
            rows = db.execute("SELECT * FROM trades ORDER BY closed_at DESC, ref").fetchall()
        return [dict(r) for r in rows]

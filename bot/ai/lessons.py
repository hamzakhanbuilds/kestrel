"""Reflection memory: structured lessons with full-text retrieval (SQLite FTS5).

Lessons are written by the model, so when they are shown to a model again they are wrapped as
untrusted data.  Retrieval ranks by BM25 over the lesson text and tags, restricted to the same
strategy (and market/regime when given); with no match it falls back to the most recent lessons
for the strategy.  An optional vector index is not implemented (documented in docs/ai.md).
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from bot.core.private import ensure_private_file

__all__ = ["Lesson", "LessonStore"]

_TOKEN = re.compile(r"[A-Za-z0-9_]{3,}")


@dataclass(frozen=True)
class Lesson:
    lesson_id: int
    created_at: datetime
    kind: str  # trade | daily | monthly
    strategy_id: str
    market: str
    regime: str
    trade_id: str | None
    assessment: str
    text: str
    tags: tuple[str, ...]


class LessonStore:
    def __init__(self, path: Path | str = ":memory:") -> None:
        if path != ":memory:":
            ensure_private_file(path)  # trade notes are the owner's: mode 0600
        self._db = sqlite3.connect(str(path))
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("CREATE VIRTUAL TABLE temp._probe USING fts5(x)")
            self._db.execute("DROP TABLE temp._probe")
        except sqlite3.OperationalError as exc:  # pragma: no cover - depends on the SQLite build
            raise RuntimeError("this SQLite build has no FTS5; lessons need it") from exc
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS lessons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL, kind TEXT NOT NULL, strategy_id TEXT NOT NULL,
                market TEXT NOT NULL, regime TEXT NOT NULL, trade_id TEXT,
                assessment TEXT NOT NULL, text TEXT NOT NULL, tags TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS lessons_trade ON lessons(trade_id, kind)
                WHERE trade_id IS NOT NULL;
            CREATE VIRTUAL TABLE IF NOT EXISTS lessons_fts USING fts5(
                text, tags, content='lessons', content_rowid='id'
            );
            CREATE TRIGGER IF NOT EXISTS lessons_ai AFTER INSERT ON lessons BEGIN
                INSERT INTO lessons_fts(rowid, text, tags) VALUES (new.id, new.text, new.tags);
            END;
            """
        )

    def close(self) -> None:
        self._db.close()

    def add(
        self,
        *,
        created_at: datetime,
        kind: str,
        strategy_id: str,
        market: str,
        regime: str,
        text: str,
        assessment: str = "",
        tags: Iterable[str] = (),
        trade_id: str | None = None,
    ) -> int | None:
        """Store a lesson; ``None`` if a lesson for that trade already exists (idempotent)."""
        try:
            cur = self._db.execute(
                "INSERT INTO lessons(created_at, kind, strategy_id, market, regime, trade_id,"
                " assessment, text, tags) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    created_at.astimezone(UTC).isoformat(),
                    kind,
                    strategy_id,
                    market,
                    regime,
                    trade_id,
                    assessment,
                    text,
                    " ".join(sorted(set(tags))),
                ),
            )
        except sqlite3.IntegrityError:
            return None
        self._db.commit()
        return int(cur.lastrowid or 0)

    @staticmethod
    def _match(terms: Iterable[str]) -> str:
        words = sorted({t.lower() for term in terms for t in _TOKEN.findall(term)})
        return " OR ".join(f'"{w}"' for w in words[:24])  # quoted: no FTS operators can sneak in

    def search(
        self,
        query_terms: Sequence[str],
        *,
        strategy_id: str,
        market: str | None = None,
        regime: str | None = None,
        k: int = 8,
    ) -> list[Lesson]:
        if k <= 0:
            return []
        match = self._match(query_terms)
        rows: list[sqlite3.Row] = []
        if match:
            rows = self._db.execute(
                "SELECT l.* FROM lessons_fts f JOIN lessons l ON l.id = f.rowid "
                "WHERE lessons_fts MATCH ? AND l.strategy_id = ? "
                "AND (? IS NULL OR l.market IN (?, 'all')) "
                "ORDER BY (CASE WHEN l.regime = ? THEN 0 ELSE 1 END), bm25(lessons_fts) LIMIT ?",
                (match, strategy_id, market, market, regime or "", k),
            ).fetchall()
        if len(rows) < k:
            have = {r["id"] for r in rows}
            recent = self._db.execute(
                "SELECT * FROM lessons WHERE strategy_id = ? "
                "AND (? IS NULL OR market IN (?, 'all')) ORDER BY id DESC LIMIT ?",
                (strategy_id, market, market, k * 2),
            ).fetchall()
            rows += [r for r in recent if r["id"] not in have][: k - len(rows)]
        return [self._lesson(r) for r in rows[:k]]

    def count(self) -> int:
        return int(self._db.execute("SELECT COUNT(*) FROM lessons").fetchone()[0])

    def all_since(self, since: datetime, *, strategy_id: str | None = None) -> list[Lesson]:
        rows = self._db.execute(
            "SELECT * FROM lessons WHERE created_at >= ? "
            "AND (? IS NULL OR strategy_id = ?) ORDER BY id",
            (since.astimezone(UTC).isoformat(), strategy_id, strategy_id),
        ).fetchall()
        return [self._lesson(r) for r in rows]

    @staticmethod
    def _lesson(r: sqlite3.Row) -> Lesson:
        return Lesson(
            int(r["id"]),
            datetime.fromisoformat(r["created_at"]),
            r["kind"],
            r["strategy_id"],
            r["market"],
            r["regime"],
            r["trade_id"],
            r["assessment"],
            r["text"],
            tuple(r["tags"].split()),
        )

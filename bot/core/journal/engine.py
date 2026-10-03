"""Engine creation, schema migration and mode pinning for the journal.

* SQLite runs in WAL mode with ``synchronous=FULL`` (fsync on commit) and ``BEGIN IMMEDIATE``
  transactions so writers serialise cleanly and a commit is durable before the caller proceeds.
* Each database is pinned to one operating mode in the ``meta`` table.  Opening a paper
  database in live mode (or the reverse) fails loudly (bug class #28).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.pool import StaticPool

from bot.core.enums import Mode
from bot.core.journal.models import MetaRow
from bot.core.private import ensure_private_file

__all__ = [
    "JournalError",
    "ModeMismatchError",
    "create_journal_engine",
    "ensure_mode",
    "migrate",
]

_MIGRATIONS_DIR = Path(__file__).parent / "migrations"


class JournalError(RuntimeError):
    """A journal operation failed or an invariant was violated."""


class ModeMismatchError(JournalError):
    """The database (or a record) belongs to a different operating mode."""


def create_journal_engine(url: str, *, synchronous: str = "FULL") -> Engine:
    """Create an engine with durable, serialised-writer settings for SQLite."""
    kwargs: dict[str, Any] = {}
    is_sqlite = url.startswith("sqlite")
    if is_sqlite and (":memory:" in url or url in ("sqlite://", "sqlite:///")):
        kwargs["poolclass"] = StaticPool
        kwargs["connect_args"] = {"check_same_thread": False}
    if is_sqlite:
        database = sa.engine.make_url(url).database
        if database and database != ":memory:":
            ensure_private_file(
                database
            )  # the journal is the owner's: mode 0600 from the first byte
    engine = sa.create_engine(url, **kwargs)
    if is_sqlite:
        _configure_sqlite(engine, synchronous)
    return engine


def _configure_sqlite(engine: Engine, synchronous: str) -> None:
    if synchronous not in ("FULL", "NORMAL"):
        raise ValueError("synchronous must be FULL or NORMAL")

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection: Any, _record: Any) -> None:
        dbapi_connection.isolation_level = None  # we issue BEGIN ourselves (below)
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute(f"PRAGMA synchronous={synchronous}")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=10000")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _on_begin(connection: Connection) -> None:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def migrate(engine: Engine, revision: str = "head") -> None:
    """Apply Alembic migrations (packaged with the application) up to ``revision``."""
    config = AlembicConfig()
    config.set_main_option("script_location", str(_MIGRATIONS_DIR))
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, revision)


def ensure_mode(engine: Engine, mode: Mode) -> None:
    """Pin the database to ``mode`` on first use; refuse to open it under another mode."""
    with engine.begin() as connection:
        row = connection.execute(sa.select(MetaRow.value).where(MetaRow.key == "mode")).scalar()
        if row is None:
            connection.execute(sa.insert(MetaRow).values(key="mode", value=mode.value))
        elif row != mode.value:
            raise ModeMismatchError(
                f"this database belongs to mode '{row}' but was opened as '{mode.value}'. "
                "Paper and live state must never share a database."
            )

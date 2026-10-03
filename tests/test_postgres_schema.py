"""PostgreSQL support without a server: the whole schema must compile for the PostgreSQL dialect and the append-only guard must exist for it.

Running the migrations against a live PostgreSQL is a manual step (HANDOFF: it needs a server); this catches dialect-specific breakage
(column types, defaults, an unsupported construct) on every test run.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from bot.core.journal.models import Base

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("table", sorted(Base.metadata.tables))
def test_every_table_compiles_for_postgresql(table: str) -> None:
    ddl = str(CreateTable(Base.metadata.tables[table]).compile(dialect=postgresql.dialect()))
    assert ddl.strip().startswith("CREATE TABLE")
    for index in Base.metadata.tables[table].indexes:
        assert "CREATE" in str(CreateIndex(index).compile(dialect=postgresql.dialect()))


def test_money_and_time_columns_keep_their_exact_types_on_postgresql() -> None:
    events = str(CreateTable(Base.metadata.tables["events"]).compile(dialect=postgresql.dialect()))
    assert "TIMESTAMP WITH TIME ZONE" in events  # UTC instants, never naive
    trades = str(CreateTable(Base.metadata.tables["trades"]).compile(dialect=postgresql.dialect()))
    assert (
        "FLOAT" not in trades.upper()
        and "DOUBLE" not in trades.upper()
        and "REAL" not in trades.upper()
    )  # exact text decimals


def test_the_append_only_guard_has_a_postgresql_form() -> None:
    text = (ROOT / "bot/core/journal/migrations/versions/0001_initial.py").read_text()
    assert (
        'dialect == "postgresql"' in text
        and "events_no_change" in text
        and "BEFORE UPDATE OR DELETE" in text
    )

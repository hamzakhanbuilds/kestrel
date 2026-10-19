"""Accounts in the journal (Task 9): events, orders and trades record the account and basket; old chains still verify; the migration
attributes old rows only when that is certain."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import sqlalchemy as sa

from bot.core.journal import Journal
from bot.core.journal.engine import migrate
from bot.core.journal.events import EventType, NewEvent, compute_hash

NOW = datetime(2026, 10, 19, 9, 0, tzinfo=UTC)


def test_an_event_without_an_account_hashes_exactly_as_before_accounts_existed() -> None:
    import hashlib

    from bot.core.dataio import dump_json

    args = dict(
        prev_hash="0" * 64, event_id="E1", ts=NOW, mode="live", event_type="system", phase=None,
        intent_id=None, entity_type=None, entity_id=None, strategy_id=None, payload_text="{}",
    )  # fmt: skip
    legacy = hashlib.sha256(
        f"{'0' * 64}|{dump_json({'event_id': 'E1', 'ts': NOW.isoformat(), 'mode': 'live', 'event_type': 'system', 'phase': None, 'intent_id': None, 'entity_type': None, 'entity_id': None, 'strategy_id': None, 'payload': '{}'})}".encode()
    ).hexdigest()
    assert compute_hash(**args) == legacy
    assert compute_hash(**args, account_id="main") != legacy
    assert compute_hash(**args, account_id="main") != compute_hash(**args, account_id="other")


def test_events_record_their_account_and_basket_and_the_chain_verifies(
    paper_journal: Journal,
) -> None:
    journal = paper_journal
    journal.append(NewEvent(event_type=EventType.SYSTEM, payload={"n": 1}))
    stored = journal.append(
        NewEvent(
            event_type=EventType.SYSTEM, payload={"n": 2}, account_id="alpaca-a", basket_id="B1"
        )
    )
    assert stored.account_id == "alpaca-a" and stored.basket_id == "B1"
    assert journal.verify_chain().ok
    with journal.transaction() as tx:
        from bot.core.journal.models import EventRow

        tx.session.execute(
            sa.text("DROP TRIGGER events_no_update")
        )  # what a tamperer would have to do first
        tx.session.execute(
            sa.update(EventRow).where(EventRow.seq == stored.seq).values(account_id="alpaca-b")
        )
    assert not journal.verify_chain().ok  # moving an event to another account is detected


def _fill(connection: sa.Connection, table: str, **values: object) -> None:
    """Insert a row into the OLD (0005) schema, filling every NOT NULL column with a plain placeholder."""
    columns = {c["name"]: c for c in sa.inspect(connection).get_columns(table)}
    row: dict[str, object] = {}
    for name, column in columns.items():
        if name in values:
            row[name] = values[name]
        elif not column["nullable"] and not column.get("autoincrement"):
            kind = str(column["type"]).upper()
            row[name] = (
                NOW if "DATETIME" in kind or "TIMESTAMP" in kind else (0 if "INT" in kind else "x")
            )
    keys = ", ".join(row)
    marks = ", ".join(f":{k}" for k in row)
    connection.execute(sa.text(f"INSERT INTO {table} ({keys}) VALUES ({marks})"), row)  # noqa: S608


def test_the_migration_attributes_old_rows_when_one_account_has_ever_traded(tmp_path: Path) -> None:
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'j.db'}")
    migrate(engine, "0005")
    with engine.begin() as c:
        _fill(c, "oms_orders", client_order_id="L-1", adapter="alpaca")
        _fill(c, "orders", client_order_id="L-1")
        _fill(c, "trades", trade_id="T1")
    migrate(engine, "head")
    with engine.begin() as c:
        assert c.execute(sa.text("SELECT account_id FROM orders")).scalar() == "alpaca"
        assert c.execute(sa.text("SELECT account_id FROM trades")).scalar() == "alpaca"


def test_the_migration_never_guesses_when_several_accounts_have_traded(tmp_path: Path) -> None:
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'j.db'}")
    migrate(engine, "0005")
    with engine.begin() as c:
        _fill(c, "oms_orders", client_order_id="L-1", adapter="alpaca")
        _fill(c, "oms_orders", client_order_id="L-2", adapter="zerodha")
        _fill(c, "orders", client_order_id="L-1")
        _fill(c, "orders", client_order_id="L-3")  # no OMS row: unknown
        _fill(c, "trades", trade_id="T1")
    migrate(engine, "head")
    with engine.begin() as c:
        rows = dict(c.execute(sa.text("SELECT client_order_id, account_id FROM orders")).fetchall())
        assert rows == {"L-1": "alpaca", "L-3": None}
        assert c.execute(sa.text("SELECT account_id FROM trades")).scalar() is None

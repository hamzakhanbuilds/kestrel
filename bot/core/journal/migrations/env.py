"""Alembic environment.  The application passes a live connection via ``config.attributes``."""

from __future__ import annotations

from alembic import context

from bot.core.journal.models import Base

target_metadata = Base.metadata


def run_migrations_online() -> None:
    connection = context.config.attributes.get("connection")
    if connection is None:
        raise RuntimeError(
            "No connection supplied.  Run migrations with bot.core.journal.engine.migrate() "
            "or `python -m bot.core.journal.cli upgrade`."
        )
    context.configure(connection=connection, target_metadata=target_metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


run_migrations_online()

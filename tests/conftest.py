from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest

from bot.core.config import AppConfig, load_config
from bot.core.enums import Mode
from bot.core.journal import Journal
from bot.data.calendars import exchange_calendars_factory
from bot.markets import RulePackRegistry, build_registry


@pytest.fixture(scope="session")
def registry() -> RulePackRegistry:
    return build_registry(date(2026, 10, 1), baseline_factory=exchange_calendars_factory)


@pytest.fixture
def config(tmp_path: Path) -> AppConfig:
    return load_config(env={}, overrides={"data_dir": str(tmp_path / "data")})


@pytest.fixture
def paper_journal(config: AppConfig) -> Iterator[Journal]:
    journal = Journal.open(config, Mode.PAPER)
    yield journal
    journal.dispose()


@pytest.fixture
def live_journal(config: AppConfig) -> Iterator[Journal]:
    journal = Journal.open(config, Mode.LIVE)
    yield journal
    journal.dispose()

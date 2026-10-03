from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from bot.markets import RulePackRegistry
from tests.risk.harness import Harness


@pytest.fixture
def h(tmp_path: Path, registry: RulePackRegistry) -> Iterator[Harness]:
    harness = Harness(tmp_path, registry)
    yield harness
    harness.journal.dispose()

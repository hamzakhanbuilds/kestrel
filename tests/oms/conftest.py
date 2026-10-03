from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from bot.markets import RulePackRegistry
from tests.oms.rig import Rig


@pytest.fixture
def make_rig(tmp_path: Path, registry: RulePackRegistry) -> Iterator[Callable[..., Rig]]:
    made: list[Rig] = []

    def build(**kw: Any) -> Rig:
        sub = tmp_path / f"rig{len(made)}"
        sub.mkdir()
        r = Rig(sub, registry, **kw)
        made.append(r)
        return r

    yield build
    for r in made:
        r.h.journal.dispose()


@pytest.fixture
def rig(make_rig: Callable[..., Rig]) -> Rig:
    return make_rig()

"""Only one bot may hold a data directory."""

from __future__ import annotations

from pathlib import Path

from bot.runtime import _only_copy


def test_a_second_bot_is_refused_until_the_first_lets_go(tmp_path: Path) -> None:
    first = _only_copy(tmp_path)
    assert first is not None
    assert _only_copy(tmp_path) is None
    first.close()
    again = _only_copy(tmp_path)
    assert again is not None
    again.close()

"""What the desk said (looks, vetoes, trades) is still there after a restart."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

from bot.interfaces.hamza_feed import FeedStore
from tests.interfaces.test_hamza import desk_for, paper_only, switch_on
from tests.interfaces.test_ticket import Env, env  # noqa: F401

PASS = '{"action": "pass", "reason": "nothing here"}'
NOW = datetime(2026, 12, 23, tzinfo=UTC)


async def test_a_look_and_its_reason_survive_a_restart(env: Env, tmp_path: Path) -> None:
    paper_only(env)
    path = tmp_path / "feed.jsonl"
    desk, _ = desk_for(env, PASS, feed=FeedStore(path))
    switch_on(desk)
    await desk.tick()
    said = desk.state()["feed"][0]
    again, _ = desk_for(env, PASS, feed=FeedStore(path))
    assert again.state()["feed"][0] == said and "nothing here" in said["text"]
    if sys.platform != "win32":  # Windows has no POSIX file modes
        assert path.stat().st_mode & 0o077 == 0


def test_a_damaged_line_is_skipped_and_the_file_stays_small(tmp_path: Path) -> None:
    path = tmp_path / "feed.jsonl"
    store = FeedStore(path, keep=3)
    for i in range(20):
        store.add({"at": NOW, "who": "Desk", "text": str(i)})
    with path.open("a") as out:
        out.write('{"at": "half a li')
    assert [f["text"] for f in FeedStore(path, keep=3).load()] == ["17", "18", "19"]
    assert len(path.read_text().splitlines()) == 3


def test_a_disk_that_cannot_be_written_never_stops_the_desk(tmp_path: Path) -> None:
    (tmp_path / "taken").write_text("")
    store = FeedStore(tmp_path / "taken" / "feed.jsonl")
    store.add({"at": NOW, "who": "Desk", "text": "x"})
    assert store.load() == []

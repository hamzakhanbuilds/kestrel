"""The journal and the lessons database are private to their owner (BUG-033)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from bot.ai.lessons import LessonStore
from bot.core.config import load_config
from bot.core.enums import Mode
from bot.core.journal import Journal
from bot.core.private import ensure_private_file

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX modes")


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@posix
def test_a_new_file_is_created_private_and_an_existing_one_is_tightened(tmp_path: Path) -> None:
    fresh = tmp_path / "deep" / "fresh.db"
    ensure_private_file(fresh)
    assert fresh.exists() and mode(fresh) == 0o600
    loose = tmp_path / "loose.db"
    loose.write_text("x")
    loose.chmod(0o644)
    (tmp_path / "loose.db-wal").write_text("w")
    (tmp_path / "loose.db-wal").chmod(0o644)
    ensure_private_file(loose)
    assert mode(loose) == 0o600 and mode(tmp_path / "loose.db-wal") == 0o600
    assert loose.read_text() == "x"  # contents untouched


@posix
def test_the_journal_files_are_private_including_the_wal_and_shm(tmp_path: Path) -> None:
    config = load_config(overrides={"data_dir": str(tmp_path / "data")})
    journal = Journal.open(config, Mode.PAPER)
    try:
        journal.health()  # a write: the WAL and SHM files now exist
        files = sorted((tmp_path / "data").glob("paper.db*"))
        assert {f.name for f in files} >= {"paper.db"}
        assert all(mode(f) == 0o600 for f in files), {f.name: oct(mode(f)) for f in files}
    finally:
        journal.dispose()


@posix
def test_the_lessons_database_is_private(tmp_path: Path) -> None:
    path = tmp_path / "learning" / "lessons.db"
    LessonStore(path)
    assert mode(path) == 0o600


@posix
def test_log_files_are_private_including_after_a_rollover(tmp_path: Path) -> None:
    import logging  # noqa: PLC0415

    from bot.core.config import LoggingConfig  # noqa: PLC0415
    from bot.core.logging import configure_logging, get_logger  # noqa: PLC0415

    config = LoggingConfig(level="INFO", to_file=True, max_file_bytes=1024, backup_count=3)
    configure_logging(config, Mode.PAPER, log_dir=tmp_path / "logs")
    log = get_logger("privacy")
    for i in range(60):
        log.info("a line long enough to fill the file and force a rollover", n=i, pad="x" * 40)
    for handler in logging.getLogger("bot").handlers:
        handler.flush()
    files = sorted((tmp_path / "logs").glob("paper.log*"))
    assert len(files) >= 2, "the test must cause at least one rollover"
    assert all(mode(f) == 0o600 for f in files), {f.name: oct(mode(f)) for f in files}

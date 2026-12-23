"""Encrypted database backups and restore (G-02)."""

from __future__ import annotations

import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bot.core.backup import (
    CHUNK,
    BackupError,
    create_backup,
    list_backups,
    restore_backup,
    verify_backup,
)

PASS = "correct horse battery staple"
T0 = datetime(2026, 10, 5, 3, 0, tzinfo=UTC)


def make_db(path: Path, rows: int = 3, pad: int = 0) -> None:
    con = sqlite3.connect(path)
    con.execute("create table t (id integer primary key, v text)")
    con.executemany("insert into t(v) values (?)", [("x" * pad + str(i),) for i in range(rows)])
    con.commit()
    con.close()


def count(path: Path) -> int:
    con = sqlite3.connect(path)
    try:
        return int(con.execute("select count(*) from t").fetchone()[0])
    finally:
        con.close()


@pytest.fixture
def data(tmp_path: Path) -> Path:
    d = tmp_path / "data"
    d.mkdir()
    make_db(d / "live.db", 5)
    make_db(d / "ai_lessons.db", 2)
    (d / "notes.txt").write_text("not a database")
    return d


def test_round_trip_restores_every_database_exactly(data: Path, tmp_path: Path) -> None:
    backup = create_backup(data, tmp_path / "out", PASS, now=T0)
    assert backup.name == "bot-backup-20261005T030000Z.botbak" and (
        sys.platform == "win32" or backup.stat().st_mode & 0o777 == 0o600
    )
    assert verify_backup(backup, PASS) == ["ai_lessons.db", "live.db"]
    fresh = tmp_path / "restored"
    written = restore_backup(backup, PASS, fresh)
    assert sorted(p.name for p in written) == ["ai_lessons.db", "live.db"]
    assert count(fresh / "live.db") == 5 and count(fresh / "ai_lessons.db") == 2
    assert not (fresh / "notes.txt").exists()


def test_the_file_is_really_encrypted(data: Path, tmp_path: Path) -> None:
    backup = create_backup(data, tmp_path / "out", PASS, now=T0)
    raw = backup.read_bytes()
    assert b"SQLite format 3" not in raw and b"live.db" not in raw


def test_wrong_passphrase_and_weak_passphrase_are_refused(data: Path, tmp_path: Path) -> None:
    backup = create_backup(data, tmp_path / "out", PASS, now=T0)
    with pytest.raises(BackupError, match="wrong passphrase"):
        verify_backup(backup, "another long passphrase")
    with pytest.raises(BackupError, match="at least"):
        create_backup(data, tmp_path / "out2", "short")
    assert not (tmp_path / "out2").exists() or not list((tmp_path / "out2").iterdir())


def test_any_altered_byte_or_truncation_is_detected(data: Path, tmp_path: Path) -> None:
    backup = create_backup(data, tmp_path / "out", PASS, now=T0)
    good = backup.read_bytes()
    for bad in (
        good[:-40],
        good[: len(good) // 2],
        good[:-1] + bytes([good[-1] ^ 1]),
        good[:60] + bytes([good[60] ^ 1]) + good[61:],
    ):
        backup.write_bytes(bad)
        with pytest.raises(BackupError):
            verify_backup(backup, PASS)


def test_chunks_cannot_be_dropped_or_reordered(tmp_path: Path) -> None:
    d = tmp_path / "data"
    d.mkdir()
    con = sqlite3.connect(d / "live.db")
    con.execute("create table t (v blob)")
    import os

    con.executemany(
        "insert into t values (?)", [(os.urandom(100_000),) for _ in range(40)]
    )  # ~4 MB: several chunks
    con.commit()
    con.close()
    backup = create_backup(d, tmp_path / "out", PASS, now=T0)
    raw = backup.read_bytes()
    assert len(raw) > 3 * CHUNK
    head = 8 + 16 + 8
    size1 = int.from_bytes(raw[head : head + 4], "big")
    first_end = head + 4 + size1
    size2 = int.from_bytes(raw[first_end : first_end + 4], "big")
    second_end = first_end + 4 + size2
    swapped = raw[:head] + raw[first_end:second_end] + raw[head:first_end] + raw[second_end:]
    backup.write_bytes(swapped)
    with pytest.raises(BackupError):
        verify_backup(backup, PASS)
    backup.write_bytes(raw[:head] + raw[first_end:])  # chunk 0 dropped
    with pytest.raises(BackupError):
        verify_backup(backup, PASS)


def test_a_database_being_written_is_backed_up_consistently(data: Path, tmp_path: Path) -> None:
    writer = sqlite3.connect(data / "live.db")
    writer.execute("insert into t(v) values ('uncommitted')")  # open transaction, not committed
    backup = create_backup(data, tmp_path / "out", PASS, now=T0)
    writer.rollback()
    restored = restore_backup(backup, PASS, tmp_path / "r")
    assert count(next(p for p in restored if p.name == "live.db")) == 5


def test_restore_never_overwrites_without_consent_and_keeps_the_old_file(
    data: Path, tmp_path: Path
) -> None:
    backup = create_backup(data, tmp_path / "out", PASS, now=T0)
    with pytest.raises(BackupError, match="already exist"):
        restore_backup(backup, PASS, data)
    assert count(data / "live.db") == 5
    make_db(data / "extra.db")  # a later change that must survive as .pre-restore
    (data / "live.db").unlink()
    make_db(data / "live.db", 99)
    restore_backup(backup, PASS, data, replace=True)
    assert count(data / "live.db") == 5 and count(data / "live.db.pre-restore") == 99
    (data / "live.db").unlink()
    make_db(data / "live.db", 7)
    restore_backup(
        backup, PASS, data, replace=True
    )  # a second restore keeps the first kept copy too
    assert count(data / "live.db.pre-restore") == 99 and count(data / "live.db.pre-restore.1") == 7


def test_a_failed_restore_leaves_the_target_untouched(data: Path, tmp_path: Path) -> None:
    backup = create_backup(data, tmp_path / "out", PASS, now=T0)
    target = tmp_path / "t"
    target.mkdir()
    with pytest.raises(BackupError):
        restore_backup(backup, "not the passphrase 123", target)
    assert list(target.iterdir()) == []


def test_old_backups_are_pruned_and_listed_newest_first(data: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    for i in range(5):
        create_backup(data, out, PASS, now=T0 + timedelta(days=i), keep=3)
    names = [b.created.day for b in list_backups(out)]
    assert names == [9, 8, 7]
    assert not list(out.glob("*.partial"))


def test_nothing_to_back_up_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(BackupError, match="no database"):
        create_backup(tmp_path, tmp_path / "out", PASS)

"""Encrypted database backups and restore (SPEC §14, gap G-02).

* **What:** every SQLite database in the data directory (``live.db``, ``paper.db``, the learning and lesson stores ...), copied
  with SQLite's online-backup API, so a bot that is running still produces a consistent snapshot.  PostgreSQL installs use
  the database's own tools (``pg_dump``); this module refuses to pretend otherwise.
* **Container:** a tar archive holding the databases and ``MANIFEST.json`` (name, size, SHA-256 of each), encrypted as a
  stream of 1 MiB AES-256-GCM chunks.  Every chunk is authenticated together with its position and a last-chunk flag, so a
  flipped bit, a reordered chunk, a truncated file and a wrong passphrase are all refused, never silently half-restored.
* **Key:** scrypt (N=2^15) from a passphrase the customer keeps in the secrets store (``backup_passphrase``) with a random
  per-file salt.  The passphrase is never written anywhere; without it a backup cannot be read, by design.
* **Restore:** decrypts and verifies everything into a staging folder first, then moves files into place.  An existing
  database is only replaced with ``replace=True`` and is kept as ``<name>.pre-restore`` (numbered if one exists) - nothing is deleted.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import tarfile
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

__all__ = [
    "BackupError",
    "BackupInfo",
    "create_backup",
    "list_backups",
    "restore_backup",
    "verify_backup",
]

MAGIC = b"BOTBAK1\n"
CHUNK = 1024 * 1024
SALT_LEN = 16
NONCE_PREFIX_LEN = 8
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**15, 8, 1
MIN_PASSPHRASE = 12
_NAME = re.compile(r"^[A-Za-z0-9_.-]+\.db$")
_FILE = re.compile(r"^bot-backup-\d{8}T\d{6}Z\.botbak$")


class BackupError(RuntimeError):
    pass


@dataclass(frozen=True)
class BackupInfo:
    path: Path
    created: datetime
    size: int


def _key(passphrase: str, salt: bytes) -> bytes:
    if len(passphrase) < MIN_PASSPHRASE:
        raise BackupError(f"the backup passphrase must be at least {MIN_PASSPHRASE} characters")
    return hashlib.scrypt(
        passphrase.encode(),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        maxmem=128 * 1024 * 1024,
        dklen=32,
    )


def _nonce(prefix: bytes, index: int) -> bytes:
    return prefix + index.to_bytes(4, "big")


def _aad(header: bytes, index: int, last: bool) -> bytes:
    return header + index.to_bytes(4, "big") + (b"\x01" if last else b"\x00")


def _encrypt(source: BinaryIO, sink: BinaryIO, passphrase: str) -> None:
    salt, prefix = secrets.token_bytes(SALT_LEN), secrets.token_bytes(NONCE_PREFIX_LEN)
    header = MAGIC + salt + prefix
    aes = AESGCM(_key(passphrase, salt))
    sink.write(header)
    current = source.read(CHUNK)
    index = 0
    while True:
        following = source.read(CHUNK)
        last = not following
        blob = aes.encrypt(_nonce(prefix, index), current, _aad(header, index, last))
        sink.write(len(blob).to_bytes(4, "big") + blob)
        if last:
            return
        current, index = following, index + 1


def _decrypt(source: BinaryIO, passphrase: str) -> Iterator[bytes]:
    header = source.read(len(MAGIC) + SALT_LEN + NONCE_PREFIX_LEN)
    if len(header) != len(MAGIC) + SALT_LEN + NONCE_PREFIX_LEN or not header.startswith(MAGIC):
        raise BackupError("this is not a backup made by this product (or it is damaged)")
    salt, prefix = header[len(MAGIC) : len(MAGIC) + SALT_LEN], header[-NONCE_PREFIX_LEN:]
    aes = AESGCM(_key(passphrase, salt))
    index = 0
    size = source.read(4)
    while True:
        if len(size) != 4:
            raise BackupError("the backup is truncated")
        blob = source.read(int.from_bytes(size, "big"))
        following = source.read(4)
        last = not following
        try:
            yield aes.decrypt(_nonce(prefix, index), blob, _aad(header, index, last))
        except InvalidTag:
            raise BackupError("wrong passphrase, or the backup was altered or truncated") from None
        if last:
            return
        size, index = following, index + 1


def _snapshot(db: Path, into: Path) -> None:
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(into)
        try:
            src.backup(dst)  # a consistent copy even while the bot writes
        finally:
            dst.close()
    finally:
        src.close()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def create_backup(
    data_dir: Path,
    dest_dir: Path,
    passphrase: str,
    *,
    now: datetime | None = None,
    keep: int | None = 14,
) -> Path:
    """Back up every ``*.db`` in ``data_dir`` into one encrypted file in ``dest_dir``; prune to ``keep`` newest."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    databases = sorted(p for p in data_dir.glob("*.db") if p.is_file() and _NAME.match(p.name))
    if not databases:
        raise BackupError(f"no database to back up in {data_dir}")
    _key(passphrase, b"\x00" * SALT_LEN)  # reject a weak passphrase before doing any work
    dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = dest_dir / f"bot-backup-{now:%Y%m%dT%H%M%SZ}.botbak"
    with tempfile.TemporaryDirectory(prefix="botbak-") as tmp:
        work = Path(tmp)
        databases_meta: dict[str, dict[str, object]] = {}
        manifest = {"created": now.isoformat(), "databases": databases_meta}
        archive = work / "payload.tar"
        with tarfile.open(archive, "w") as tar:
            for db in databases:
                copy = work / db.name
                _snapshot(db, copy)
                databases_meta[db.name] = {
                    "size": copy.stat().st_size,
                    "sha256": _sha256(copy),
                }
                tar.add(copy, arcname=db.name)
                copy.unlink()
            text = json.dumps(manifest, indent=2, sort_keys=True).encode()
            info = tarfile.TarInfo("MANIFEST.json")
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text))
        partial = target.with_suffix(".partial")
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as sink, archive.open("rb") as source:
            _encrypt(source, sink, passphrase)
            sink.flush()
            os.fsync(sink.fileno())
        partial.replace(target)  # a half-written backup never has the final name
    if keep is not None:
        for old in list_backups(dest_dir)[keep:]:
            old.path.unlink()
    return target


def list_backups(dest_dir: Path) -> list[BackupInfo]:
    """Newest first."""
    found = []
    for path in dest_dir.glob("bot-backup-*.botbak") if dest_dir.is_dir() else ():
        if _FILE.match(path.name):
            created = datetime.strptime(path.name[11:27], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
            found.append(BackupInfo(path, created, path.stat().st_size))
    return sorted(found, key=lambda b: b.created, reverse=True)


class _Plain(io.RawIOBase):
    """Adapts the decrypted chunk iterator to a readable stream for ``tarfile``."""

    def __init__(self, chunks: Iterator[bytes]) -> None:
        self._chunks, self._buffer = chunks, b""

    def readable(self) -> bool:
        return True

    def readinto(self, target: bytearray | memoryview) -> int:  # type: ignore[override]
        while not self._buffer:
            try:
                self._buffer = next(self._chunks)
            except StopIteration:
                return 0
        n = min(len(target), len(self._buffer))
        target[:n], self._buffer = self._buffer[:n], self._buffer[n:]
        return n


def _extract(backup: Path, passphrase: str, into: Path) -> dict[str, dict[str, object]]:
    """Decrypt and verify into ``into``; returns the manifest's databases.  Raises on any mismatch."""
    with (
        backup.open("rb") as handle,
        tarfile.open(
            fileobj=io.BufferedReader(_Plain(_decrypt(handle, passphrase))), mode="r|"
        ) as tar,
    ):
        for member in tar:
            if not member.isfile() or (
                member.name != "MANIFEST.json" and not _NAME.match(member.name)
            ):
                raise BackupError(f"unexpected entry {member.name!r} in the backup")
            stream = tar.extractfile(member)
            assert stream is not None
            with (into / member.name).open("wb") as out:
                shutil.copyfileobj(stream, out, CHUNK)
    try:
        databases: dict[str, dict[str, object]] = json.loads((into / "MANIFEST.json").read_text())[
            "databases"
        ]
    except (OSError, ValueError, KeyError):
        raise BackupError("the backup has no readable manifest") from None
    for name, meta in databases.items():
        if not _NAME.match(name) or _sha256(into / name) != meta["sha256"]:
            raise BackupError(f"{name} does not match its checksum: the backup is damaged")
    return databases


def verify_backup(backup: Path, passphrase: str) -> list[str]:
    """Decrypt and check every database against the manifest, without restoring.  Returns the database names."""
    with tempfile.TemporaryDirectory(prefix="botbak-") as tmp:
        return sorted(_extract(backup, passphrase, Path(tmp)))


def restore_backup(
    backup: Path, passphrase: str, target_dir: Path, *, replace: bool = False
) -> list[Path]:
    """Restore into ``target_dir``.  Refuses to touch an existing database unless ``replace``; replaced files are
    kept as ``<name>.pre-restore``.  The bot must be stopped (the caller checks)."""
    target_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="botbak-", dir=target_dir) as tmp:
        staged = Path(tmp)
        names = sorted(_extract(backup, passphrase, staged))
        clashes = [n for n in names if (target_dir / n).exists()]
        if clashes and not replace:
            raise BackupError(
                f"{', '.join(clashes)} already exist in {target_dir}: restore elsewhere, or confirm replacing"
            )
        written = []
        for name in names:
            final = target_dir / name
            if final.exists():
                kept = target_dir / f"{name}.pre-restore"
                for n in range(1, 1000):  # never overwrite an earlier kept copy
                    if not kept.exists():
                        break
                    kept = target_dir / f"{name}.pre-restore.{n}"
                final.replace(kept)
            shutil.move(str(staged / name), final)
            final.chmod(0o600)
            written.append(final)
    return written

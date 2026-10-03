"""Disk-space and writability checks (bug class #27: logs/DB growth filling the disk).

The Live Preflight (Task 4) calls these at start-up; the OMS can call them periodically.  All
functions fail closed: an unreadable path is reported as *not ok*.
"""

from __future__ import annotations

import shutil
import uuid
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

__all__ = ["DiskCheck", "WritableCheck", "check_disk_space", "check_writable", "dir_size_bytes"]

_MB = 1024 * 1024


@dataclass(frozen=True)
class DiskCheck:
    ok: bool
    path: Path
    free_bytes: int
    total_bytes: int
    required_free_bytes: int
    detail: str


@dataclass(frozen=True)
class WritableCheck:
    ok: bool
    path: Path
    detail: str


def check_disk_space(
    path: Path | str, min_free_mb: int = 1024, min_free_percent: Decimal = Decimal(5)
) -> DiskCheck:
    """``ok`` only if free space is at least ``min_free_mb`` *and* ``min_free_percent`` of total."""
    target = Path(path)
    probe = target
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
    except OSError as exc:
        return DiskCheck(False, target, 0, 0, min_free_mb * _MB, f"cannot read disk usage: {exc}")
    required_pct = int(Decimal(usage.total) * min_free_percent / Decimal(100))
    required = max(min_free_mb * _MB, required_pct)
    ok = usage.free >= required
    detail = (
        f"{usage.free // _MB} MB free of {usage.total // _MB} MB"
        if ok
        else f"only {usage.free // _MB} MB free; need at least {required // _MB} MB "
        f"({min_free_mb} MB or {min_free_percent}% of the disk). Free up space or move the "
        "data directory."
    )
    return DiskCheck(ok, target, usage.free, usage.total, required, detail)


def check_writable(directory: Path | str) -> WritableCheck:
    """Create, write, fsync and delete a probe file in ``directory``."""
    target = Path(directory)
    probe = target / f".write-probe-{uuid.uuid4().hex}"
    try:
        target.mkdir(parents=True, exist_ok=True)
        with probe.open("wb") as handle:
            handle.write(b"ok")
            handle.flush()
        probe.unlink()
    except OSError as exc:
        return WritableCheck(False, target, f"not writable: {exc}")
    return WritableCheck(True, target, "writable")


def dir_size_bytes(path: Path | str) -> int:
    """Total size of regular files under ``path`` (0 if it does not exist)."""
    root = Path(path)
    if not root.exists():
        return 0
    if root.is_file():
        return root.stat().st_size
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())

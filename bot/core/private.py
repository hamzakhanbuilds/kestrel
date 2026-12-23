"""Files that hold the owner's private data are readable by the owner only.

The journal and the lessons database contain orders, fills, balances and notes about trades: not
secrets, but not for other users of the machine either.  A database is created with mode 0600 from
the first byte (SQLite gives its ``-wal`` and ``-shm`` files the same mode) and an existing one is
tightened.  Windows has no such modes: the installed app keeps its data under the user's own
``%LOCALAPPDATA%``, and :func:`restrict_to_owner` narrows the permissions of a single file.
"""

from __future__ import annotations

import contextlib
import os
import stat
import subprocess
import sys
from pathlib import Path

__all__ = ["ensure_private_file", "restrict_to_owner"]


def restrict_to_owner(path: Path | str) -> None:
    """Make an existing file readable and writable by its owner only (best effort)."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        if sys.platform == "win32":
            user = os.environ.get("USERNAME")
            if user:  # drop inherited rights, then grant this user alone
                icacls = (
                    Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "icacls.exe"
                )
                subprocess.run(  # noqa: S603 - fixed program, our own file path
                    [str(icacls), str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
                    capture_output=True, check=False, timeout=30,
                )  # fmt: skip
        else:
            Path(path).chmod(0o600)


def ensure_private_file(path: Path | str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.close(
            os.open(target, os.O_WRONLY | os.O_CREAT, 0o600)
        )  # creates it private; an existing file is untouched
    if sys.platform == "win32":
        return  # no POSIX modes or user ids
    with contextlib.suppress(OSError):
        if stat.S_IMODE(target.stat().st_mode) & 0o077 and target.stat().st_uid == os.getuid():
            target.chmod(0o600)
        for suffix in ("-wal", "-shm"):
            sibling = target.with_name(target.name + suffix)
            if sibling.exists() and stat.S_IMODE(sibling.stat().st_mode) & 0o077:
                sibling.chmod(0o600)

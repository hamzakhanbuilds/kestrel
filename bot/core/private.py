"""Files that hold the owner's private data are readable by the owner only.

The journal and the lessons database contain orders, fills, balances and notes about trades: not
secrets, but not for other users of the machine either.  A database is created with mode 0600 from
the first byte (SQLite gives its ``-wal`` and ``-shm`` files the same mode) and an existing one is
tightened.  Where the file system has no such modes (Windows) this does nothing; the install guide
covers folder permissions there.
"""

from __future__ import annotations

import contextlib
import os
import stat
from pathlib import Path

__all__ = ["ensure_private_file"]


def ensure_private_file(path: Path | str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.close(
            os.open(target, os.O_WRONLY | os.O_CREAT, 0o600)
        )  # creates it private; an existing file is untouched
    with contextlib.suppress(OSError):
        if stat.S_IMODE(target.stat().st_mode) & 0o077 and target.stat().st_uid == os.getuid():
            target.chmod(0o600)
        for suffix in ("-wal", "-shm"):
            sibling = target.with_name(target.name + suffix)
            if sibling.exists() and stat.S_IMODE(sibling.stat().st_mode) & 0o077:
                sibling.chmod(0o600)

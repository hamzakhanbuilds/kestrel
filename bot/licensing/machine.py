"""Machine fingerprint for license binding.

The fingerprint is a salted hash of the operating system's machine id, so the license never contains the raw id.  Containers
have no host id of their own: the installer mounts ``/etc/machine-id`` read-only or sets ``BOT_MACHINE_ID``.
"""

from __future__ import annotations

import hashlib
import importlib
import os
import platform
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

__all__ = ["fingerprint_of", "machine_fingerprint", "raw_machine_id"]


def fingerprint_of(raw_id: str) -> str:
    return hashlib.sha256(b"botfp1:" + raw_id.strip().lower().encode()).hexdigest()[:32]


def raw_machine_id() -> str | None:
    override = os.environ.get("BOT_MACHINE_ID")
    if override:
        return override
    system = platform.system()
    if system == "Linux":
        for p in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
            path = Path(p)
            if path.exists():
                return path.read_text().strip() or None
    elif system == "Darwin":
        try:
            out = subprocess.run(
                ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                capture_output=True, text=True, timeout=10, check=False,
            ).stdout  # fmt: skip
        except (OSError, subprocess.SubprocessError):
            return None
        for line in out.splitlines():
            if "IOPlatformUUID" in line:
                return line.split('"')[-2]
    elif system == "Windows":
        try:
            winreg: Any = importlib.import_module("winreg")  # Windows only

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Cryptography",
                0,
                winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
            ) as key:
                return str(winreg.QueryValueEx(key, "MachineGuid")[0])
        except OSError:
            return None
    return None


def machine_fingerprint(provider: Callable[[], str | None] = raw_machine_id) -> str | None:
    raw = provider()
    return fingerprint_of(raw) if raw else None

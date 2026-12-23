"""The installed desktop app (``kestrel.exe`` on Windows): one program, no Python or Docker needed.

* no arguments: first run sets up PAPER mode and your sign-in, then starts the bot and opens
  the dashboard;
* ``monitor ...``: the tester monitor; ``monitor-open`` runs it and opens its screen;
* ``invite``: asks for a tester's name and your address, then prints their invite;
* ``share-on``: a tester pastes the invite and agrees;
* anything else: the ``bot`` command (``status``, ``freeze``, ``share off`` ...).

Everything the app writes lives in one folder of the user's own: ``%LOCALAPPDATA%\\Kestrel``
(``~/.kestrel`` elsewhere).
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import os
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TextIO

__all__ = ["app_home", "main"]

FIRST_CONFIG = """\
# Kestrel desktop: PAPER mode (no real money). Never put keys or passwords in this file.
mode: paper
dashboard:
  enabled: true
  host: 127.0.0.1
  port: 8443
"""


def say(text: str, out: TextIO | None = None) -> None:
    (out or sys.stdout).write(text + "\n")


def app_home() -> Path:
    override = os.environ.get("KESTREL_HOME")
    if override:
        return Path(override)
    local = os.environ.get("LOCALAPPDATA")
    if sys.platform == "win32" and local:
        return Path(local) / "Kestrel"
    return Path.home() / ".kestrel"


def prepare(home: Path) -> None:
    """Work from ``home`` and write the first ``config.yaml`` (an existing one is never touched)."""
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chdir(home)
    config = home / "config.yaml"
    if not config.exists():
        config.write_text(FIRST_CONFIG, encoding="utf-8")


def _edge() -> str | None:
    """Microsoft Edge, on every Windows 10 and 11: its app mode gives Kestrel its own window."""
    if sys.platform != "win32":
        return None
    for root in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
        path = Path(os.environ.get(root, "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if path.is_file():
            return str(path)
    return None


def certificate_pin(cert: Path) -> str:
    """The hash that makes Edge accept this certificate's key, and no other bad certificate."""
    from cryptography import x509  # noqa: PLC0415
    from cryptography.hazmat.primitives import serialization  # noqa: PLC0415

    key = x509.load_pem_x509_certificate(cert.read_bytes()).public_key()
    spki = key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return base64.b64encode(hashlib.sha256(spki).digest()).decode()


def window_command(edge: str, url: str, cert: Path, profile: Path) -> list[str]:
    return [
        edge,
        f"--app={url}",
        f"--user-data-dir={profile}",  # Kestrel's own profile; the flag below needs one
        f"--ignore-certificate-errors-spki-list={certificate_pin(cert)}",
        "--window-size=1280,840",
        "--no-first-run",
        "--no-default-browser-check",
    ]


def show_window(url: str, cert: Path) -> None:
    """The desk in its own window, or in the default browser where there is no Edge."""
    edge = _edge()
    if edge and cert.is_file():
        command = window_command(edge, url, cert, Path.cwd() / "window")
        subprocess.Popen(command)  # noqa: S603 - Edge from its install folder, our own arguments
    else:
        webbrowser.open(url)


def _open_when_up(url: str, probe: Callable[[str], bool], opener: Callable[[str], object]) -> None:
    for _ in range(120):
        if probe(url):
            opener(url)
            return
        time.sleep(1)


def _listening(url: str) -> bool:
    import socket  # noqa: PLC0415
    from urllib.parse import urlsplit  # noqa: PLC0415

    parts = urlsplit(url)
    with (
        contextlib.suppress(OSError),
        socket.create_connection((parts.hostname or "127.0.0.1", parts.port or 80), timeout=1),
    ):
        return True
    return False


def open_later(url: str, opener: Callable[[str], object] = webbrowser.open) -> None:
    if not os.environ.get("KESTREL_NO_BROWSER"):
        threading.Thread(target=_open_when_up, args=(url, _listening, opener), daemon=True).start()


def _start() -> int:
    from bot.core.config import load_config  # noqa: PLC0415
    from bot.interfaces.auth import CredentialStore  # noqa: PLC0415
    from bot.interfaces.cli import main as cli  # noqa: PLC0415

    config = load_config()
    if config.dashboard.enabled and not CredentialStore(Path(config.data_dir)).load():
        say("First run: choose a sign-in for your dashboard. You need an authenticator app.")
        name = input("User name: ").strip()
        if not name or cli(["auth", name]) != 0:
            return 1
    url = f"https://127.0.0.1:{config.dashboard.port}/hamza"
    cert = config.dashboard.tls_cert or Path(config.data_dir) / "tls" / "dashboard.crt"
    if _running(Path(config.data_dir)):  # a second double-click only brings up the window
        say("Kestrel is already running.")
        if not os.environ.get("KESTREL_NO_BROWSER"):
            show_window(url, cert)
        return 0
    say(f"Kestrel is starting. Dashboard: {url}")
    say("Keep this window open while Kestrel runs. Press Ctrl+C to stop it.")
    if config.dashboard.enabled:
        open_later(url, lambda address: show_window(address, cert))
    return cli(["run"])


def _running(data_dir: Path) -> bool:
    from bot.interfaces.control_socket import ControlClient, socket_path  # noqa: PLC0415
    from bot.interfaces.service import ControlError  # noqa: PLC0415

    try:
        ControlClient(socket_path(data_dir), timeout=10).call("status")
    except (ControlError, OSError):
        return False
    return True


def _monitor(args: list[str]) -> int:
    from bot.monitor.__main__ import main as monitor  # noqa: PLC0415

    return monitor(args)


def _invite() -> int:
    name = input("Tester's name: ").strip()
    url = input("Your monitor's public address (https://...ts.net:10000): ").strip()
    return _monitor(["invite", name, "--url", url])


def dispatch(args: Sequence[str]) -> int:
    command, rest = (args[0], list(args[1:])) if args else ("start", [])
    if command == "start":
        return _start()
    if command == "monitor":
        return _monitor(rest)
    if command == "monitor-open":
        from bot.monitor.__main__ import VIEW_PORT  # noqa: PLC0415

        open_later(f"http://127.0.0.1:{VIEW_PORT}")
        return _monitor(["run"])
    if command == "invite":
        return _invite()
    from bot.interfaces.cli import main as cli  # noqa: PLC0415

    if command == "share-on":
        return cli(["share", "on", *rest])
    return cli(list(args))


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    pause = "--pause" in args  # Start menu shortcuts: keep the window until the person has read it
    args = [a for a in args if a != "--pause"]
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace", line_buffering=True)
    prepare(app_home())
    code = 1
    try:
        code = dispatch(args)
    except KeyboardInterrupt:
        code = 0
    except Exception as exc:  # the window would otherwise vanish with the message
        say(f"error: {exc}", sys.stderr)
    if pause:
        with contextlib.suppress(EOFError, KeyboardInterrupt):
            input("\nPress Enter to close this window.")
    return code


if __name__ == "__main__":
    sys.exit(main())

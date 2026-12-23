"""Running the bot: composition (``app``), supervision, feeds, the strategy runner and the command-line entry points."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import signal
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, TextIO

__all__ = [
    "cli_auth",
    "cli_fingerprint",
    "cli_google",
    "cli_run",
    "cli_setup",
    "cli_share",
    "cli_telemetry",
    "cli_update",
]


def _license_file(data_dir: Path) -> Path:
    """``BOT_LICENSE_FILE``, else ``<data_dir>/license.key``, else the container's ``/run/secrets/license.key``."""
    explicit = os.environ.get("BOT_LICENSE_FILE")
    candidates = [Path(explicit)] if explicit else []
    candidates += [data_dir / "license.key", Path("/run/secrets/license.key")]
    return next((c for c in candidates if c.exists()), data_dir / "license.key")


def _lock(fd: int) -> None:
    """Take an exclusive lock on an open file without waiting; ``OSError`` if someone else has it."""
    if sys.platform == "win32":
        import msvcrt  # noqa: PLC0415 - Windows only

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl  # noqa: PLC0415 - POSIX only

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _only_copy(data_dir: Path) -> IO[str] | None:
    """Hold ``<data_dir>/bot.lock`` for the life of the process; ``None`` means another bot holds it.

    The control socket cannot do this: a second bot would remove it as stale and take it over.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    handle = (data_dir / "bot.lock").open("a", encoding="utf-8")
    try:
        _lock(handle.fileno())
    except OSError:
        handle.close()
        return None
    return handle


def cli_run(ns: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """``bot run``: build everything from ``config.yaml`` and run until interrupted."""
    from bot.core.config import ConfigError, load_config  # noqa: PLC0415
    from bot.licensing.manager import LicenseManager  # noqa: PLC0415
    from bot.licensing.trusted_keys import load_trusted_keys  # noqa: PLC0415
    from bot.runtime.app import BuildError, build_app  # noqa: PLC0415

    try:
        config = load_config()
        data_dir = Path(config.data_dir)
        lock = _only_copy(data_dir)
        if lock is None:
            err.write(f"error: a bot is already running with the data in {data_dir}\n")
            return 1
        license_file = _license_file(data_dir)
        revocations = data_dir / "revocations.txt"
        manager = LicenseManager(
            license_text=license_file.read_text(encoding="utf-8")
            if license_file.exists()
            else None,
            trusted_keys=load_trusted_keys(),
            state_file=data_dir / "license_state.json",
            revocations_text=revocations.read_text(encoding="utf-8")
            if revocations.exists()
            else None,
        )
        app = build_app(config, license_manager=manager)
    except (ConfigError, BuildError) as exc:
        err.write(f"error: {exc}\n")
        return 1

    async def main() -> int:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, app.stop_event.set)
            except NotImplementedError:  # Windows: Ctrl+C must still stop the bot cleanly
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(app.stop_event.set))
        result = await app.start()
        out.write(f"mode: {result.mode.value}; trading: {'yes' if result.trading else 'NO'}\n")
        for note in result.notes:
            out.write(f"note: {note}\n")
        if result.blocked:
            err.write(result.blocked + "\n")
            out.write(
                "Trading is blocked. The dashboard, Telegram and `bot` commands still work; fix the items above and restart.\n"
            )
        await app.stop_event.wait()
        await app.stop()
        out.write(
            f"stopped at {datetime.now(UTC).isoformat()}; positions stay open with their stops at the broker\n"
        )
        return 0 if (result.trading or not result.blocked) else 1

    with lock:
        return asyncio.run(main())


def cli_setup(ns: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    from bot.runtime.setup import run_setup  # noqa: PLC0415

    return run_setup(out=out, err=err)


def cli_auth(ns: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """``bot auth <user>``: enrol the dashboard user (password + authenticator app)."""
    from bot.core.config import load_config  # noqa: PLC0415
    from bot.interfaces.auth import (  # noqa: PLC0415
        AuthError,
        AuthService,
        CredentialStore,
    )
    from bot.runtime.stores import stores_for  # noqa: PLC0415

    config = load_config()
    service = AuthService(CredentialStore(Path(config.data_dir)), stores_for(config).totp)
    password = getpass.getpass("Choose a password (12+ characters): ")
    if password != getpass.getpass("Repeat the password: "):
        err.write("error: the passwords differ\n")
        return 1
    try:
        enrollment = service.enroll(ns.user, password)
    except AuthError as exc:
        err.write(f"error: {exc}\n")
        return 1
    out.write(
        "Add this account to your authenticator app (Google Authenticator, Authy, 1Password ...):\n"
        f"  secret: {enrollment.secret_base32}\n  or open: {enrollment.otpauth_uri}\n"
    )
    try:
        service.confirm_enrollment(
            ns.user, input("Type the 6-digit code it shows: ").strip(), datetime.now(UTC)
        )
    except AuthError as exc:
        err.write(f"error: {exc}\nNothing was activated; run `bot auth {ns.user}` again.\n")
        return 1
    out.write("Done. You can sign in to the dashboard.\n")
    return 0


def cli_google(ns: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """``bot google secret|link <user>|unlink``: one Google account that may sign in to the dashboard."""
    from bot.core.config import load_config  # noqa: PLC0415
    from bot.interfaces.auth import AuthError, AuthService, CredentialStore  # noqa: PLC0415
    from bot.runtime.stores import stores_for  # noqa: PLC0415

    config = load_config()
    stores = stores_for(config)
    service = AuthService(CredentialStore(Path(config.data_dir)), stores.totp)
    try:
        if ns.action == "secret":
            secret = getpass.getpass("Paste the Google client secret (it stays hidden): ").strip()
            if not secret:
                err.write("error: nothing was typed\n")
                return 1
            stores.write_secret("google_client_secret", secret)
            out.write("Saved. Restart Kestrel to use it.\n")
        elif ns.action == "unlink":
            removed = service.unlink_google()
            out.write(
                "Removed. Restart Kestrel to sign out anyone already signed in.\n"
                if removed
                else "No Google account was linked.\n"
            )
        else:
            if not ns.user:
                err.write("error: say which dashboard user: bot google link <user>\n")
                return 1
            email = input("The Google address that may sign in: ")
            code = input("The 6-digit code from your authenticator app: ").strip()
            service.link_google(ns.user, email, code, datetime.now(UTC))
            out.write(
                "Linked. The first Google sign-in with that address locks it to that account.\n"
            )
    except AuthError as exc:
        err.write(f"error: {exc}\n")
        return 1
    return 0


def cli_update(ns: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """``bot update ...``: signed releases (see ``bot.runtime.update_cmd``)."""
    from bot.runtime.update_cmd import cli_update as handler  # noqa: PLC0415

    return handler(ns, out, err)


def cli_share(ns: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """``bot share ...``: a beta tester's opt-in (see ``bot.runtime.share_cmd``)."""
    from bot.runtime.share_cmd import cli_share as handler  # noqa: PLC0415

    return handler(ns, out, err)


def cli_backup(ns: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """``bot backup create|list|verify|restore``: encrypted database backups (G-02)."""
    from bot.core.backup import (  # noqa: PLC0415
        BackupError,
        create_backup,
        list_backups,
        restore_backup,
        verify_backup,
    )
    from bot.core.config import load_config  # noqa: PLC0415
    from bot.runtime.app import _secrets  # noqa: PLC0415

    config = load_config()
    data_dir = Path(config.data_dir)
    folder = Path(config.backup.directory or data_dir / "backups")
    if ns.action == "list":
        for b in list_backups(folder):
            out.write(f"{b.path}  {b.created:%Y-%m-%d %H:%M} UTC  {b.size} bytes\n")
        return 0
    secret = _secrets(config).get("backup_passphrase")
    if secret is None:
        err.write(
            "error: set the secret backup_passphrase first (BOT_SECRET_BACKUP_PASSPHRASE or the keychain)\n"
        )
        return 1
    try:
        if ns.action == "create":
            out.write(
                f"{create_backup(data_dir, folder, secret.reveal(), keep=config.backup.keep)}\n"
            )
            return 0
        if not ns.file:
            err.write("error: name the backup file\n")
            return 1
        if ns.action == "verify":
            names = verify_backup(Path(ns.file), secret.reveal())
            out.write(f"OK: {', '.join(names)} decrypt and match their checksums\n")
            return 0
        target = Path(ns.into) if ns.into else data_dir
        if target.resolve() == data_dir.resolve() and (data_dir / "control.sock").exists():
            err.write(
                "error: the bot looks like it is running; stop it before restoring over its data\n"
            )
            return 1
        for path in restore_backup(Path(ns.file), secret.reveal(), target, replace=ns.replace):
            out.write(f"restored {path}\n")
        return 0
    except BackupError as exc:
        err.write(f"error: {exc}\n")
        return 1


def cli_telemetry(ns: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """``bot telemetry preview|status``: show exactly what opt-in telemetry would send (nothing is sent by this command)."""
    from bot.core.config import load_config  # noqa: PLC0415
    from bot.runtime.wiring import _version  # noqa: PLC0415
    from bot.telemetry import build_payload  # noqa: PLC0415

    config = load_config()
    cfg = config.telemetry
    if ns.action == "status":
        active = cfg.enabled and bool(cfg.endpoint and cfg.endpoint.startswith("https://"))
        out.write(
            f"Telemetry is {'ON' if active else 'OFF'}. "
            + (
                "It sends the document `bot telemetry preview` shows, and nothing else.\n"
                if active
                else "Nothing leaves this machine.\n"
            )
        )
        return 0
    payload = build_payload(
        version=_version(), adapters=[b.adapter for b in config.brokers], alert_codes={}
    )
    import json  # noqa: PLC0415

    out.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    out.write(
        "(alert-code counts and crash signatures fill in while the bot runs; this is the complete list of fields.)\n"
    )
    return 0


def cli_fingerprint(ns: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """``bot fingerprint``: the salted hash of this computer's id, which the seller binds a license to."""
    from bot.licensing.machine import machine_fingerprint  # noqa: PLC0415

    fingerprint = machine_fingerprint()
    if fingerprint is None:
        err.write(
            "error: this computer has no machine id the bot can read.\n"
            "In Docker the installer passes it in (BOT_MACHINE_ID in your .env); re-run the installer or set it yourself.\n"
        )
        return 1
    out.write(f"Machine fingerprint: {fingerprint}\n")
    out.write(
        "Send this to the seller to have your license bound to this computer. It is a one-way hash: it does not reveal the machine id.\n"
    )
    return 0

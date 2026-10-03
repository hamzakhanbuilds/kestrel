"""Running the bot: composition (``app``), supervision, feeds, the strategy runner and the command-line entry points."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import os
import signal
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

__all__ = ["cli_auth", "cli_fingerprint", "cli_run", "cli_setup", "cli_telemetry", "cli_update"]


def _license_file(data_dir: Path) -> Path:
    """``BOT_LICENSE_FILE``, else ``<data_dir>/license.key``, else the container's ``/run/secrets/license.key``."""
    explicit = os.environ.get("BOT_LICENSE_FILE")
    candidates = [Path(explicit)] if explicit else []
    candidates += [data_dir / "license.key", Path("/run/secrets/license.key")]
    return next((c for c in candidates if c.exists()), data_dir / "license.key")


def cli_run(ns: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """``bot run``: build everything from ``config.yaml`` and run until interrupted."""
    from bot.core.config import ConfigError, load_config  # noqa: PLC0415
    from bot.licensing.manager import LicenseManager  # noqa: PLC0415
    from bot.licensing.trusted_keys import load_trusted_keys  # noqa: PLC0415
    from bot.runtime.app import BuildError, build_app  # noqa: PLC0415

    try:
        config = load_config()
        data_dir = Path(config.data_dir)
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
            with contextlib.suppress(NotImplementedError):  # Windows
                loop.add_signal_handler(sig, app.stop_event.set)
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


def cli_update(ns: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """``bot update ...``: signed releases (see ``bot.runtime.update_cmd``)."""
    from bot.runtime.update_cmd import cli_update as handler  # noqa: PLC0415

    return handler(ns, out, err)


def cli_telemetry(ns: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """``bot telemetry preview|status``: show exactly what opt-in telemetry would send (nothing is sent by this command)."""
    from bot.core.config import load_config  # noqa: PLC0415
    from bot.runtime.app import _version  # noqa: PLC0415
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

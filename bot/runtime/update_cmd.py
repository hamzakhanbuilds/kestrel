"""``bot update``: check, stage, apply and roll back signed releases (TASK 5 Part C).

    bot update check    --manifest release.manifest     # what is in it, and whether it is newer
    bot update stage    --manifest release.manifest     # download and verify; nothing changes yet
    bot update apply    --manifest release.manifest     # switch to it (refused while LIVE positions are open)
    bot update rollback --reason "why"                  # back to the previous release
    bot update history

The manifest is a file or an ``https://`` address.  Only releases signed by the seller's key (built into this installation) are accepted.
The open-position check asks the running bot over its control socket; if the bot is not running there is nothing of ours trading, and a
person at the keyboard decides.  Nothing here is ever run by a timer: an update is always a deliberate act.
"""

from __future__ import annotations

import argparse
import urllib.request
from collections.abc import Callable
from importlib import metadata
from pathlib import Path
from typing import TextIO

from bot.core.clock import SystemClock
from bot.core.config import load_config
from bot.interfaces.control_socket import ControlClient, socket_path
from bot.interfaces.service import ControlError
from bot.licensing.trusted_keys import load_trusted_keys
from bot.updates import (
    Activator,
    EnvFileActivator,
    SymlinkActivator,
    UpdateError,
    UpdateManager,
    parse_release,
)

__all__ = ["cli_update", "fetch_https", "post_https"]

MAX_DOWNLOAD = 500 * 1024 * 1024


def fetch_https(url: str) -> bytes:
    if not url.startswith("https://"):
        raise UpdateError("downloads must use https://")
    with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310  # nosec B310 - https only, checked above
        data: bytes = response.read(MAX_DOWNLOAD + 1)
    if len(data) > MAX_DOWNLOAD:
        raise UpdateError("the download is larger than allowed")
    return data


def post_https(url: str, body: bytes) -> None:
    """POST ``body`` as JSON to an https address (used by the opt-in telemetry); raises on any failure."""
    if not url.startswith("https://"):
        raise ValueError("telemetry goes to an https:// address only")
    request = urllib.request.Request(  # noqa: S310 - scheme checked above
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(request, timeout=15):  # noqa: S310  # nosec B310 - https only, checked above
        pass


def _read_manifest(source: str) -> str:
    if source.startswith("https://"):
        return fetch_https(source).decode("utf-8").strip()
    if "://" in source:
        raise UpdateError("a manifest must be a file or an https:// address")
    return Path(source).read_text(encoding="utf-8").strip()


def _installed_version() -> str:
    try:
        return metadata.version("trading-bot")
    except metadata.PackageNotFoundError:
        return "0.0.0"


def _live_positions(data_dir: Path) -> int | None:
    """Open positions according to the running bot; ``None`` if the bot cannot be asked."""
    try:
        status = ControlClient(socket_path(data_dir), timeout=10).call("status", {}, source="cli")
        return int(status["open_positions"])
    except (ControlError, KeyError, TypeError, ValueError, OSError):
        return None


def build_manager(
    ns: argparse.Namespace,
    manifest_text: str | None,
    *,
    fetch: Callable[[str], bytes] | None = None,
) -> UpdateManager:
    config = load_config()
    data_dir = Path(config.data_dir)
    root = data_dir / "updates"
    activator: Activator = SymlinkActivator(root)
    if manifest_text is not None and parse_release(manifest_text, load_trusted_keys()).image:
        activator = EnvFileActivator(Path(ns.env_file))
    return UpdateManager(
        root=root,
        trusted_keys=load_trusted_keys(),
        current_version=ns.current_version or _installed_version(),
        fetch=fetch or fetch_https,
        clock=SystemClock(),
        activator=activator,
        live_positions=lambda: _live_positions(data_dir),
    )


def cli_update(ns: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    try:
        text = _read_manifest(ns.manifest) if getattr(ns, "manifest", None) else None
        if ns.action in ("check", "stage", "apply") and text is None:
            err.write("error: give --manifest (a file or an https:// address)\n")
            return 1
        manager = build_manager(ns, text)
        if ns.action == "history":
            for entry in manager.history():
                out.write(f"{entry['at']}  {entry['action']}  {entry.get('version', '')}\n")
            return 0
        if ns.action == "check":
            offer = manager.inspect(text or "")
            out.write(
                f"Release {offer.release.version} ({offer.release.released_at})\n\n{offer.release.changelog}\n\n"
            )
            out.write(
                "Newer than what is running.\n"
                if offer.newer
                else "Not newer than what is running.\n"
            )
            for blocker in offer.blockers:
                out.write(f"  blocked: {blocker}\n")
            return 0 if not offer.blockers else 1
        if ns.action == "stage":
            staged = manager.stage(text or "")
            out.write(
                f"Downloaded and verified into {staged}. Nothing has changed yet: run `bot update apply` to switch.\n"
            )
            return 0
        if ns.action == "apply":
            previous = manager.apply(text or "", confirm_open_positions=ns.yes_open_positions)
            out.write(
                f"Switched from {previous} to {manager.current_version}. Restart the bot to run it; `bot update rollback` undoes this.\n"
            )
            return 0
        previous = manager.rollback(reason=ns.reason, confirm_open_positions=ns.yes_open_positions)
        out.write(f"Rolled back to {previous}. Restart the bot to run it.\n")
        return 0
    except (UpdateError, OSError, ValueError) as exc:
        err.write(f"error: {exc}\n")
        return 1

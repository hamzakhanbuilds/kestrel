"""Signed releases, safe updates and rollback (TASK 5 Part C).

* A **release manifest** is signed text (``BRL1.<key id>.<payload>.<signature>``, Ed25519, domain-separated from licenses): the
  version, a changelog, and every artifact with its SHA-256 and size.  The signature is checked *before* the payload is parsed.
* **Staging** downloads each artifact and refuses any whose size or hash differs from the manifest; nothing is activated yet.
* **Applying** never happens while a LIVE book has open positions unless a person says so explicitly and it is not automatic;
  protective stops stay at the broker through a restart, but an update is not worth a position that is mid-trade.
* **Rollback** returns to the last version that was active and not marked bad, and records why.  Every step is appended to
  ``updates.json``.  A downgrade by update is refused: older versions are reachable only through rollback.

Activation is pluggable: ``SymlinkActivator`` (a ``releases/`` folder and a ``current`` link, switched atomically) or
``EnvFileActivator`` (the ``BOT_IMAGE`` line of the Docker install's ``.env``).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from bot.core.clock import Clock
from bot.core.dataio import parse_json
from bot.interfaces.files import atomic_write_text
from bot.licensing.codec import RELEASE_PREFIX, verify_signed_payload
from bot.licensing.errors import LicenseError

__all__ = [
    "Activator",
    "Artifact",
    "EnvFileActivator",
    "Release",
    "SymlinkActivator",
    "UpdateError",
    "UpdateManager",
    "UpdateOffer",
    "parse_release",
    "version_key",
]


class UpdateError(RuntimeError):
    """An update step was refused; nothing was changed."""


@dataclass(frozen=True)
class Artifact:
    name: str
    sha256: str
    size: int
    url: str


@dataclass(frozen=True)
class Release:
    version: str
    released_at: str
    changelog: str
    artifacts: tuple[Artifact, ...]
    image: str | None = None  # a container image reference, pinned by digest
    min_from: str | None = None  # the oldest version this release may be installed over


def version_key(version: str) -> tuple[tuple[int, ...], int, str]:
    """Sortable form of ``1.2.3`` / ``1.2.3-rc1`` (a pre-release sorts before its release)."""
    match = re.fullmatch(r"(\d+(?:\.\d+)*)(?:[-.]?(rc|beta|alpha)(\d*))?", version.strip())
    if match is None:
        raise UpdateError(f"unrecognised version {version!r}")
    numbers = tuple(int(p) for p in match.group(1).split("."))
    pre = {"alpha": -3, "beta": -2, "rc": -1}.get(match.group(2) or "", 0)
    return (numbers, pre, match.group(3) or "")


def parse_release(text: str, trusted_keys: Mapping[str, bytes]) -> Release:
    try:
        payload = verify_signed_payload(text, RELEASE_PREFIX, trusted_keys)
        data = parse_json(payload.decode())
        artifacts = tuple(
            Artifact(str(a["name"]), str(a["sha256"]).lower(), int(a["size"]), str(a["url"]))
            for a in data["artifacts"]
        )
        release = Release(
            str(data["version"]),
            str(data["released_at"]),
            str(data["changelog"]),
            artifacts,
            data.get("image"),
            data.get("min_from"),
        )
    except LicenseError as exc:
        raise UpdateError(f"the release manifest is not trusted: {exc}") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise UpdateError(f"the release manifest is malformed: {exc}") from exc
    version_key(release.version)
    for a in release.artifacts:
        if (
            not re.fullmatch(r"[0-9a-f]{64}", a.sha256)
            or a.size <= 0
            or "/" in a.name
            or a.name.startswith(".")
        ):
            raise UpdateError(f"artifact {a.name!r} has an invalid name, hash or size")
        if not a.url.startswith("https://"):
            raise UpdateError(f"artifact {a.name!r} must be downloaded over HTTPS")
    if not release.artifacts and not release.image:
        raise UpdateError("the release has nothing to install")
    return release


class Activator(Protocol):
    def activate(self, release: Release, staged: Path) -> str:
        """Make ``release`` the one that runs next; return a token that identifies what it replaced."""
        ...

    def restore(self, token: str) -> None: ...


class SymlinkActivator:
    """``<root>/releases/<version>`` plus a ``<root>/current`` link switched with one atomic rename."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def activate(self, release: Release, staged: Path) -> str:
        releases = self.root / "releases"
        releases.mkdir(parents=True, exist_ok=True)
        target = releases / release.version
        if not target.exists():
            os.replace(staged, target)
        previous = (
            os.readlink(self.root / "current") if (self.root / "current").is_symlink() else ""
        )
        self._point(target)
        return previous

    def restore(self, token: str) -> None:
        if not token:
            raise UpdateError("there is nothing to go back to")
        self._point(Path(token))

    def _point(self, target: Path) -> None:
        link, tmp = self.root / "current", self.root / ".current.new"
        tmp.unlink(missing_ok=True)
        os.symlink(target, tmp)
        os.replace(tmp, link)


class EnvFileActivator:
    """Sets ``BOT_IMAGE`` in the Docker install's ``.env`` to the release's pinned image."""

    def __init__(self, env_file: Path, key: str = "BOT_IMAGE") -> None:
        self.env_file, self.key = env_file, key

    def _read(self) -> list[str]:
        return (
            self.env_file.read_text(encoding="utf-8").splitlines() if self.env_file.exists() else []
        )

    def _write(self, value: str) -> None:
        lines = [line for line in self._read() if not line.startswith(f"{self.key}=")]
        atomic_write_text(
            self.env_file, "\n".join([*lines, f"{self.key}={value}"]) + "\n", mode=0o600
        )

    def activate(self, release: Release, staged: Path) -> str:
        if not release.image:
            raise UpdateError("this release has no container image: use the symlink activator")
        previous = next(
            (line.split("=", 1)[1] for line in self._read() if line.startswith(f"{self.key}=")), ""
        )
        self._write(release.image)
        return previous

    def restore(self, token: str) -> None:
        if not token:
            raise UpdateError("there is nothing to go back to")
        self._write(token)


@dataclass(frozen=True)
class UpdateOffer:
    release: Release
    newer: bool
    blockers: tuple[str, ...] = field(default=())


class UpdateManager:
    def __init__(
        self,
        *,
        root: Path,
        trusted_keys: Mapping[str, bytes],
        current_version: str,
        fetch: Callable[[str], bytes],
        clock: Clock,
        activator: Activator,
        live_positions: Callable[[], int | None] = lambda: None,
        mode_live: Callable[[], bool] = lambda: True,
    ) -> None:
        self.root, self._keys, self.current_version = root, dict(trusted_keys), current_version
        self._fetch, self._clock, self._activator = fetch, clock, activator
        self._positions, self._live = live_positions, mode_live
        self._history_path = root / "updates.json"

    # ------------------------------------------------------------------ history
    def history(self) -> list[dict[str, Any]]:
        if not self._history_path.exists():
            return []
        try:
            return list(json.loads(self._history_path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            raise UpdateError(
                f"{self._history_path} is unreadable ({exc}): refusing to guess what is installed"
            ) from exc

    def _record(self, **entry: Any) -> None:
        entries = [*self.history(), {"at": self._clock.now().isoformat(), **entry}]
        atomic_write_text(self._history_path, json.dumps(entries, indent=2))

    # ------------------------------------------------------------------ steps
    def inspect(self, manifest_text: str) -> UpdateOffer:
        release = parse_release(manifest_text, self._keys)
        newer = version_key(release.version) > version_key(self.current_version)
        blockers: list[str] = []
        if not newer:
            blockers.append(
                f"{release.version} is not newer than the running {self.current_version}"
            )
        if release.min_from and version_key(self.current_version) < version_key(release.min_from):
            blockers.append(
                f"update to {release.min_from} first (this release needs it as a starting point)"
            )
        return UpdateOffer(release, newer, tuple(blockers))

    def stage(self, manifest_text: str) -> Path:
        offer = self.inspect(manifest_text)
        if offer.blockers:
            raise UpdateError("; ".join(offer.blockers))
        release = offer.release
        staged = self.root / "staged" / release.version
        staged.mkdir(parents=True, exist_ok=True)
        for artifact in release.artifacts:
            data = self._fetch(artifact.url)
            if len(data) != artifact.size or hashlib.sha256(data).hexdigest() != artifact.sha256:
                for leftover in staged.iterdir():
                    leftover.unlink()
                raise UpdateError(
                    f"{artifact.name} does not match the signed manifest (size or hash): nothing was staged"
                )
            (staged / artifact.name).write_bytes(data)
        atomic_write_text(staged / "MANIFEST", manifest_text)
        atomic_write_text(
            staged / "CHANGELOG.md",
            f"# {release.version} ({release.released_at})\n\n{release.changelog}\n",
        )
        self._record(action="staged", version=release.version)
        return staged

    def blockers_for_apply(self, *, automatic: bool, confirm_open_positions: bool) -> list[str]:
        positions = self._positions() if self._live() else 0
        if positions is None:
            if automatic:
                return [
                    "cannot tell whether positions are open: an automatic update needs the bot to answer"
                ]
            if confirm_open_positions:
                return []  # a person says they have checked
            return [
                "cannot tell whether positions are open (is the bot running, and is this the same machine or "
                "container?): check, then confirm with --yes-open-positions"
            ]
        if positions > 0 and (automatic or not confirm_open_positions):
            return [f"{positions} live position(s) are open: updates are never applied automatically while positions are open"
                    + ("" if automatic else " (a person may confirm it explicitly)")]  # fmt: skip
        return []

    def apply(
        self, manifest_text: str, *, automatic: bool = False, confirm_open_positions: bool = False
    ) -> str:
        release = parse_release(manifest_text, self._keys)
        if release.version in self.bad_versions():
            raise UpdateError(f"{release.version} was rolled back as bad: wait for a newer release")
        staged = self.root / "staged" / release.version
        if not staged.is_dir():
            raise UpdateError(f"{release.version} is not staged: stage it first")
        for artifact in release.artifacts:  # nothing may have changed on disk since staging
            path = staged / artifact.name
            if (
                not path.is_file()
                or hashlib.sha256(path.read_bytes()).hexdigest() != artifact.sha256
            ):
                raise UpdateError(f"{artifact.name} changed since it was staged: stage it again")
        blockers = self.blockers_for_apply(
            automatic=automatic, confirm_open_positions=confirm_open_positions
        )
        if blockers:
            raise UpdateError("; ".join(blockers))
        if version_key(release.version) <= version_key(self.current_version):
            raise UpdateError("an update never goes backwards: use rollback")
        token = self._activator.activate(release, staged)
        self._record(action="applied", version=release.version, previous_version=self.current_version, previous=token,
                     automatic=automatic, confirmed_open_positions=confirm_open_positions)  # fmt: skip
        previous, self.current_version = self.current_version, release.version
        return previous

    def rollback(self, *, reason: str, confirm_open_positions: bool = False) -> str:
        applied: list[dict[str, Any]] = []  # applied and not yet rolled back, most recent last
        for entry in self.history():
            if entry.get("action") == "applied":
                applied.append(entry)
            elif entry.get("action") == "rolled_back" and applied:
                applied.pop()
        if not applied:
            raise UpdateError("no applied update to roll back")
        blockers = self.blockers_for_apply(
            automatic=False, confirm_open_positions=confirm_open_positions
        )
        if blockers:
            raise UpdateError("; ".join(blockers))
        last = applied[-1]
        self._activator.restore(str(last.get("previous", "")))
        self._record(
            action="rolled_back",
            version=last["previous_version"],
            from_version=last["version"],
            reason=reason,
            bad=last["version"],
        )
        self.current_version = str(last["previous_version"])
        return self.current_version

    def bad_versions(self) -> set[str]:
        return {str(e["bad"]) for e in self.history() if e.get("action") == "rolled_back"}

"""The local control channel the CLI and the hotkey talk to: a Unix socket, or on Windows a loopback port (TASK 4 Part D).

* The socket lives in the data directory, mode 0600, and the server also checks that the connecting process belongs to the same
  operating-system user (where the platform tells it), so another user on the machine cannot freeze or flatten the account.
* One request per connection: a line of JSON ``{"op": ..., "args": {...}, "source": "cli"|"hotkey"}``; one line of JSON back.
  ``source`` may only be ``cli`` or ``hotkey``: a client cannot claim to be the dashboard, Telegram or the AI.
* Every operation is the same one the dashboard runs, through the control plane (audited, 2FA where it loosens something).
* Requests are bounded in size and time.  A malformed request gets an error line and nothing else happens.

Windows has no usable asyncio Unix sockets. There the server listens on a random ``127.0.0.1`` port and writes the port and a new
random token to ``control.sock``, readable by the owner only; a request without that token is refused.
"""

from __future__ import annotations

import asyncio
import contextlib
import getpass
import hashlib
import hmac
import json
import os
import secrets
import socket
import stat
import struct
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bot.core.private import restrict_to_owner
from bot.interfaces.auth import RequestRateLimiter
from bot.interfaces.files import atomic_write_text
from bot.interfaces.ops import OPS, Caller, run_op
from bot.interfaces.service import ControlError, ControlPlane, FeatureUnavailableError, jsonable

__all__ = ["ControlClient", "ControlServer", "peer_uid", "socket_path"]

MAX_REQUEST = 64 * 1024
REQUEST_TIMEOUT = 120.0
CLIENT_SOURCES = ("cli", "hotkey")
USE_LOOPBACK = sys.platform == "win32"


MAX_SOCKET_PATH = 100  # AF_UNIX paths are limited to about 104 bytes on macOS and 108 on Linux


def socket_path(data_dir: Path | str) -> Path:
    """``<data_dir>/control.sock``, or a per-user private location when that path is too long for a Unix socket."""
    path = Path(data_dir).absolute() / "control.sock"
    if USE_LOOPBACK or len(os.fsencode(path)) <= MAX_SOCKET_PATH:  # loopback: a plain file
        return path
    digest = hashlib.sha256(os.fsencode(path.parent)).hexdigest()[:12]
    return Path(tempfile.gettempdir()) / f"bot-{os.getuid()}" / f"{digest}.sock"


def _private_directory(folder: Path) -> None:
    """Create ``folder`` (mode 0700) and refuse it if another user owns it or others can enter it: nobody may squat the path."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = os.lstat(folder)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ControlError(
            f"{folder} is not a directory owned by this user: refusing to put the control socket there"
        )
    if info.st_mode & 0o077:
        folder.chmod(0o700)


def peer_uid(sock: socket.socket) -> int | None:
    """The user id of the process at the other end, or ``None`` where the platform cannot say."""
    try:
        if sys.platform.startswith("linux"):
            creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            return int(struct.unpack("3i", creds)[1])
        if sys.platform == "darwin":
            xucred = sock.getsockopt(0, 1, 76)  # SOL_LOCAL, LOCAL_PEERCRED -> struct xucred
            return int(struct.unpack_from("II", xucred)[1])  # cr_version, cr_uid
    except OSError:
        return None
    return None


class ControlServer:
    def __init__(
        self,
        plane: ControlPlane,
        path: Path | str,
        *,
        allow_other_users: bool = False,
        requests_per_minute: int = 60,  # G-19: per-UID rate limit; 0 disables
        login_for: Callable[[str], str] = str,
    ) -> None:
        self.plane, self.path = plane, Path(path)
        self._login_for = login_for  # whose authenticator checks a code typed on this computer
        self._allow_other = allow_other_users
        self._rate_limiter = (
            RequestRateLimiter(max_requests=requests_per_minute)
            if requests_per_minute > 0
            else None
        )
        self._server: asyncio.AbstractServer | None = None
        self._token: str | None = None  # set only for the loopback transport

    async def start(self) -> None:
        if USE_LOOPBACK:
            await self._start_loopback()
            return
        if self.path.parent.name == f"bot-{os.getuid()}":
            _private_directory(
                self.path.parent
            )  # the per-user fallback location: nobody may squat it
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()  # a stale socket from a crashed run
        old_umask = os.umask(0o177)
        try:
            self._server = await asyncio.start_unix_server(self._handle, path=str(self.path))
        finally:
            os.umask(old_umask)
        self.path.chmod(0o600)

    async def _start_loopback(self) -> None:
        self._token = secrets.token_urlsafe(32)
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        atomic_write_text(self.path, json.dumps({"port": port, "token": self._token}))
        restrict_to_owner(self.path)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        reply: dict[str, Any]
        try:
            sock = writer.get_extra_info("socket")
            uid = peer_uid(sock) if sock is not None and self._token is None else None
            refusal = None
            if not self._allow_other and uid is not None and uid != os.getuid():
                refusal = "not allowed"
            elif self._rate_limiter is not None and not self._rate_limiter.is_allowed(
                str(uid) if uid is not None else "unknown",
                self.plane.clock.now(),
            ):
                refusal = "rate limit exceeded"
            if refusal is None:
                reply = await asyncio.wait_for(self._serve(reader, uid), timeout=REQUEST_TIMEOUT)
            else:
                # Take the request in first: Windows resets a connection closed with data unread,
                # and the caller would lose the reason.
                with contextlib.suppress(TimeoutError, ValueError):
                    await asyncio.wait_for(reader.readline(), timeout=5)
                reply = {"ok": False, "error": refusal}
        except TimeoutError:
            reply = {"ok": False, "error": "the operation timed out"}
        except Exception:  # never leak internals to the socket
            reply = {"ok": False, "error": "internal error"}
        with contextlib.suppress(Exception):
            writer.write(json.dumps(reply).encode() + b"\n")
            await writer.drain()
        with contextlib.suppress(Exception):
            writer.close()
            await writer.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, uid: int | None) -> dict[str, Any]:
        line = await reader.readline()
        if not line or len(line) > MAX_REQUEST:
            return {"ok": False, "error": "empty or oversized request"}
        try:
            request = json.loads(line)
            name, args, source = (
                request["op"],
                request.get("args", {}),
                request.get("source", "cli"),
            )
            args = (
                {} if args is None else args
            )  # an absent or null argument list is "no arguments"; [] or "x" is malformed
            if (
                not isinstance(name, str)
                or not isinstance(args, dict)
                or source not in CLIENT_SOURCES
            ):
                raise TypeError
        except (ValueError, KeyError, TypeError):
            return {"ok": False, "error": "malformed request"}
        if self._token is not None and not hmac.compare_digest(
            str(request.get("token", "")).encode(), self._token.encode()
        ):
            return {"ok": False, "error": "not allowed"}
        user = _os_user(uid)
        if args.get("code"):
            user = self._login_for(user)
        try:
            result = await run_op(self.plane, name, args, Caller(user, source))
        except FeatureUnavailableError as exc:
            return {"ok": False, "error": str(exc), "unavailable": True}
        except ControlError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "result": jsonable(result)}


def _os_user(uid: int | None) -> str:
    try:
        import pwd  # noqa: PLC0415 - POSIX only

        return pwd.getpwuid(uid if uid is not None else os.getuid()).pw_name
    except (ImportError, KeyError):
        return getpass.getuser()


class ControlClient:
    """Blocking client (the CLI and the hotkey are plain processes)."""

    def __init__(self, path: Path | str, *, timeout: float = 130.0) -> None:
        self.path, self.timeout = str(path), timeout

    def call(self, op: str, args: dict[str, Any] | None = None, *, source: str = "cli") -> Any:
        if op not in OPS:
            raise ControlError(f"unknown operation {op!r}")
        request: dict[str, Any] = {"op": op, "args": args or {}, "source": source}
        stopped = "the bot is not running (no control socket): start it with `bot run`"
        if not Path(self.path).exists():
            raise ControlError(stopped)
        family, address = socket.AF_INET, None
        if USE_LOOPBACK:
            try:
                info = json.loads(Path(self.path).read_text(encoding="utf-8"))
                address, request["token"] = ("127.0.0.1", int(info["port"])), str(info["token"])
            except (OSError, ValueError, KeyError, TypeError):
                raise ControlError(stopped) from None
        else:
            if os.stat(self.path).st_uid != os.getuid():
                raise ControlError("refusing to use a control socket that another user owns")
            family = socket.AF_UNIX
        payload = json.dumps(request).encode() + b"\n"
        try:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.settimeout(self.timeout)
                sock.connect(address or self.path)
                sock.sendall(payload)
                buffer = b""
                while not buffer.endswith(b"\n"):
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    buffer += chunk
        except (FileNotFoundError, ConnectionRefusedError):
            raise ControlError(
                "the bot is not running (no control socket): start it with `bot run`"
            ) from None
        except OSError as exc:
            raise ControlError(f"could not talk to the bot: {exc}") from None
        try:
            reply = json.loads(buffer)
        except ValueError:
            raise ControlError("the bot sent an unreadable reply") from None
        if not reply.get("ok"):
            raise ControlError(str(reply.get("error", "refused")))
        return reply["result"]

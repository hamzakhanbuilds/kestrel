"""Dashboard authentication (TASK 4 Part D): password + TOTP, session timeout, optional IP allowlist, lockout.

* **Password:** scrypt (memory-hard) with a per-user random salt; at least 12 characters; never stored or logged in clear.
* **Second factor:** a TOTP secret per user (RFC 6238, the same verifier the kill-switch re-arm uses, with single-use codes).
  A new user is *pending* until they type one valid code from their authenticator, so a mistyped enrolment cannot lock them out.
* **Sessions:** an unguessable random token, of which only the SHA-256 is kept; idle timeout and an absolute lifetime; a CSRF token
  per session.  Sessions live in memory: a restart signs everybody out.
* **Lockout:** repeated failures lock the user and the client address for a while.  Failures are indistinguishable from the outside
  (the same message for an unknown user, a wrong password and a wrong code, and the same amount of work).
* **IP allowlist:** if configured, any address outside it is refused before credentials are looked at.  Forwarded-for headers are
  trusted only from configured proxies.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

from bot.interfaces.files import atomic_write_text
from bot.risk.errors import KeyUnavailableError
from bot.risk.twofactor import TotpVerifier

__all__ = [
    "AuthConfig",
    "AuthError",
    "AuthService",
    "CredentialStore",
    "Enrollment",
    "FileTotpSecrets",
    "KeyringTotpSecrets",
    "LoginFailedError",
    "MemoryTotpSecrets",
    "Session",
    "TotpSecrets",
    "UserTotp",
    "hash_password",
    "resolve_client_ip",
    "verify_password",
]

MIN_PASSWORD_LENGTH = 12
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**15, 8, 1
_COMMON = frozenset(
    {
        "password1234",
        "123456789012",
        "qwertyuiop12",
        "administrator",
        "letmein12345",
        "trading-bot1",
        "tradingbot123",
    }
)
GENERIC_FAILURE = "invalid credentials"


class AuthError(RuntimeError):
    """A configuration or enrolment problem (never used to explain a *login* failure)."""


class LoginFailedError(RuntimeError):
    """Login refused.  ``reason`` is for the audit log only; the message shown to the client is always generic."""

    def __init__(
        self, reason: str, *, locked: bool = False, forbidden_address: bool = False
    ) -> None:
        super().__init__(GENERIC_FAILURE if not locked else "too many attempts; try again later")
        self.reason, self.locked, self.forbidden_address = reason, locked, forbidden_address


# ------------------------------------------------------------------------------ passwords
def hash_password(password: str, *, salt: bytes | None = None) -> dict[str, str | int]:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError(f"the password must be at least {MIN_PASSWORD_LENGTH} characters")
    if password.lower() in _COMMON:
        raise AuthError("that password is too common")
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=32,
        maxmem=96 * 1024 * 1024,
    )
    return {
        "alg": "scrypt",
        "n": _SCRYPT_N,
        "r": _SCRYPT_R,
        "p": _SCRYPT_P,
        "salt": base64.b64encode(salt).decode(),
        "hash": base64.b64encode(digest).decode(),
    }


def verify_password(password: str, record: Mapping[str, str | int]) -> bool:
    try:
        salt = base64.b64decode(str(record["salt"]))
        expected = base64.b64decode(str(record["hash"]))
        digest = hashlib.scrypt(
            password.encode(),
            salt=salt,
            n=int(record["n"]),
            r=int(record["r"]),
            p=int(record["p"]),
            dklen=len(expected),
            maxmem=96 * 1024 * 1024,
        )
    except (KeyError, ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected)


# ------------------------------------------------------------------------------ TOTP secrets
class TotpSecrets(Protocol):
    def get(self, user: str) -> bytes | None: ...

    def set(self, user: str, secret: bytes) -> None: ...


class MemoryTotpSecrets:
    def __init__(self) -> None:
        self._data: dict[str, bytes] = {}

    def get(self, user: str) -> bytes | None:
        return self._data.get(user)

    def set(self, user: str, secret: bytes) -> None:
        self._data[user] = secret


class KeyringTotpSecrets:
    """TOTP secrets in the operating system's keychain, never in a file."""

    def __init__(self, service: str = "trading-bot-totp") -> None:
        self._service = service

    def get(self, user: str) -> bytes | None:
        import keyring  # noqa: PLC0415 - only the interface layer talks to the keychain, and only when used

        stored = keyring.get_password(self._service, user)
        return base64.b64decode(stored) if stored else None

    def set(self, user: str, secret: bytes) -> None:
        import keyring  # noqa: PLC0415

        keyring.set_password(self._service, user, base64.b64encode(secret).decode())


class FileTotpSecrets:
    """TOTP secrets in owner-only files (for containers, where there is no OS keychain)."""

    def __init__(self, directory: Path | str) -> None:
        self._dir = Path(directory)

    def _path(self, user: str) -> Path:
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in user)
        return self._dir / f"totp.{safe}"

    def get(self, user: str) -> bytes | None:
        path = self._path(user)
        try:
            return (
                base64.b64decode(path.read_text(encoding="utf-8").strip())
                if path.is_file()
                else None
            )
        except (OSError, ValueError):
            return None

    def set(self, user: str, secret: bytes) -> None:
        atomic_write_text(self._path(user), base64.b64encode(secret).decode(), mode=0o600)


class _UserKey:
    def __init__(self, secrets_: TotpSecrets, user: str) -> None:
        self._secrets, self._user = secrets_, user

    def get_key(self) -> bytes:
        secret = self._secrets.get(self._user)
        if secret is None:
            raise KeyUnavailableError(f"no authenticator enrolled for {self._user}")
        return secret


class UserTotp:
    """Per-user TOTP verification (also the 2FA the control plane asks for): single-use codes, ±1 step."""

    def __init__(self, secrets_: TotpSecrets) -> None:
        self._secrets = secrets_
        self._verifiers: dict[str, TotpVerifier] = {}
        self._lock = threading.Lock()

    def verify(self, user: str, code: str, now: datetime) -> bool:
        with self._lock:
            verifier = self._verifiers.get(user)
            if verifier is None:
                verifier = self._verifiers[user] = TotpVerifier(_UserKey(self._secrets, user))
        return verifier.verify(user, code, now)


# ------------------------------------------------------------------------------ credentials file
class CredentialStore:
    """``<data_dir>/auth.json`` (mode 0600): password hashes and enrolment state.  No secrets in clear."""

    def __init__(self, data_dir: Path | str) -> None:
        self.path = Path(data_dir) / "auth.json"

    def load(self) -> dict[str, dict[str, object]]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            users = raw["users"]
            if not isinstance(users, dict):
                raise TypeError("users must be a mapping")
            return users
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise AuthError(
                f"{self.path} is unreadable ({exc}); restore it from a backup or delete it and enrol again"
            ) from exc

    def save(self, users: Mapping[str, Mapping[str, object]]) -> None:
        atomic_write_text(
            self.path, json.dumps({"users": users}, indent=2, sort_keys=True), mode=0o600
        )


def login_for(store: CredentialStore, name: str) -> str:
    """The login whose authenticator a code typed on this computer belongs to.

    The Terminal and the hotkey know the computer's user name, which is rarely the Kestrel login.
    With exactly one login there is only one authenticator it can be; the code is still checked.
    """
    try:
        active = [user for user, record in store.load().items() if record.get("active")]
    except AuthError:
        return name
    return active[0] if len(active) == 1 and name not in active else name


@dataclass(frozen=True)
class Enrollment:
    user: str
    secret_base32: str
    otpauth_uri: str


@dataclass(frozen=True)
class AuthConfig:
    session_idle: timedelta = timedelta(minutes=15)
    session_max: timedelta = timedelta(hours=8)
    max_failures: int = 5
    lockout: timedelta = timedelta(minutes=15)
    ip_allowlist: tuple[str, ...] = ()  # addresses or CIDR networks; empty = anywhere
    trusted_proxies: tuple[str, ...] = ()  # only these may set X-Forwarded-For
    issuer: str = "Kestrel"

    def __post_init__(self) -> None:
        for entry in (*self.ip_allowlist, *self.trusted_proxies):
            ipaddress.ip_network(
                entry, strict=False
            )  # a typo here must stop start-up, not open the door
        if self.max_failures < 1:
            raise ValueError("max_failures must be at least 1")


@dataclass
class Session:
    token_hash: str
    user: str
    csrf: str
    ip: str
    created: datetime
    last_seen: datetime


@dataclass
class _Failures:
    count: int = 0
    locked_until: datetime | None = None
    history: list[datetime] = field(default_factory=list)


def resolve_client_ip(
    peer: str, forwarded_for: str | None, trusted_proxies: tuple[str, ...]
) -> str:
    """The client's address.  ``X-Forwarded-For`` is believed only when the direct peer is a configured proxy."""
    if forwarded_for and trusted_proxies:
        try:
            peer_ip = ipaddress.ip_address(peer)
        except ValueError:
            return peer
        if any(peer_ip in ipaddress.ip_network(p, strict=False) for p in trusted_proxies):
            hops = [h.strip() for h in forwarded_for.split(",") if h.strip()]
            for hop in reversed(hops):  # the right-most address that is not itself a trusted proxy
                try:
                    candidate = ipaddress.ip_address(hop)
                except ValueError:
                    return peer
                if not any(
                    candidate in ipaddress.ip_network(p, strict=False) for p in trusted_proxies
                ):
                    return hop
    return peer


class AuthService:
    def __init__(
        self,
        store: CredentialStore,
        totp_secrets: TotpSecrets,
        *,
        config: AuthConfig | None = None,
    ) -> None:
        self._store, self._secrets = store, totp_secrets
        self.config = config or AuthConfig()
        self.totp = UserTotp(totp_secrets)
        self._sessions: dict[str, Session] = {}
        self._failures: dict[str, _Failures] = {}
        self._lock = threading.Lock()
        self._dummy = hash_password(
            "dummy-password-for-timing"
        )  # unknown users cost the same as known ones

    # ------------------------------------------------------------------ enrolment
    def enroll(self, user: str, password: str) -> Enrollment:
        """Create (or reset, if still pending) a user.  They must confirm with a code before they can log in."""
        user = user.strip()
        if not user or len(user) > 64 or any(c in user for c in ' \t\n:/"'):
            raise AuthError(
                "the user name must be 1-64 characters without spaces, colons, slashes or quotes"
            )
        users = self._store.load()
        if user in users and users[user].get("active"):
            raise AuthError(f"{user} is already enrolled")
        secret = secrets.token_bytes(20)
        users[user] = {"password": hash_password(password), "active": False}
        self._store.save(users)
        self._secrets.set(user, secret)
        b32 = base64.b32encode(secret).decode().rstrip("=")
        uri = f"otpauth://totp/{self.config.issuer.replace(' ', '%20')}:{user}?secret={b32}&issuer={self.config.issuer.replace(' ', '%20')}"
        return Enrollment(user, b32, uri)

    def confirm_enrollment(self, user: str, code: str, now: datetime) -> None:
        users = self._store.load()
        entry = users.get(user)
        if entry is None or entry.get("active"):
            raise AuthError("there is nothing to confirm for that user")
        if not self.totp.verify(user, code, now):
            raise AuthError("that code is not valid: check the authenticator and try the next code")
        entry["active"] = True
        self._store.save(users)

    def has_users(self) -> bool:
        return any(u.get("active") for u in self._store.load().values())

    def finish_signup(self, user: str, code: str, ip: str, now: datetime) -> tuple[str, Session]:
        """Confirm the first account and sign it in.  Wrong codes lock the address out like a failed login."""
        if not self._address_allowed(ip):
            raise LoginFailedError(f"address {ip} is not on the allowlist", forbidden_address=True)
        with self._lock:
            if self._locked(f"ip:{ip}", now):
                raise LoginFailedError("locked out", locked=True)
        try:
            self.confirm_enrollment(user.strip(), code, now)
        except AuthError:
            with self._lock:
                self._record_failure(f"ip:{ip}", now)
            raise
        return self._open_session(user.strip(), ip, now)

    # ------------------------------------------------------------------ the linked Google account (one, for one user)
    def link_google(self, user: str, email: str, code: str, now: datetime) -> None:
        """Allow this Google address to sign in as ``user``.  Needs a current authenticator code; replaces any earlier link."""
        email = email.strip().lower()
        if email.count("@") != 1 or any(c.isspace() for c in email):
            raise AuthError("that is not an e-mail address")
        users = self._store.load()
        entry = users.get(user)
        if entry is None or not entry.get("active"):
            raise AuthError(f"there is no dashboard user {user}: run `bot auth {user}` first")
        if not self.totp.verify(user, code, now):
            raise AuthError("that code is not valid: check the authenticator and try the next code")
        for other in users.values():
            other.pop("google", None)
        entry["google"] = {"email": email, "sub": None}
        self._store.save(users)

    def unlink_google(self) -> bool:
        users = self._store.load()
        linked = [entry.pop("google") for entry in users.values() if "google" in entry]
        self._store.save(users)
        return bool(linked)

    def google_linked(self) -> bool:
        return any(u.get("active") and u.get("google") for u in self._store.load().values())

    def check_google(self, sub: str, email: str, authoritative: bool) -> str:
        """The dashboard user this Google account is, or :class:`LoginFailedError`."""
        for user, entry in self._store.load().items():
            link = entry.get("google")
            if not entry.get("active") or not isinstance(link, dict):
                continue
            if link.get("sub"):
                if hmac.compare_digest(str(link["sub"]).encode(), sub.encode()):
                    return user
            elif authoritative and link.get("email") == email.lower():
                return user
        raise LoginFailedError("that Google account is not the linked one")

    def login_google(
        self, sub: str, email: str, *, authoritative: bool, ip: str, now: datetime
    ) -> tuple[str, Session]:
        """A session for an identity Google has just confirmed.  The first success pins the account id."""
        if not self._address_allowed(ip):
            raise LoginFailedError(f"address {ip} is not on the allowlist", forbidden_address=True)
        with self._lock:
            if self._locked(f"ip:{ip}", now):
                raise LoginFailedError("locked out", locked=True)
        try:
            user = self.check_google(sub, email, authoritative)
        except LoginFailedError:
            with self._lock:
                self._record_failure(f"ip:{ip}", now)
            raise
        with self._lock:
            users = self._store.load()
            link = users[user]["google"]
            if isinstance(link, dict) and not link.get("sub"):
                link["sub"] = sub
                self._store.save(users)
        return self._open_session(user, ip, now)

    # ------------------------------------------------------------------ login
    def _address_allowed(self, ip: str) -> bool:
        if not self.config.ip_allowlist:
            return True
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(addr in ipaddress.ip_network(n, strict=False) for n in self.config.ip_allowlist)

    def _locked(self, key: str, now: datetime) -> bool:
        f = self._failures.get(key)
        return bool(f and f.locked_until and f.locked_until > now)

    def _record_failure(self, key: str, now: datetime) -> None:
        f = self._failures.setdefault(key, _Failures())
        f.count += 1
        f.history = [*[t for t in f.history if now - t < self.config.lockout][-50:], now]
        if len(f.history) >= self.config.max_failures:
            f.locked_until = now + self.config.lockout
            f.history.clear()

    def login(
        self, user: str, password: str, code: str, ip: str, now: datetime
    ) -> tuple[str, Session]:
        """Returns ``(session token, session)`` or raises :class:`LoginFailedError`."""
        if not self._address_allowed(ip):
            raise LoginFailedError(f"address {ip} is not on the allowlist", forbidden_address=True)
        with self._lock:
            if self._locked(f"user:{user}", now) or self._locked(f"ip:{ip}", now):
                raise LoginFailedError("locked out", locked=True)
        entry = self._store.load().get(user)
        record = entry.get("password") if entry and entry.get("active") else None
        password_ok = verify_password(password, record if isinstance(record, dict) else self._dummy)  # type: ignore[arg-type]
        code_ok = self.totp.verify(user, code, now) if password_ok and record is not None else False
        if not (password_ok and code_ok and record is not None):
            with self._lock:
                self._record_failure(f"user:{user}", now)
                self._record_failure(f"ip:{ip}", now)
            raise LoginFailedError("wrong password, code or unknown user")
        return self._open_session(user, ip, now)

    def _open_session(self, user: str, ip: str, now: datetime) -> tuple[str, Session]:
        with self._lock:
            self._failures.pop(f"user:{user}", None)
            self._failures.pop(f"ip:{ip}", None)
            token = secrets.token_urlsafe(32)
            session = Session(self._digest(token), user, secrets.token_urlsafe(24), ip, now, now)
            self._sessions[session.token_hash] = session
        return token, session

    @staticmethod
    def _digest(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    # ------------------------------------------------------------------ sessions
    def authenticate(self, token: str | None, ip: str, now: datetime) -> Session | None:
        if not token or not self._address_allowed(ip):
            return None
        with self._lock:
            session = self._sessions.get(self._digest(token))
            if session is None:
                return None
            expired = (
                now - session.last_seen > self.config.session_idle
                or now - session.created > self.config.session_max
                or session.ip != ip  # a stolen cookie used from elsewhere is not a session
            )
            if expired:
                self._sessions.pop(session.token_hash, None)
                return None
            session.last_seen = now
            return session

    def logout(self, token: str | None) -> None:
        if token:
            with self._lock:
                self._sessions.pop(self._digest(token), None)

    def revoke_user(self, user: str) -> int:
        with self._lock:
            doomed = [h for h, s in self._sessions.items() if s.user == user]
            for h in doomed:
                del self._sessions[h]
        return len(doomed)

    def active_sessions(self) -> int:
        with self._lock:
            return len(self._sessions)


class RequestRateLimiter:
    """Sliding-window request rate limiter per key (IP or UID string) (G-19).

    Keeps a deque of timestamps per key; a request is allowed when fewer than ``max_requests`` timestamps fall inside
    the ``window``.  Thread-safe via a single lock (the dashboard is async, but this is called synchronously from a
    middleware; the control socket is also async and similarly synchronous at the admission point)."""

    def __init__(
        self,
        max_requests: int = 60,
        window: timedelta = timedelta(seconds=60),
    ) -> None:
        if max_requests < 1:
            raise ValueError("max_requests must be at least 1")
        self.max_requests = max_requests
        self.window = window
        self._buckets: dict[str, list[datetime]] = {}
        self._lock = threading.Lock()

    def is_allowed(self, key: str, now: datetime) -> bool:
        """Return ``True`` and record the request; return ``False`` (do not record) when the limit is exceeded."""
        cutoff = now - self.window
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                self._buckets[key] = [now]
                return True
            # drop old timestamps, then check
            trimmed = [t for t in bucket if t > cutoff]
            if len(trimmed) >= self.max_requests:
                self._buckets[key] = trimmed
                return False
            trimmed.append(now)
            self._buckets[key] = trimmed
            return True

    def purge(self, now: datetime) -> int:
        """Remove buckets that have been idle for at least one window; returns the number removed."""
        cutoff = now - self.window
        with self._lock:
            stale = [k for k, v in self._buckets.items() if not v or v[-1] <= cutoff]
            for k in stale:
                del self._buckets[k]
        return len(stale)

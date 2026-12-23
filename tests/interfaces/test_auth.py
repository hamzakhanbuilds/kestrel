"""Dashboard authentication: password + TOTP, lockout, session timeouts, IP allowlist."""

from __future__ import annotations

import stat
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bot.interfaces.auth import (
    AuthConfig,
    AuthError,
    AuthService,
    CredentialStore,
    LoginFailedError,
    MemoryTotpSecrets,
    hash_password,
    resolve_client_ip,
    verify_password,
)
from bot.risk.twofactor import totp_at

T0 = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
PASSWORD = "correct horse battery"
IP = "203.0.113.7"


def make(tmp_path: Path, **cfg: object) -> tuple[AuthService, MemoryTotpSecrets]:
    secrets_ = MemoryTotpSecrets()
    return AuthService(CredentialStore(tmp_path), secrets_, config=AuthConfig(**cfg)), secrets_  # type: ignore[arg-type]


def code(secrets_: MemoryTotpSecrets, user: str, at: datetime) -> str:
    secret = secrets_.get(user)
    assert secret is not None
    return totp_at(secret, at)


def enrolled(tmp_path: Path, **cfg: object) -> tuple[AuthService, MemoryTotpSecrets, datetime]:
    auth, secrets_ = make(tmp_path, **cfg)
    auth.enroll("owner", PASSWORD)
    auth.confirm_enrollment("owner", code(secrets_, "owner", T0), T0)
    return (
        auth,
        secrets_,
        T0 + timedelta(seconds=60),
    )  # codes are single-use: log in on a later step


# ------------------------------------------------------------------------- passwords
def test_scrypt_hashes_are_salted_verify_and_reject_wrong_passwords() -> None:
    a, b = hash_password(PASSWORD), hash_password(PASSWORD)
    assert a["alg"] == "scrypt" and a["salt"] != b["salt"] and a["hash"] != b["hash"]
    assert verify_password(PASSWORD, a) and not verify_password(PASSWORD + "x", a)
    assert not verify_password(PASSWORD, {"alg": "scrypt"})  # malformed records never verify
    assert PASSWORD not in str(a)


@pytest.mark.parametrize("bad", ["short", "11 chars...", "tradingbot123", "TRADINGBOT123"])
def test_weak_passwords_are_refused(bad: str) -> None:
    with pytest.raises(AuthError):
        hash_password(bad)


# ------------------------------------------------------------------------- enrolment
def test_a_new_user_cannot_log_in_until_they_confirm_a_code(tmp_path: Path) -> None:
    auth, secrets_ = make(tmp_path)
    enrollment = auth.enroll("owner", PASSWORD)
    assert (
        enrollment.otpauth_uri.startswith("otpauth://totp/")
        and enrollment.secret_base32 in enrollment.otpauth_uri
    )
    assert not auth.has_users()
    with pytest.raises(LoginFailedError):
        auth.login("owner", PASSWORD, code(secrets_, "owner", T0), IP, T0)
    with pytest.raises(AuthError, match="not valid"):
        auth.confirm_enrollment("owner", "000000", T0)
    auth.confirm_enrollment("owner", code(secrets_, "owner", T0), T0)
    assert auth.has_users()
    with pytest.raises(AuthError, match="already enrolled"):
        auth.enroll("owner", PASSWORD)
    with pytest.raises(AuthError, match="nothing to confirm"):
        auth.confirm_enrollment("owner", "123456", T0)


@pytest.mark.parametrize("name", ["", " ", "a b", "x" * 65, "a:b", 'q"x'])
def test_user_names_are_restricted(tmp_path: Path, name: str) -> None:
    with pytest.raises(AuthError, match="user name"):
        make(tmp_path)[0].enroll(name, PASSWORD)


def test_the_credentials_file_holds_no_secrets_in_clear_and_is_private(tmp_path: Path) -> None:
    auth, secrets_, _ = enrolled(tmp_path)
    text = (tmp_path / "auth.json").read_text()
    assert PASSWORD not in text and "correct" not in text
    secret = secrets_.get("owner")
    assert secret is not None and secret.hex() not in text
    if sys.platform != "win32":  # Windows has no POSIX file modes
        assert stat.S_IMODE((tmp_path / "auth.json").stat().st_mode) == 0o600
    (tmp_path / "auth.json").write_text("{broken")
    with pytest.raises(AuthError, match="unreadable"):
        auth.has_users()


# ------------------------------------------------------------------------- login
def test_login_needs_password_and_a_fresh_single_use_code(tmp_path: Path) -> None:
    auth, secrets_, now = enrolled(tmp_path)
    good = code(secrets_, "owner", now)
    token, session = auth.login("owner", PASSWORD, good, IP, now)
    assert len(token) >= 40 and session.user == "owner" and session.csrf
    with pytest.raises(LoginFailedError):  # the same code cannot be replayed
        auth.login("owner", PASSWORD, good, IP, now)
    with pytest.raises(LoginFailedError):
        auth.login(
            "owner",
            "wrong password!!",
            code(secrets_, "owner", now + timedelta(seconds=30)),
            IP,
            now,
        )
    assert auth.active_sessions() == 1


def test_every_failure_looks_the_same_from_outside(tmp_path: Path) -> None:
    auth, secrets_, now = enrolled(tmp_path)
    valid_code = code(secrets_, "owner", now)
    messages = set()
    for user, password, c in [
        ("nobody", PASSWORD, valid_code),
        ("owner", "not the password", valid_code),
        ("owner", PASSWORD, "000000"),
    ]:
        with pytest.raises(LoginFailedError) as err:
            auth.login(user, password, c, IP, now)
        messages.add(str(err.value))
    assert messages == {"invalid credentials"}


def test_repeated_failures_lock_the_user_and_the_address(tmp_path: Path) -> None:
    auth, secrets_, now = enrolled(tmp_path, max_failures=3, lockout=timedelta(minutes=10))
    for _ in range(3):
        with pytest.raises(LoginFailedError):
            auth.login("owner", "wrong password!!", "000000", IP, now)
    with pytest.raises(
        LoginFailedError
    ) as err:  # even the right credentials are refused while locked
        auth.login(
            "owner",
            PASSWORD,
            code(secrets_, "owner", now + timedelta(seconds=30)),
            IP,
            now + timedelta(seconds=30),
        )
    assert err.value.locked and "too many" in str(err.value)
    with pytest.raises(LoginFailedError) as other:  # a different address is locked for the user too
        auth.login("owner", PASSWORD, "000000", "198.51.100.9", now + timedelta(minutes=1))
    assert other.value.locked
    later = now + timedelta(minutes=11)
    token, _ = auth.login("owner", PASSWORD, code(secrets_, "owner", later), IP, later)
    assert token
    with pytest.raises(LoginFailedError):  # and the counter was reset by the success
        auth.login("owner", "wrong password!!", "000000", IP, later)


def test_the_ip_allowlist_refuses_before_looking_at_credentials(tmp_path: Path) -> None:
    auth, secrets_, now = enrolled(tmp_path, ip_allowlist=("203.0.113.0/24", "2001:db8::/32"))
    with pytest.raises(LoginFailedError) as err:
        auth.login("owner", PASSWORD, code(secrets_, "owner", now), "198.51.100.9", now)
    assert err.value.forbidden_address
    with pytest.raises(LoginFailedError):
        auth.login("owner", PASSWORD, code(secrets_, "owner", now), "not-an-ip", now)
    token, _ = auth.login("owner", PASSWORD, code(secrets_, "owner", now), "203.0.113.50", now)
    assert auth.authenticate(token, "203.0.113.50", now) is not None
    assert (
        auth.authenticate(token, "198.51.100.9", now) is None
    )  # outside the list: not even a valid token works


def test_a_bad_allowlist_entry_stops_start_up() -> None:
    with pytest.raises(ValueError):
        AuthConfig(ip_allowlist=("203.0.113.0/99",))
    with pytest.raises(ValueError):
        AuthConfig(trusted_proxies=("not-a-network",))
    with pytest.raises(ValueError):
        AuthConfig(max_failures=0)


# ------------------------------------------------------------------------- sessions
def test_sessions_expire_when_idle_and_at_their_absolute_lifetime(tmp_path: Path) -> None:
    auth, secrets_, now = enrolled(
        tmp_path, session_idle=timedelta(minutes=15), session_max=timedelta(hours=1)
    )
    token, _ = auth.login("owner", PASSWORD, code(secrets_, "owner", now), IP, now)
    assert (
        auth.authenticate(token, IP, now + timedelta(minutes=10)) is not None
    )  # refreshes the idle timer
    assert auth.authenticate(token, IP, now + timedelta(minutes=24)) is not None
    assert auth.authenticate(token, IP, now + timedelta(minutes=40)) is None  # idle for 16 minutes
    assert auth.active_sessions() == 0
    t2, _ = auth.login(
        "owner",
        PASSWORD,
        code(secrets_, "owner", now + timedelta(minutes=41)),
        IP,
        now + timedelta(minutes=41),
    )
    for minutes in range(46, 100, 10):  # kept busy, but it still ends one hour after login
        alive = auth.authenticate(t2, IP, now + timedelta(minutes=minutes))
        if minutes < 41 + 60:
            assert alive is not None
    assert auth.authenticate(t2, IP, now + timedelta(minutes=105)) is None


def test_a_session_is_bound_to_its_address_and_can_be_logged_out_or_revoked(tmp_path: Path) -> None:
    auth, secrets_, now = enrolled(tmp_path)
    token, _ = auth.login("owner", PASSWORD, code(secrets_, "owner", now), IP, now)
    assert auth.authenticate(token, "198.51.100.9", now) is None  # a stolen cookie used elsewhere
    assert auth.authenticate(None, IP, now) is None and auth.authenticate("junk", IP, now) is None
    t2, _ = auth.login(
        "owner",
        PASSWORD,
        code(secrets_, "owner", now + timedelta(seconds=60)),
        IP,
        now + timedelta(seconds=60),
    )
    auth.logout(t2)
    assert auth.authenticate(t2, IP, now + timedelta(seconds=61)) is None
    t3, _ = auth.login(
        "owner",
        PASSWORD,
        code(secrets_, "owner", now + timedelta(seconds=120)),
        IP,
        now + timedelta(seconds=120),
    )
    assert (
        auth.revoke_user("owner") >= 1
        and auth.authenticate(t3, IP, now + timedelta(seconds=121)) is None
    )


def test_only_the_hash_of_the_token_is_kept(tmp_path: Path) -> None:
    auth, secrets_, now = enrolled(tmp_path)
    token, session = auth.login("owner", PASSWORD, code(secrets_, "owner", now), IP, now)
    assert (
        token not in repr(session) and session.token_hash != token and len(session.token_hash) == 64
    )


# ------------------------------------------------------------------------- addresses behind a proxy
def test_forwarded_for_is_believed_only_from_a_trusted_proxy() -> None:
    proxies = ("10.0.0.0/8",)
    assert resolve_client_ip("10.0.0.5", "203.0.113.7", proxies) == "203.0.113.7"
    assert resolve_client_ip("10.0.0.5", "203.0.113.7, 10.0.0.9", proxies) == "203.0.113.7"
    assert (
        resolve_client_ip("198.51.100.1", "203.0.113.7", proxies) == "198.51.100.1"
    )  # not from a proxy: ignored
    assert resolve_client_ip("10.0.0.5", "garbage", proxies) == "10.0.0.5"
    assert resolve_client_ip("10.0.0.5", None, proxies) == "10.0.0.5"
    assert resolve_client_ip("10.0.0.5", "203.0.113.7", ()) == "10.0.0.5"


# ------------------------------------------------------------------ request rate limiter (G-19)
from bot.interfaces.auth import RequestRateLimiter  # noqa: E402

T_RATE = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)


def test_rate_limiter_allows_requests_up_to_the_limit() -> None:
    limiter = RequestRateLimiter(max_requests=3)
    ip = "10.0.0.1"
    assert limiter.is_allowed(ip, T_RATE)
    assert limiter.is_allowed(ip, T_RATE)
    assert limiter.is_allowed(ip, T_RATE)
    assert not limiter.is_allowed(ip, T_RATE)  # 4th is refused


def test_rate_limiter_resets_after_the_window() -> None:
    limiter = RequestRateLimiter(max_requests=2, window=timedelta(seconds=60))
    ip = "10.0.0.2"
    assert limiter.is_allowed(ip, T_RATE)
    assert limiter.is_allowed(ip, T_RATE)
    assert not limiter.is_allowed(ip, T_RATE)
    later = T_RATE + timedelta(seconds=61)
    assert limiter.is_allowed(ip, later)  # window expired: counter reset


def test_rate_limiter_is_per_key() -> None:
    limiter = RequestRateLimiter(max_requests=1)
    assert limiter.is_allowed("a", T_RATE)
    assert not limiter.is_allowed("a", T_RATE)
    assert limiter.is_allowed("b", T_RATE)  # independent bucket


def test_rate_limiter_purge_removes_idle_buckets() -> None:
    limiter = RequestRateLimiter(max_requests=5, window=timedelta(seconds=30))
    limiter.is_allowed("c", T_RATE)
    later = T_RATE + timedelta(seconds=31)
    removed = limiter.purge(later)
    assert removed == 1 and "c" not in limiter._buckets  # noqa: SLF001

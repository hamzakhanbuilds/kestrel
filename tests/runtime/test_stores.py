"""File-based secret stores (containers and headless servers): owner-only, never world-readable, selected by configuration."""

from __future__ import annotations

import base64
import os
import stat
import sys
from pathlib import Path

import pytest

from bot.core.config import AppConfig
from bot.interfaces.auth import FileTotpSecrets
from bot.risk.errors import KeyUnavailableError
from bot.risk.keys import FileKeyProvider
from bot.runtime import _license_file
from bot.runtime.stores import stores_for


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_file_key_is_created_owner_only_and_is_stable(tmp_path: Path) -> None:
    provider = FileKeyProvider(tmp_path / "keys" / "limits", create_if_missing=True)
    first = provider.get_key()
    assert len(first) == 32
    if sys.platform != "win32":  # Windows has no POSIX file modes
        assert mode(tmp_path / "keys" / "limits") == 0o600
    if sys.platform != "win32":  # Windows has no POSIX file modes
        assert mode(tmp_path / "keys") == 0o700
    assert FileKeyProvider(tmp_path / "keys" / "limits").get_key() == first


@pytest.mark.skipif(sys.platform == "win32", reason="Windows reports no file modes to refuse")
def test_a_key_file_others_can_read_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "key"
    path.write_text(base64.b64encode(os.urandom(32)).decode())
    path.chmod(0o644)
    with pytest.raises(KeyUnavailableError, match="readable by other users"):
        FileKeyProvider(path).get_key()


@pytest.mark.parametrize("content", ["not base64 !!", base64.b64encode(b"short").decode(), ""])
def test_a_bad_key_file_fails_closed(tmp_path: Path, content: str) -> None:
    path = tmp_path / "key"
    path.write_text(content)
    path.chmod(0o600)
    with pytest.raises(KeyUnavailableError):
        FileKeyProvider(path).get_key()


def test_a_missing_key_is_not_invented_unless_asked(tmp_path: Path) -> None:
    with pytest.raises(KeyUnavailableError, match="no key file"):
        FileKeyProvider(tmp_path / "absent").get_key()
    assert not (tmp_path / "absent").exists()


def test_file_keys_are_still_guarded_from_the_learning_layer(tmp_path: Path) -> None:
    """The caller guard applies to the file provider exactly as to the keychain one."""
    from bot.risk.errors import ForbiddenCallerError  # noqa: PLC0415

    provider = FileKeyProvider(tmp_path / "k", create_if_missing=True)
    namespace = {"__name__": "bot.learning.sneaky", "provider": provider}
    with pytest.raises(ForbiddenCallerError):
        exec("key = provider.get_key()", namespace)  # noqa: S102


def test_totp_secrets_round_trip_in_owner_only_files(tmp_path: Path) -> None:
    store = FileTotpSecrets(tmp_path / "keys")
    assert store.get("alice") is None
    store.set("alice", b"\x01" * 20)
    assert store.get("alice") == b"\x01" * 20
    if sys.platform != "win32":  # Windows has no POSIX file modes
        assert mode(tmp_path / "keys" / "totp.alice") == 0o600
    store.set("../escape", b"x")  # a hostile user name cannot leave the folder
    assert not (tmp_path / "escape").exists()
    assert (tmp_path / "keys" / "totp..._escape").is_file()


def test_docker_backend_selects_file_stores(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "run-secrets"
    config = AppConfig(
        data_dir=tmp_path / "data",
        secrets={"backends": ["docker"], "docker_secrets_dir": secrets_dir},  # type: ignore[arg-type]
    )
    stores = stores_for(config)
    assert stores.kind == "files"
    stores.write_secret("Alpaca.API_KEY", "value-1")
    assert (secrets_dir / "alpaca.api_key").read_text() == "value-1"
    if sys.platform != "win32":  # Windows has no POSIX file modes
        assert mode(secrets_dir / "alpaca.api_key") == 0o600
    assert len(stores.limits_keys.get_key()) == 32
    assert stores.limits_keys.get_key() != stores.token_keys.get_key()  # two independent keys
    if sys.platform != "win32":  # Windows has no POSIX file modes
        assert mode(tmp_path / "data" / "keys" / "limits-hmac") == 0o600


def test_default_backend_is_the_keychain(tmp_path: Path) -> None:
    assert stores_for(AppConfig(data_dir=tmp_path)).kind == "keyring"


def test_license_file_search_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BOT_LICENSE_FILE", raising=False)
    assert (
        _license_file(tmp_path) == tmp_path / "license.key"
    )  # nothing exists: the default location
    (tmp_path / "license.key").write_text("x")
    assert _license_file(tmp_path) == tmp_path / "license.key"
    explicit = tmp_path / "elsewhere.key"
    explicit.write_text("y")
    monkeypatch.setenv("BOT_LICENSE_FILE", str(explicit))
    assert _license_file(tmp_path) == explicit

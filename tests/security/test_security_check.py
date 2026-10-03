"""The release security checks: the secrets scan finds real-looking secrets, permissions are checked, and the repository is clean."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from bot.core.config import AppConfig
from bot.risk.ceilings import SellerCeilings
from bot.risk.keys import StaticKeyProvider
from bot.risk.limits import profile_limits
from bot.risk.signing import write_signed_limits
from bot.runtime.stores import stores_for
from tools import security_check as sc

ROOT = Path(__file__).resolve().parents[2]


# ------------------------------------------------------------------------------ the secrets scan
@pytest.mark.parametrize(
    "line, rule",
    [
        ("key = '" + "sk-ant-" + "api03-" + "A1b2C3d4E5f6G7h8I9j0K1l2'", "anthropic-key"),
        ("-----BEGIN " + "OPENSSH PRIVATE KEY-----", "private-key"),
        ("aws = '" + "AKIA" + "ZZZZ1234ABCD5678'", "aws-access-key"),
        ("token = '" + "ghp_" + "a" * 36 + "'", "github-token"),
        (
            "bot = '" + "123456789" + ":" + "AAH_dqTcvCH1vGWJxfSeofSAs0K5PALDsaw" + "'",
            "telegram-bot-token",
        ),
        (
            "jwt = '"
            + "eyJhbGciOiJIUzI1NiJ9"
            + "."
            + "eyJzdWIiOiIxMjM0NTY3ODkwIn0"
            + "."
            + "dBjftJeZ4CVPmB92K27uhbUJU1p1r"
            + "'",
            "jwt",
        ),
        ('api_key: "' + "Zq8wLm3Xc9Rv2TnB7yUe4PaK" + '"', "assigned-secret"),
        (
            "password = '" + "correcthorsebatterystaple99" + "'",
            "assigned-secret",
        ),  # secret-scan: allow (a planted fake)
    ],
)
def test_real_looking_secrets_are_found(line: str, rule: str) -> None:
    findings = sc.scan_text(line, "x.py")
    assert [f.rule for f in findings][:1] == [rule], findings
    assert all(len(f.snippet) < 40 for f in findings)  # the finding itself never prints the secret


@pytest.mark.parametrize(
    "line",
    [
        "api_key = os.environ['API_KEY']",
        "api_key: ${BOT_API_KEY}",
        "password = '<your password here>'",  # secret-scan: allow (a planted fake)
        "token = 'example-token-aaaaaaaaaaaaaaaaaaaa'",
        "secret = 'changeme-changeme-changeme'",
        "api_key = 'sk-ant-" + "abcdefghijklmnopqrstuvwxyz' # secret-scan: allow (fake)",
        "the word password alone is fine",
        "key_id = 'short'",
    ],
)
def test_placeholders_references_and_marked_lines_are_not_findings(line: str) -> None:
    assert sc.scan_text(line, "x.py") == []


def test_a_planted_secret_in_a_file_is_reported_with_its_line(tmp_path: Path) -> None:
    folder = tmp_path / "repo"
    folder.mkdir()
    (folder / "config.yaml").write_text(
        "mode: live\nbroker_password: 'Zq8wLm3Xc9Rv2TnB7yUe4PaK'\n"  # secret-scan: allow (a planted fake)
    )
    (folder / "ok.py").write_text("x = 1\n")
    findings = sc.scan_paths([folder])
    assert [(f.line, f.rule) for f in findings] == [(2, "assigned-secret")]


def test_the_shipped_code_configuration_and_tests_contain_no_secrets() -> None:
    targets = [
        ROOT / name
        for name in (
            "bot",
            "tools",
            "tests",
            "deploy",
            "config.example.yaml",
            "pyproject.toml",
            "README.md",
            "mkdocs.yml",
        )
    ]
    findings = sc.scan_paths([t for t in targets if t.exists()])
    assert findings == [], "\n".join(str(f) for f in findings)


# ------------------------------------------------------------------------------ permissions
pytestmark_posix = pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")


@pytestmark_posix
def test_a_data_folder_made_by_the_bot_passes(tmp_path: Path) -> None:
    data, secrets = tmp_path / "data", tmp_path / "secrets"
    config = AppConfig(
        data_dir=data, secrets={"backends": ["docker"], "docker_secrets_dir": secrets}
    )  # type: ignore[arg-type]
    stores = stores_for(config)
    stores.limits_keys.get_key()
    stores.token_keys.get_key()
    stores.totp.set("owner", b"\x01" * 20)
    stores.write_secret("broker.api_key", "value")
    write_signed_limits(
        profile_limits("balanced"),
        data / "risk_limits.yaml",
        StaticKeyProvider(b"L" * 32),
        SellerCeilings.product_maximums(),
    )
    data.chmod(0o700)
    secrets.chmod(0o700)
    assert sc.check_permissions(data, secrets) == []


@pytestmark_posix
def test_loose_permissions_are_each_reported(tmp_path: Path) -> None:
    data, secrets = tmp_path / "data", tmp_path / "secrets"
    (data / "keys").mkdir(parents=True)
    secrets.mkdir()
    key = data / "keys" / "limits-hmac"
    key.write_text("k")
    key.chmod(0o644)
    (data / "keys").chmod(0o755)
    limits = data / "risk_limits.yaml"
    limits.write_text("profile: balanced")
    limits.chmod(0o666)
    broker = secrets / "kite.api_key"
    broker.write_text("v")
    broker.chmod(0o640)
    data.chmod(0o777)
    text = "\n".join(sc.check_permissions(data, secrets))
    for needle in (
        "key folder",
        "key file",
        "risk_limits.yaml can be written",
        "secret file",
        "data folder",
    ):
        assert needle in text, text
    assert stat.S_IMODE(key.stat().st_mode) == 0o644  # the check reports; it never changes anything


# ------------------------------------------------------------------------------ tools that need the environment
def test_a_check_that_could_not_run_is_never_reported_as_a_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sc.shutil, "which", lambda name: None)
    for result in (sc.dependency_audit(), sc.static_analysis()):
        assert result.ran is False and result.ok is False
    assert sc.main(["static"]) == 1


def test_the_command_line_exit_status_follows_the_findings(tmp_path: Path) -> None:
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "a.py").write_text("x = 1\n")
    assert sc.main(["secrets", str(clean)]) == 0
    dirty = tmp_path / "dirty"
    dirty.mkdir()
    (dirty / "a.py").write_text(
        "password = 'Zq8wLm3Xc9Rv2TnB7yUe4PaKqq'\n"  # secret-scan: allow (a planted fake)
    )  # secret-scan: allow (a planted fake)
    assert sc.main(["secrets", str(dirty)]) == 1
    assert sc.main([]) == 2

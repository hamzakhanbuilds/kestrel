"""``bot update``: the command-line side of signed releases."""

from __future__ import annotations

import argparse
import hashlib
import io
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bot.interfaces.cli import Cli
from bot.runtime import cli_update, update_cmd
from tools.seller import signing as sg

PAYLOAD = b"release-bytes" * 50


@pytest.fixture
def seller() -> sg.KeyPair:
    return sg.generate_keypair()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seller: sg.KeyPair) -> Path:
    monkeypatch.setenv("BOT__DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(update_cmd, "load_trusted_keys", lambda: {seller.kid: seller.public})
    monkeypatch.setattr(update_cmd, "fetch_https", lambda url: PAYLOAD)
    monkeypatch.setattr(update_cmd, "_installed_version", lambda: "1.0.0")
    monkeypatch.setattr(
        update_cmd, "_live_positions", lambda data_dir: 0
    )  # a flat book, asked of the running bot
    return tmp_path


def write_manifest(
    tmp_path: Path, seller: sg.KeyPair, version: str = "1.1.0", **over: object
) -> Path:
    body: dict[str, object] = {
        "version": version,
        "released_at": datetime(2026, 10, 1, tzinfo=UTC).isoformat(),
        "changelog": "Fixes things.",
        "artifacts": [
            {
                "name": "bot.whl",
                "sha256": hashlib.sha256(PAYLOAD).hexdigest(),
                "size": len(PAYLOAD),
                "url": "https://d.example.com/bot.whl",
            }
        ],
        **over,
    }
    path = tmp_path / f"release-{version}.manifest"
    path.write_text(sg.sign_release(body, seller))
    return path


def run(action: str, tmp_path: Path, **over: object) -> tuple[int, str, str]:
    defaults = {
        "manifest": None,
        "reason": "test",
        "env_file": str(tmp_path / ".env"),
        "current_version": None,
        "yes_open_positions": False,
    }
    ns = argparse.Namespace(action=action, **{**defaults, **over})
    out, err = io.StringIO(), io.StringIO()
    return cli_update(ns, out, err), out.getvalue(), err.getvalue()


def test_check_stage_apply_rollback_end_to_end(env: Path, seller: sg.KeyPair) -> None:
    manifest = str(write_manifest(env, seller))
    code, out, err = run("check", env, manifest=manifest)
    assert code == 0 and "1.1.0" in out and "Fixes things." in out and "Newer" in out, err
    code, out, err = run("stage", env, manifest=manifest)
    assert code == 0 and "Nothing has changed yet" in out, err
    assert not (env / "data" / "updates" / "current").exists()
    code, out, err = run("apply", env, manifest=manifest)
    assert code == 0 and "Switched from 1.0.0 to 1.1.0" in out, err
    assert (env / "data" / "updates" / "current" / "bot.whl").read_bytes() == PAYLOAD
    code, out, err = run("history", env)
    assert code == 0 and "staged" in out and "applied" in out
    code, out, err = run("rollback", env, current_version="1.1.0")
    assert (
        code == 1 and "there is nothing to go back to" in err
    )  # the first release had no earlier link


def test_a_manifest_signed_by_another_key_is_refused(env: Path) -> None:
    manifest = write_manifest(env, sg.generate_keypair())
    code, out, err = run("check", env, manifest=str(manifest))
    assert code == 1 and "not trusted" in err and not out


def test_a_tampered_artifact_is_refused_at_stage(
    env: Path, seller: sg.KeyPair, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = str(write_manifest(env, seller))
    monkeypatch.setattr(update_cmd, "fetch_https", lambda url: PAYLOAD + b"!")
    code, _, err = run("stage", env, manifest=manifest)
    assert code == 1 and "does not match" in err


def test_apply_waits_while_the_running_bot_has_positions(
    env: Path, seller: sg.KeyPair, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = str(write_manifest(env, seller))
    assert run("stage", env, manifest=manifest)[0] == 0
    monkeypatch.setattr(update_cmd, "_live_positions", lambda data_dir: 3)
    code, _, err = run("apply", env, manifest=manifest)
    assert code == 1 and "3 live position(s) are open" in err
    assert not (env / "data" / "updates" / "current").exists()


def test_an_older_release_is_not_an_update(env: Path, seller: sg.KeyPair) -> None:
    code, out, err = run("check", env, manifest=str(write_manifest(env, seller, "0.9.0")))
    assert code == 1 and "Not newer" in out


def test_a_non_https_manifest_address_is_refused(env: Path) -> None:
    code, _, err = run("check", env, manifest="ftp://example.com/m")
    assert code == 1 and "https" in err
    code, _, err = run("check", env)
    assert code == 1 and "--manifest" in err


def test_the_command_is_wired_into_the_cli(env: Path) -> None:
    assert "update" in __import__("bot.interfaces.cli", fromlist=["IN_PROCESS"]).IN_PROCESS
    ns = Cli(client=None).parser().parse_args(["update", "check", "--manifest", "x"])  # type: ignore[arg-type]
    assert ns.action == "check" and ns.manifest == "x" and ns.yes_open_positions is False


def test_apply_refuses_when_the_running_bot_cannot_be_asked_unless_a_person_confirms(
    env: Path, seller: sg.KeyPair, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = str(write_manifest(env, seller))
    assert run("stage", env, manifest=manifest)[0] == 0
    monkeypatch.setattr(
        update_cmd, "_live_positions", lambda data_dir: None
    )  # no control socket reachable
    code, _, err = run("apply", env, manifest=manifest)
    assert code == 1 and "cannot tell whether positions are open" in err
    assert not (env / "data" / "updates" / "current").exists()
    code, out, err = run("apply", env, manifest=manifest, yes_open_positions=True)
    assert code == 0 and "Switched" in out, err

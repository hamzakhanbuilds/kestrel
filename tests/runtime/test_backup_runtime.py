"""Encrypted backups in the running bot and on the command line (gap G-02)."""

from __future__ import annotations

import io
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from bot.core.backup import list_backups, verify_backup
from bot.core.config import AppConfig
from bot.core.secrets import EnvSecrets
from tests.runtime.test_feeds_app import make_app

PASS = "correct horse battery staple"


def backup_app(tmp_path: Path, registry: Any, *, with_secret: bool = True) -> Any:
    secrets = EnvSecrets({"BOT_SECRET_BACKUP_PASSPHRASE": PASS} if with_secret else {})
    app, _ = make_app(
        tmp_path, registry, config={"backup": {"enabled": True, "keep": 2}}, secrets=secrets
    )
    return app


async def test_the_app_makes_an_encrypted_backup_of_its_databases(
    tmp_path: Path, registry: Any
) -> None:
    app = backup_app(tmp_path, registry)
    made = await app.backup_once()
    assert made is not None and made.parent == app.backup_directory()
    names = verify_backup(made, PASS)
    assert any(n.endswith(".db") for n in names)
    assert PASS.encode() not in made.read_bytes()


async def test_without_the_passphrase_nothing_is_backed_up_and_nothing_is_made(
    tmp_path: Path, registry: Any
) -> None:
    app = backup_app(tmp_path, registry, with_secret=False)
    assert await app.backup_once() is None
    assert not app.backup_directory().exists()


async def test_a_failing_backup_alerts_and_never_raises(tmp_path: Path, registry: Any) -> None:
    app = backup_app(tmp_path, registry)
    app.config = app.config.model_copy(update={"data_dir": tmp_path / "missing"})
    assert await app.backup_once() is None
    assert any(a.code == "runtime.backup_failed" for a in app.sink.alerts)


async def test_old_backups_are_pruned_to_the_configured_number(
    tmp_path: Path, registry: Any
) -> None:
    from datetime import timedelta  # noqa: PLC0415

    app = backup_app(tmp_path, registry)
    for _ in range(4):
        await app.backup_once()
        app.clock.advance(timedelta(days=1))  # type: ignore[attr-defined]
    assert len(list_backups(app.backup_directory())) == 2


def test_the_cli_creates_verifies_and_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse  # noqa: PLC0415

    import bot.core.config as config_mod  # noqa: PLC0415
    import bot.runtime.app as app_mod  # noqa: PLC0415
    from bot.runtime import cli_backup  # noqa: PLC0415

    data = tmp_path / "data"
    data.mkdir()
    con = sqlite3.connect(data / "live.db")
    con.execute("create table t (v)")
    con.execute("insert into t values (1)")
    con.commit()
    con.close()
    config = AppConfig(data_dir=data)
    monkeypatch.setattr(config_mod, "load_config", lambda *a, **k: config)
    monkeypatch.setattr(
        app_mod, "_secrets", lambda cfg: EnvSecrets({"BOT_SECRET_BACKUP_PASSPHRASE": PASS})
    )

    def run(action: str, file: str | None = None, **kw: Any) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        ns = argparse.Namespace(action=action, file=file, into=kw.get("into"), replace=False)
        return cli_backup(ns, out, err), out.getvalue(), err.getvalue()

    code, out, _ = run("create")
    assert code == 0
    file = out.strip()
    assert run("list")[1].count("bot-backup-") == 1
    assert run("verify", file)[0] == 0
    restored = tmp_path / "restored"
    assert run("restore", file, into=str(restored))[0] == 0
    assert (restored / "live.db").exists()
    code, _, err = run("restore", file)  # over the live data dir without --replace
    assert code == 1 and "already exist" in err
    (data / "control.sock").write_text("")
    code, _, err = run("restore", file)
    assert code == 1 and "running" in err

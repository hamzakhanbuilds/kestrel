"""The pieces the Windows app needs: the loopback control channel and the desktop launcher."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from bot import desktop
from bot.interfaces import control_socket
from bot.interfaces.control_socket import ControlClient, ControlServer, socket_path
from bot.interfaces.service import ControlError


@pytest.fixture
def loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(control_socket, "USE_LOOPBACK", True)


async def test_the_loopback_channel_needs_the_token(loopback: None, tmp_path: Path) -> None:
    path = socket_path(tmp_path)
    server = ControlServer(None, path, requests_per_minute=0)  # type: ignore[arg-type]
    await server.start()
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
        for token in ({}, {"token": "wrong"}, {"token": "é"}):
            reader, writer = await asyncio.open_connection("127.0.0.1", info["port"])
            writer.write(json.dumps({"op": "status", "args": {}, **token}).encode() + b"\n")
            assert json.loads(await reader.readline()) == {"ok": False, "error": "not allowed"}
            writer.close()
    finally:
        await server.stop()
    assert not path.exists()


def test_a_stale_loopback_file_says_the_bot_is_not_running(loopback: None, tmp_path: Path) -> None:
    path = tmp_path / "control.sock"
    path.write_text("not json", encoding="utf-8")
    with pytest.raises(ControlError, match="not running"):
        ControlClient(path, timeout=5).call("status")


def test_the_first_start_is_paper_and_an_existing_config_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bot.core.config import load_config

    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    desktop.prepare(home)
    config = load_config(env={})
    assert config.mode.value == "paper"
    assert (config.dashboard.enabled, config.dashboard.host) == (True, "127.0.0.1")
    (home / "config.yaml").write_text("mode: paper\n", encoding="utf-8")
    desktop.prepare(home)
    assert (home / "config.yaml").read_text(encoding="utf-8") == "mode: paper\n"


def test_the_app_keeps_its_data_in_the_users_own_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KESTREL_HOME", raising=False)
    monkeypatch.setattr(desktop.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\x\AppData\Local")
    assert desktop.app_home() == Path(r"C:\Users\x\AppData\Local") / "Kestrel"


def test_the_window_pins_only_the_bots_own_certificate(tmp_path: Path) -> None:
    from bot.interfaces.tls import ensure_self_signed_certificate

    cert, _ = ensure_self_signed_certificate(tmp_path / "a")
    other, _ = ensure_self_signed_certificate(tmp_path / "b")
    command = desktop.window_command("msedge", "https://127.0.0.1:8443/hamza", cert, tmp_path / "w")
    assert f"--ignore-certificate-errors-spki-list={desktop.certificate_pin(cert)}" in command
    assert desktop.certificate_pin(cert) != desktop.certificate_pin(other)
    assert not any(a == "--ignore-certificate-errors" for a in command)

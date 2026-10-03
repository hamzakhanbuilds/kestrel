"""The machine fingerprint a license is bound to, and the command that shows it (BUG-028)."""

from __future__ import annotations

import argparse
import io
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.licensing import machine
from bot.licensing.machine import fingerprint_of, machine_fingerprint, raw_machine_id
from bot.runtime import cli_fingerprint


@pytest.fixture(autouse=True)
def no_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BOT_MACHINE_ID", raising=False)


def test_the_fingerprint_is_a_stable_salted_hash_that_hides_the_id() -> None:
    fp = fingerprint_of("ABC-123")
    assert fp == fingerprint_of(" abc-123 ") and len(fp) == 32 and "abc" not in fp
    assert fp != fingerprint_of("abc-124")


def test_an_explicit_machine_id_wins_everywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_MACHINE_ID", "host-id-from-the-installer")
    assert raw_machine_id() == "host-id-from-the-installer"
    assert machine_fingerprint() == fingerprint_of("host-id-from-the-installer")


def test_linux_reads_the_machine_id_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ident = tmp_path / "machine-id"
    ident.write_text("deadbeef\n")
    monkeypatch.setattr(machine.platform, "system", lambda: "Linux")
    real_path = machine.Path
    monkeypatch.setattr(
        machine, "Path", lambda p: ident if p == "/etc/machine-id" else real_path(p)
    )
    assert raw_machine_id() == "deadbeef"


def test_macos_reads_the_platform_uuid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine.platform, "system", lambda: "Darwin")
    out = '    "IOPlatformUUID" = "11111111-2222-3333-4444-555555555555"\n'
    monkeypatch.setattr(machine.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=out))
    assert raw_machine_id() == "11111111-2222-3333-4444-555555555555"


def test_macos_without_ioreg_has_no_id_rather_than_a_guess(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine.platform, "system", lambda: "Darwin")

    def boom(*a: object, **k: object) -> None:
        raise subprocess.SubprocessError("no ioreg")

    monkeypatch.setattr(machine.subprocess, "run", boom)
    assert raw_machine_id() is None and machine_fingerprint() is None


def test_windows_reads_the_machine_guid(monkeypatch: pytest.MonkeyPatch) -> None:
    class Key:
        def __enter__(self) -> Key:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    fake = SimpleNamespace(
        HKEY_LOCAL_MACHINE=0, KEY_READ=1, KEY_WOW64_64KEY=2,
        OpenKey=lambda *a, **k: Key(), QueryValueEx=lambda key, name: ("guid-1234", 1),
    )  # fmt: skip
    monkeypatch.setattr(machine.platform, "system", lambda: "Windows")
    monkeypatch.setattr(machine.importlib, "import_module", lambda name: fake)
    assert raw_machine_id() == "guid-1234"


def test_an_unknown_system_has_no_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine.platform, "system", lambda: "Plan9")
    assert raw_machine_id() is None


def test_the_fingerprint_command_prints_what_the_seller_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BOT_MACHINE_ID", "my-computer")
    out, err = io.StringIO(), io.StringIO()
    assert cli_fingerprint(argparse.Namespace(), out, err) == 0
    assert (
        out.getvalue().startswith(f"Machine fingerprint: {fingerprint_of('my-computer')}")
        and err.getvalue() == ""
    )
    assert "my-computer" not in out.getvalue()


def test_the_fingerprint_command_explains_when_there_is_no_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(machine.platform, "system", lambda: "Plan9")
    out, err = io.StringIO(), io.StringIO()
    assert cli_fingerprint(argparse.Namespace(), out, err) == 1
    assert "BOT_MACHINE_ID" in err.getvalue() and out.getvalue() == ""


def test_the_command_is_wired_into_the_cli() -> None:
    from bot.interfaces.cli import IN_PROCESS, Cli  # noqa: PLC0415

    assert "fingerprint" in IN_PROCESS
    assert Cli(client=None).parser().parse_args(["fingerprint"]).command == "fingerprint"  # type: ignore[arg-type]

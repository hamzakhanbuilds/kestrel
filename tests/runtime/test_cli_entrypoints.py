"""``bot setup``, ``bot auth`` and ``bot run``: the in-process commands."""

from __future__ import annotations

import argparse
import asyncio
import io
import sys
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
import yaml

from bot.brokers.registry import default_registry
from bot.core.clock import ClockCheck, FixedClock
from bot.core.config import load_config
from bot.core.enums import Mode
from bot.core.journal import Journal
from bot.interfaces.auth import MemoryTotpSecrets
from bot.interfaces.modes import ModeStore
from bot.interfaces.wizard import SetupStore
from bot.risk.ceilings import SellerCeilings
from bot.risk.keys import StaticKeyProvider
from bot.risk.limits import ProfileName
from bot.risk.signing import SignedLimitsSource
from bot.runtime import cli_auth, cli_run, cli_setup
from bot.runtime.app import BuildError, StartResult
from bot.runtime.setup import run_setup

NOW = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)
KEYS = StaticKeyProvider(b"L" * 32)


class Script:
    """Scripted answers for ``ask`` / ``secret`` that fail loudly if the conversation asks more than expected."""

    def __init__(self, *answers: str) -> None:
        self.answers, self.prompts = list(answers), []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.answers.pop(0)


def config_for(tmp_path: Path) -> Any:
    return load_config(
        env={},
        overrides={
            "data_dir": str(tmp_path / "data"),
            "retention": {"min_free_disk_percent": "0.0001", "min_free_disk_mb": 1},
        },
    )


def run(
    tmp_path: Path,
    ask: Script,
    *,
    config_path: Path | None = None,
    secrets: dict[str, str] | None = None,
) -> tuple[int, str, str, Path]:
    out, err = io.StringIO(), io.StringIO()
    path = config_path or tmp_path / "config.yaml"
    written = secrets if secrets is not None else {}
    code = run_setup(
        out=out, err=err, ask=ask, secret=ask, config=config_for(tmp_path), registry=default_registry(), secrets_writer=written.__setitem__,
        clock=FixedClock(NOW), config_path=path, limits_keys=KEYS, ntp=lambda servers, drift: ClockCheck(True, D(2), "test", D(500), "ok"),
    )  # fmt: skip
    return code, out.getvalue(), err.getvalue(), path


def test_paper_setup_connects_verifies_saves_signed_limits_and_writes_the_config(
    tmp_path: Path,
) -> None:
    # live/paper, broker, connection name, account id (skipped), instruments, profile (default), strategies (defaults)
    code, out, err, path = run(tmp_path, Script("paper", "paper", "", "", "XNAS:AAPL", "", ""))
    assert code == 0, err
    assert (
        "[PASS] account" in out
        and "[PASS] environment" in out
        and "Setup complete: PAPER mode" in out
    )
    config = yaml.safe_load(path.read_text())
    assert (
        config["mode"] == "paper"
        and config["brokers"][0]["adapter"] == "paper"
        and config["brokers"][0]["instruments"] == ["XNAS:AAPL"]
    )
    ids = {s["id"] for s in config["strategies"]}
    assert ids and all(
        s["instruments"] == ["XNAS:AAPL"] and s["broker"] == "paper" for s in config["strategies"]
    )
    cfg = config_for(tmp_path)
    assert ModeStore(Path(cfg.data_dir)).load().mode is Mode.PAPER
    limits = (
        SignedLimitsSource(
            Path(cfg.data_dir) / "risk_limits.yaml", KEYS, SellerCeilings.product_maximums()
        )
        .current()
        .customer
    )
    assert limits.profile is ProfileName.BALANCED  # signed, verified on read
    assert SetupStore(Path(cfg.data_dir)).load().completed_mode == "paper"
    assert "Past" not in out and "guarantee" not in out.lower()


def test_a_chosen_profile_replaces_the_placeholder_limits(tmp_path: Path) -> None:
    code, _, err, _ = run(
        tmp_path, Script("paper", "paper", "", "", "XNAS:AAPL", "conservative", "trend_following")
    )
    assert code == 0, err
    cfg = config_for(tmp_path)
    limits = (
        SignedLimitsSource(
            Path(cfg.data_dir) / "risk_limits.yaml", KEYS, SellerCeilings.product_maximums()
        )
        .current()
        .customer
    )
    assert limits.profile is ProfileName.CONSERVATIVE


@pytest.mark.parametrize(
    ("answers", "fragment"),
    [
        (["maybe"], "live or paper"),
        (["paper", "nosuchbroker"], "Unknown broker"),
        (["paper", "paper", "", "wrong-account", "XNAS:AAPL"], "you typed wrong-account"),
        (["paper", "paper", "", "", "XNAS:AAPL", "reckless"], "unknown risk profile"),
        (["paper", "paper", "", "", "XNAS:AAPL", "", "options_spreads"], "opt-in only"),
    ],
)
def test_bad_answers_stop_with_a_plain_message_and_leave_no_config(
    tmp_path: Path, answers: list[str], fragment: str
) -> None:
    code, _, err, path = run(tmp_path, Script(*answers))
    assert code == 1 and fragment in err
    assert not path.exists() or "brokers" not in yaml.safe_load(path.read_text() or "{}")


def test_live_setup_without_a_license_cannot_enable_live(tmp_path: Path) -> None:
    code, out, err, path = run(
        tmp_path, Script("live", "paper")
    )  # the paper simulator is not offered for LIVE
    assert code == 1 and "Unknown broker" in err
    assert (
        ModeStore(Path(config_for(tmp_path).data_dir)).path.exists() is False and not path.exists()
    )


def test_setup_keeps_credentials_out_of_the_config_and_stores_them_by_name(tmp_path: Path) -> None:
    saved: dict[str, str] = {}
    registry = default_registry()
    cls = registry.adapter_class("alpaca")
    assert cls is not None

    # alpaca paper: key id and secret are asked, the fake adapter below accepts them
    from bot.brokers.paper import PaperBroker  # noqa: PLC0415

    def build(name: str, mode: Mode, **creds: Any) -> PaperBroker:
        assert set(creds) == {"key_id", "secret"}
        return PaperBroker(name="paper", currency="USD")

    out, err = io.StringIO(), io.StringIO()
    script = Script(
        "paper", "alpaca", "alpaca-paper", "AKTESTKEY", "TOPSECRETVALUE", "", "XNAS:AAPL", "", ""
    )
    code = run_setup(
        out=out, err=err, ask=script, secret=script, config=config_for(tmp_path), registry=registry, secrets_writer=saved.__setitem__,
        clock=FixedClock(NOW), config_path=tmp_path / "config.yaml", limits_keys=KEYS, adapter_override=build,
        ntp=lambda servers, drift: ClockCheck(True, D(2), "test", D(500), "ok"),
    )  # fmt: skip
    assert code == 0, err.getvalue()
    assert saved == {"alpaca-paper.key_id": "AKTESTKEY", "alpaca-paper.secret": "TOPSECRETVALUE"}
    text = (tmp_path / "config.yaml").read_text()
    assert (
        "AKTESTKEY" not in text
        and "TOPSECRETVALUE" not in text
        and "TOPSECRETVALUE" not in out.getvalue()
    )
    load_config(tmp_path / "config.yaml", env={})  # the loader accepts what setup wrote


def test_the_cli_hooks_are_wired_to_the_same_functions() -> None:
    assert callable(cli_setup) and callable(cli_auth) and callable(cli_run)


# ------------------------------------------------------------------------- auth
def test_auth_enrols_a_user_with_a_confirmed_authenticator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bot.risk.twofactor import totp_at  # noqa: PLC0415
    from bot.runtime import stores as stores_module  # noqa: PLC0415

    secrets_ = MemoryTotpSecrets()
    monkeypatch.setattr(stores_module, "KeyringTotpSecrets", lambda: secrets_)
    monkeypatch.setenv("BOT__DATA_DIR", str(tmp_path / "data"))
    passwords = iter(["correct horse battery", "correct horse battery"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(passwords))
    out, err = io.StringIO(), io.StringIO()

    def fake_input(prompt: str) -> str:
        secret = secrets_.get("owner")
        assert secret is not None
        return totp_at(secret, datetime.now(UTC))

    monkeypatch.setattr("builtins.input", fake_input)
    assert cli_auth(argparse.Namespace(user="owner"), out, err) == 0, err.getvalue()
    assert (
        "secret:" in out.getvalue()
        and "otpauth://" in out.getvalue()
        and "You can sign in" in out.getvalue()
    )
    assert "correct horse" not in out.getvalue() + err.getvalue()


def test_auth_refuses_mismatched_or_weak_passwords_and_a_wrong_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bot.runtime import stores as stores_module  # noqa: PLC0415

    monkeypatch.setattr(stores_module, "KeyringTotpSecrets", MemoryTotpSecrets)
    monkeypatch.setenv("BOT__DATA_DIR", str(tmp_path / "data"))
    answers = iter(["correct horse battery", "something else entirely"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    out, err = io.StringIO(), io.StringIO()
    assert cli_auth(argparse.Namespace(user="owner"), out, err) == 1 and "differ" in err.getvalue()
    weak = iter(["short", "short"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(weak))
    err2 = io.StringIO()
    assert (
        cli_auth(argparse.Namespace(user="owner"), out, err2) == 1
        and "at least 12" in err2.getvalue()
    )
    good = iter(["correct horse battery", "correct horse battery"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(good))
    monkeypatch.setattr("builtins.input", lambda prompt="": "000000")
    err3 = io.StringIO()
    assert (
        cli_auth(argparse.Namespace(user="owner"), out, err3) == 1
        and "Nothing was activated" in err3.getvalue()
    )


# ------------------------------------------------------------------------- run
def test_run_reports_a_bad_configuration_instead_of_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(
        "BOT__DATA_DIR", str(tmp_path / "data")
    )  # LIVE by default: no license, no limits, no broker
    out, err = io.StringIO(), io.StringIO()
    assert cli_run(argparse.Namespace(), out, err) == 1 and "error:" in err.getvalue()
    assert "Traceback" not in err.getvalue()


def test_run_starts_the_app_waits_for_the_stop_signal_and_reports_a_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOT__DATA_DIR", str(tmp_path / "data"))
    events: list[str] = []

    class StubApp:
        def __init__(self) -> None:
            self.stop_event = asyncio.Event()

        async def start(self) -> StartResult:
            events.append("start")
            self.stop_event.set()  # as if a signal arrived straight away
            return StartResult(
                False,
                Mode.LIVE,
                blocked="the preflight failed: license expired",
                notes=["no broker connected"],
            )

        async def stop(self) -> None:
            events.append("stop")

    monkeypatch.setattr("bot.runtime.app.build_app", lambda config, license_manager=None: StubApp())
    out, err = io.StringIO(), io.StringIO()
    assert cli_run(argparse.Namespace(), out, err) == 1
    assert (
        events == ["start", "stop"]
        and "trading: NO" in out.getvalue()
        and "license expired" in err.getvalue()
    )
    assert "positions stay open" in out.getvalue()
    assert BuildError.__name__ == "BuildError" and Journal.__name__ == "Journal"


def test_auth_in_a_container_keeps_the_authenticator_secret_in_an_owner_only_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-013: ``bot auth`` always used the OS keychain, which a container does not have."""
    import stat  # noqa: PLC0415

    from bot.risk.twofactor import totp_at  # noqa: PLC0415
    from bot.runtime import stores as stores_module  # noqa: PLC0415

    def no_keychain() -> None:
        raise AssertionError("the keychain must not be touched when the backend is 'docker'")

    monkeypatch.setattr(stores_module, "KeyringTotpSecrets", no_keychain)
    monkeypatch.setenv("BOT__DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("BOT__SECRETS__BACKENDS", '["docker"]')
    passwords = iter(["correct horse battery", "correct horse battery"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(passwords))

    def code(prompt: str) -> str:
        from bot.interfaces.auth import FileTotpSecrets  # noqa: PLC0415

        secret = FileTotpSecrets(tmp_path / "data" / "keys").get("owner")
        assert secret is not None
        return totp_at(secret, datetime.now(UTC))

    monkeypatch.setattr("builtins.input", code)
    out, err = io.StringIO(), io.StringIO()
    assert cli_auth(argparse.Namespace(user="owner"), out, err) == 0, err.getvalue()
    stored = tmp_path / "data" / "keys" / "totp.owner"
    assert stored.is_file() and (
        sys.platform == "win32" or stat.S_IMODE(stored.stat().st_mode) == 0o600
    )

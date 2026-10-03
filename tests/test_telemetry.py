"""Telemetry is opt-in, allow-listed, and can never disturb trading."""

from __future__ import annotations

import argparse
import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bot.core.clock import FixedClock
from bot.core.config import AppConfig
from bot.runtime import cli_telemetry
from bot.telemetry import TelemetryReporter, build_payload, crash_signature

NOW = datetime(2026, 10, 1, 12, tzinfo=UTC)


def reporter(tmp_path: Path, sent: list[tuple[str, bytes]], **over: object) -> TelemetryReporter:
    fields: dict[str, object] = {
        "enabled": True,
        "endpoint": "https://collect.example.com/v1",
        "interval": timedelta(hours=24),
        "state_file": tmp_path / "telemetry_state.json",
        "clock": FixedClock(NOW),
        "version": lambda: "1.0.0",
        "adapters": lambda: ["zerodha", "alpaca"],
        "alert_codes": lambda: ["oms.unprotected", "oms.unprotected", "runtime.clock_drift"],
        "post": lambda url, body: sent.append((url, body)),
    }
    fields.update(over)
    return TelemetryReporter(**fields)  # type: ignore[arg-type]


def test_it_is_off_by_default() -> None:
    config = AppConfig()
    assert config.telemetry.enabled is False and config.telemetry.endpoint is None


@pytest.mark.parametrize(
    "over",
    [
        {"enabled": False},
        {"endpoint": None},
        {"endpoint": ""},
        {"endpoint": "http://collect.example.com"},
    ],
)
def test_nothing_is_sent_or_stored_unless_enabled_and_an_https_endpoint_is_set(
    tmp_path: Path, over: dict[str, object]
) -> None:
    sent: list[tuple[str, bytes]] = []
    r = reporter(tmp_path, sent, **over)
    assert r.active() is False and r.send_if_due() is False
    assert sent == [] and not (tmp_path / "telemetry_state.json").exists()


def test_a_report_is_sent_once_per_interval(tmp_path: Path) -> None:
    sent: list[tuple[str, bytes]] = []
    clock = FixedClock(NOW)
    r = reporter(tmp_path, sent, clock=clock)
    assert r.send_if_due() is True and len(sent) == 1
    assert r.send_if_due() is False  # not due yet
    clock.advance(timedelta(hours=25))
    assert r.send_if_due() is True and len(sent) == 2


def test_the_payload_is_exactly_the_allow_listed_fields(tmp_path: Path) -> None:
    sent: list[tuple[str, bytes]] = []
    reporter(tmp_path, sent).send_if_due()
    body = json.loads(sent[0][1])
    assert set(body) == {"schema", "version", "platform", "adapters", "alert_codes", "crashes"}
    assert body["adapters"] == ["alpaca", "zerodha"]
    assert body["alert_codes"] == {"oms.unprotected": 2, "runtime.clock_drift": 1}


def test_free_text_cannot_travel_as_a_code_name_or_version() -> None:
    payload = build_payload(
        version="1.0.0 api_key=sk-secret",
        adapters=["zerodha", "acct 12345 password", "../../etc"],
        alert_codes={
            "oms.unprotected": 3,
            "failed for account AB1234 balance 1,000": 9,
            "Has.Capitals": 1,
            "ok.code": 0,
            "neg": -2,
        },
        crash_signatures=["0123456789abcdef", "not-a-hash", "AB1234 SECRET"],
    )
    text = json.dumps(payload)
    assert payload["version"] == "unknown"
    assert payload["adapters"] == ["zerodha"]
    assert payload["alert_codes"] == {"oms.unprotected": 3}
    assert payload["crashes"] == ["0123456789abcdef"]
    for forbidden in ("secret", "AB1234", "balance", "password", "etc"):
        assert forbidden.lower() not in text.lower()


def test_a_crash_signature_never_contains_the_message() -> None:
    try:
        raise RuntimeError("account AB1234 password hunter2")
    except RuntimeError as exc:
        signature = crash_signature(exc)
    assert len(signature) == 16 and "hunter2" not in signature and "AB1234" not in signature
    try:
        raise RuntimeError("a different message")
    except RuntimeError as other:
        assert crash_signature(other) == signature  # same place and kind, same signature


def test_a_failing_endpoint_never_disturbs_the_bot_and_is_retried(tmp_path: Path) -> None:
    calls: list[int] = []

    def broken(url: str, body: bytes) -> None:
        calls.append(1)
        raise OSError("network is down")

    r = reporter(tmp_path, [], post=broken)
    assert r.send_if_due() is False  # swallowed
    assert not (tmp_path / "telemetry_state.json").exists()  # not marked as sent
    assert r.send_if_due() is False and len(calls) == 2  # tries again next time


def test_a_collector_that_raises_is_swallowed(tmp_path: Path) -> None:
    def boom() -> list[str]:
        raise RuntimeError("alert store unreadable")

    assert reporter(tmp_path, [], alert_codes=boom).send_if_due() is False


def test_preview_shows_what_would_be_sent_and_sends_nothing(tmp_path: Path) -> None:
    sent: list[tuple[str, bytes]] = []
    text = reporter(tmp_path, sent, enabled=False).preview()
    assert json.loads(text)["adapters"] == ["alpaca", "zerodha"] and sent == []


def test_the_cli_preview_and_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT__DATA_DIR", str(tmp_path))
    out, err = io.StringIO(), io.StringIO()
    assert cli_telemetry(argparse.Namespace(action="status"), out, err) == 0
    assert "OFF" in out.getvalue() and "Nothing leaves this machine" in out.getvalue()
    out = io.StringIO()
    assert cli_telemetry(argparse.Namespace(action="preview"), out, err) == 0
    assert '"schema": 1' in out.getvalue()
    monkeypatch.setenv("BOT__TELEMETRY__ENABLED", "true")
    monkeypatch.setenv("BOT__TELEMETRY__ENDPOINT", "https://collect.example.com/v1")
    out = io.StringIO()
    assert cli_telemetry(argparse.Namespace(action="status"), out, err) == 0
    assert "ON" in out.getvalue()


def test_the_privacy_notice_matches_what_the_code_sends() -> None:
    notice = (Path(__file__).resolve().parents[1] / "PRIVACY.md").read_text(encoding="utf-8")
    assert "opt-in only" in notice.lower()
    for field in ("product version", "platform", "adapter names", "error codes", "crash"):
        assert field in notice.lower()

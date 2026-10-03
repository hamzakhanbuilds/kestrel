"""Configuration layering, LIVE default, per-mode isolation, and secrets hygiene."""

from __future__ import annotations

import io
import json
import os
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from bot.core.clock import check_clock, measure_drift_ms
from bot.core.config import AppConfig, ConfigError, LoggingConfig, load_config
from bot.core.dataio import parse_json, parse_yaml
from bot.core.disk import check_disk_space, check_writable, dir_size_bytes
from bot.core.enums import Mode
from bot.core.logging import cleanup_old_logs, configure_logging, get_logger
from bot.core.secrets import (
    ChainSecrets,
    DockerSecrets,
    EnvSecrets,
    MissingSecretError,
    Secret,
    redact_text,
    redact_value,
)


class TestConfigLayers:
    def test_live_is_the_shipped_default(self) -> None:
        assert load_config(env={}, path=None).mode is Mode.LIVE
        assert AppConfig().mode is Mode.LIVE

    def test_defaults_then_file_then_env(self, tmp_path: Path) -> None:
        cfg_file = tmp_path / "config.yaml"
        cfg_file.write_text(
            "mode: paper\nbase_currency: INR\nmarket_data:\n  stale_quote_seconds: 3\n"
        )
        cfg = load_config(cfg_file, env={"BOT__BASE_CURRENCY": "EUR"})
        assert cfg.mode is Mode.PAPER  # file beats default
        assert cfg.base_currency == "EUR"  # env beats file
        assert cfg.market_data.stale_quote_seconds == D(3)
        assert cfg.market_data.future_quote_tolerance_seconds == D(2)  # untouched default

    def test_env_nesting_and_json_values(self) -> None:
        cfg = load_config(
            env={
                "BOT__MARKET_DATA__STALE_QUOTE_OVERRIDES": '{"XNSE": 2.5}',
                "BOT__CLOCK__NTP_SERVERS": '["a.example", "b.example"]',
                "UNRELATED": "x",
            }
        )
        assert cfg.market_data.stale_quote_overrides == {"XNSE": D("2.5")}
        assert cfg.clock.ntp_servers == ("a.example", "b.example")
        assert cfg.stale_quote_seconds_for("xnse") == D("2.5")
        assert cfg.stale_quote_seconds_for("XNYS") == D(5)

    def test_typos_are_errors_not_silent_defaults(self) -> None:
        with pytest.raises(ConfigError):
            load_config(env={"BOT__RISK_PER_TRADE": "5"})
        with pytest.raises(ConfigError):
            load_config(env={"BOT__MODE": "yolo"})

    def test_missing_explicit_file(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError):
            load_config(tmp_path / "nope.yaml", env={})

    def test_secrets_in_config_file_rejected(self, tmp_path: Path) -> None:
        for body in [
            "api_key: abc\n",
            "database:\n  password: x\n",
            "telegram_token: t\n",
            "x:\n  - secret: s\n",
        ]:
            f = tmp_path / "config.yaml"
            f.write_text(body)
            with pytest.raises(ConfigError, match="secret"):
                load_config(f, env={})

    def test_secrets_section_name_is_not_flagged(self, tmp_path: Path) -> None:
        f = tmp_path / "config.yaml"
        f.write_text("secrets:\n  keyring_service: my-bot\n  docker_secrets_dir: /run/secrets\n")
        assert load_config(f, env={}).secrets.keyring_service == "my-bot"


class TestModeIsolation:
    def test_each_mode_has_its_own_database(self, tmp_path: Path) -> None:
        cfg = load_config(env={}, overrides={"data_dir": str(tmp_path)})
        paths = {m: cfg.db_path(m) for m in Mode}
        assert paths[Mode.LIVE].name == "live.db" and paths[Mode.PAPER].name == "paper.db"
        assert len(set(paths.values())) == len(Mode)
        assert len({cfg.database_url(m) for m in Mode}) == len(Mode)

    def test_postgres_requires_mode_placeholder(self) -> None:
        with pytest.raises(ConfigError):
            load_config(env={}, overrides={"database": {"backend": "postgresql"}})
        with pytest.raises(ConfigError):
            load_config(
                env={},
                overrides={
                    "database": {
                        "backend": "postgresql",
                        "postgres_url_template": "postgresql://h/bot",
                    }
                },
            )
        cfg = load_config(
            env={},
            overrides={
                "database": {
                    "backend": "postgresql",
                    "postgres_url_template": "postgresql+psycopg://u@h/bot_{mode}",
                }
            },
        )
        assert cfg.database_url(Mode.PAPER).endswith("/bot_paper")
        assert cfg.database_url(Mode.LIVE).endswith("/bot_live")


class TestDataLoaders:
    def test_yaml_floats_become_decimals(self) -> None:
        data = parse_yaml("tick: 0.05\nsci: 1e-3\nint: 7\nunder: 1_000.5\n")
        assert data["tick"] == D("0.05") and isinstance(data["tick"], D)
        assert data["sci"] == D("0.001") and data["under"] == D("1000.5")
        assert data["int"] == 7

    def test_yaml_times_stay_strings_not_base60_ints(self) -> None:
        data = parse_yaml("open: 09:15\nclose: 15:30\nquoted: '09:15'\n")
        assert data == {"open": "09:15", "close": "15:30", "quoted": "09:15"}

    def test_yaml_norway_problem(self) -> None:
        data = parse_yaml("country: NO\nflag: yes\nreal: true\nother: False\n")
        assert data == {"country": "NO", "flag": "yes", "real": True, "other": False}

    def test_yaml_non_finite_not_numbers(self) -> None:
        assert parse_yaml("x: .inf\ny: .nan\n") == {"x": ".inf", "y": ".nan"}

    def test_json_decimals_and_nan_rejected(self) -> None:
        assert parse_json('{"a": 0.1}')["a"] == D("0.1")
        with pytest.raises(ValueError):
            parse_json('{"a": NaN}')


class TestSecret:
    def test_never_prints_its_value(self) -> None:
        s = Secret("hunter2-super-secret")
        for rendered in (str(s), repr(s), f"{s}", f"{s!s}", "%s" % s, format(s, ">30")):  # noqa: UP031
            assert "hunter2" not in rendered
        assert s.reveal() == "hunter2-super-secret"

    def test_not_in_model_dump_or_json(self, tmp_path: Path) -> None:
        cfg = load_config(
            env={},
            overrides={
                "database": {
                    "backend": "postgresql",
                    "postgres_url_template": "postgresql://u:pw-CANARY-123@h/b_{mode}",
                }
            },
        )
        assert "CANARY" not in json.dumps(cfg.model_dump(mode="json"))
        assert "CANARY" not in str(cfg.model_dump()) and "CANARY" not in repr(cfg)
        assert "CANARY" not in cfg.model_dump_json()
        assert "pw-CANARY-123" in cfg.database_url(Mode.LIVE)  # only via explicit reveal

    def test_immutable_unpicklable_constant_hash(self) -> None:
        import pickle

        s = Secret("abcdefghij")
        with pytest.raises(AttributeError):
            s._value = "x"  # type: ignore[misc]
        with pytest.raises(TypeError):
            pickle.dumps(s)
        assert hash(Secret("aaaaaaaa")) == hash(Secret("bbbbbbbb"))
        assert Secret("abcdefghij") == s and Secret("zzzzzzzzzz") != s

    def test_redaction_of_values_and_keys(self) -> None:
        s = Secret("canary-value-9876")
        assert redact_text("token is canary-value-9876 ok") == "token is ********** ok"
        scrubbed = redact_value(
            {
                "api_key": "x",
                "note": "see canary-value-9876",
                "n": {"password": "p", "ok": 1},
                "s": s,
            }
        )
        assert scrubbed["api_key"] == "**********" and "canary" not in scrubbed["note"]
        assert (
            scrubbed["n"] == {"password": "**********", "ok": 1} and scrubbed["s"] == "**********"
        )

    def test_providers(self, tmp_path: Path) -> None:
        (tmp_path / "fmp_api_key").write_text("file-secret-value\n")
        env = EnvSecrets({"BOT_SECRET_POLYGON_API_KEY": "env-secret-value"})
        chain = ChainSecrets([env, DockerSecrets(tmp_path)])
        assert chain.require("polygon_api_key").reveal() == "env-secret-value"
        assert chain.require("FMP_API_KEY").reveal() == "file-secret-value"
        with pytest.raises(MissingSecretError) as err:
            chain.require("NOPE")
        assert "BOT_SECRET_NOPE" in str(err.value)


class TestLoggingCanary:
    def test_secrets_never_reach_log_output_or_file(self, tmp_path: Path) -> None:
        canary = "CANARY-sk-live-0123456789"
        secret = Secret(canary)
        stream = io.StringIO()
        cfg = LoggingConfig(log_dir=tmp_path / "logs")
        configure_logging(cfg, Mode.PAPER, stream=stream)
        log = get_logger("test")
        log.info(
            "connecting",
            token=secret,
            api_key="whatever",
            header=f"Bearer {canary}",
            nested={"k": [canary]},
        )
        for handler in __import__("logging").getLogger("bot").handlers:
            handler.flush()
        text = stream.getvalue() + (tmp_path / "logs" / "paper.log").read_text()
        assert canary not in text and "whatever" not in text
        line = json.loads(stream.getvalue().strip().splitlines()[-1])
        assert line["mode"] == "paper" and line["event"] == "connecting" and line["level"] == "info"
        assert line["timestamp"].endswith("Z")

    def test_decimals_logged_exactly(self, tmp_path: Path) -> None:
        stream = io.StringIO()
        configure_logging(LoggingConfig(to_file=False), Mode.LIVE, stream=stream)
        get_logger().info("fill", price=D("189.350"))
        assert json.loads(stream.getvalue())["price"] == "189.350"

    def test_retention_cleanup(self, tmp_path: Path) -> None:
        old, new = tmp_path / "live.log.3", tmp_path / "live.log"
        old.write_text("x")
        new.write_text("x")
        past = time.time() - 40 * 86400
        os.utime(old, (past, past))
        removed = cleanup_old_logs(tmp_path, retention_days=30)
        assert removed == [old] and new.exists() and not old.exists()
        assert cleanup_old_logs(tmp_path / "missing", 30) == []
        future = datetime.now(UTC) + timedelta(days=60)
        assert cleanup_old_logs(tmp_path, 30, now=future) == [new]


class TestDiskAndClock:
    def test_disk_space_checks(self, tmp_path: Path) -> None:
        assert check_disk_space(tmp_path, min_free_mb=1, min_free_percent=D("0.0001")).ok
        bad = check_disk_space(tmp_path, min_free_mb=10**9)
        assert not bad.ok and "Free up space" in bad.detail
        assert check_disk_space(
            tmp_path / "not" / "there", min_free_mb=1, min_free_percent=D("0.0001")
        ).ok

    def test_writable_check(self, tmp_path: Path) -> None:
        assert check_writable(tmp_path / "sub").ok
        blocker = tmp_path / "file"
        blocker.write_text("x")
        assert not check_writable(blocker / "child").ok

    def test_dir_size(self, tmp_path: Path) -> None:
        (tmp_path / "a").write_bytes(b"12345")
        assert dir_size_bytes(tmp_path) == 5 and dir_size_bytes(tmp_path / "zz") == 0

    @staticmethod
    def _fake_ntp(offset_ms: int):  # type: ignore[no-untyped-def]
        def transport(server: str, timeout_s: int) -> tuple[int, bytes, int]:
            t1 = time.time_ns()
            server_now = t1 + offset_ms * 1_000_000  # server clock is ahead by offset_ms
            ntp_s = server_now // 1_000_000_000 + 2_208_988_800
            frac = ((server_now % 1_000_000_000) << 32) // 1_000_000_000
            packet = bytearray(48)
            packet[32:36] = ntp_s.to_bytes(4, "big")
            packet[36:40] = frac.to_bytes(4, "big")
            packet[40:44] = ntp_s.to_bytes(4, "big")
            packet[44:48] = frac.to_bytes(4, "big")
            return t1, bytes(packet), t1  # zero network delay

        return transport

    def test_drift_measurement_and_limit(self) -> None:
        drift = measure_drift_ms("x", transport=self._fake_ntp(120))
        assert abs(drift - D(120)) < D("0.01")
        ok = check_clock(["x"], D(500), transport=self._fake_ntp(120))
        assert ok.ok and ok.server == "x"
        bad = check_clock(["x"], D(500), transport=self._fake_ntp(-900))
        assert not bad.ok and "exceeds" in bad.detail

    def test_no_reachable_server_fails_closed(self) -> None:
        def boom(server: str, timeout_s: int) -> tuple[int, bytes, int]:
            raise OSError("network down")

        result = check_clock(["a", "b"], transport=boom)
        assert not result.ok and result.drift_ms is None and "a: network down" in result.detail


def test_example_config_loads_and_keeps_live_default() -> None:
    root = Path(__file__).resolve().parent.parent
    cfg = load_config(root / "config.example.yaml", env={})
    assert cfg.mode is Mode.LIVE and cfg.retention.audit_retention_days == 1825


def test_pattern_redaction_masks_credentials_that_were_never_registered() -> None:
    from bot.core.secrets import MASK, redact_secret_patterns  # noqa: PLC0415

    text = "api_key=sk-ant-abcdefghijklmnop then token: 123456789:ABCdefGHIjklMNOpqrSTUvwxYZ0123456789 and AKIAABCDEFGHIJKLMNOP"  # secret-scan: allow (fake credential: the test checks that redaction masks it)
    out = redact_secret_patterns(text)
    assert (
        "abcdefghijklmnop" not in out
        and "AKIAABCDEFGHIJKLMNOP" not in out  # secret-scan: allow (fake credential)
        and "ABCdefGHI" not in out
        and MASK in out
    )
    assert redact_secret_patterns("plain status: all good") == "plain status: all good"
    block = "-----BEGIN PRIVATE KEY-----\nMIIBVgIBADANBg\n-----END PRIVATE KEY-----"  # secret-scan: allow (fake credential: the test checks that redaction masks it)
    assert "MIIBVg" not in redact_secret_patterns(block)

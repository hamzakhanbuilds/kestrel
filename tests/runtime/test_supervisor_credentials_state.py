"""Supervision, credential resolution and the runtime's small state stores."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from bot.brokers.registry import ADAPTER_CLASSES, AdapterRegistry, default_registry
from bot.core.clock import ClockCheck, FixedClock
from bot.core.config import BrokerSettings
from bot.core.enums import Timeframe
from bot.core.market import Bar, Quote
from bot.core.money import Money
from bot.core.orders import AccountSummary
from bot.core.secrets import EnvSecrets, Secret
from bot.licensing.errors import LicenseError
from bot.licensing.trusted_keys import load_trusted_keys
from bot.risk.alerts import MemoryAlertSink
from bot.runtime.credentials import (
    CredentialError,
    build_adapter_kwargs,
    credential_specs,
    secret_name,
)
from bot.runtime.state import AccountBook, BarStore, ClockState, QuoteBook
from bot.runtime.supervisor import Supervisor

NOW = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)


async def no_sleep(_: float) -> None:
    await asyncio.sleep(0)


# ------------------------------------------------------------------------- supervisor
async def test_a_crashing_task_is_alerted_and_restarted_with_growing_backoff() -> None:
    alerts, delays, runs = MemoryAlertSink(), [], []

    async def sleep(seconds: float) -> None:
        delays.append(seconds)
        await asyncio.sleep(0)

    sup = Supervisor(alerts, FixedClock(NOW), sleep=sleep, backoff_base=1, backoff_cap=4)

    async def flaky() -> None:
        runs.append(1)
        if len(runs) < 4:
            raise ConnectionError("feed dropped")
        await asyncio.sleep(3600)

    task = sup.spawn("feed", flaky)
    for _ in range(200):
        await asyncio.sleep(0)
        if len(runs) == 4:
            break
    assert runs == [1, 1, 1, 1] and delays == [1, 2, 4]  # exponential, capped
    status = sup.status()["feed"]
    assert (
        status.crashes == 3
        and status.restarts == 3
        and status.state == "running"
        and "ConnectionError" in (status.last_error or "")
    )
    assert alerts.codes().count("runtime.task_crashed") == 3 and sup.healthy()
    await sup.stop()
    assert task.done() and sup.status()["feed"].state == "stopped"


async def test_a_task_that_keeps_crashing_is_given_up_on_loudly() -> None:
    alerts = MemoryAlertSink()
    sup = Supervisor(alerts, FixedClock(NOW), sleep=no_sleep, max_crashes=3)

    async def always() -> None:
        raise RuntimeError("bug")

    task = sup.spawn("quotes", always)
    await asyncio.wait_for(task, timeout=2)
    status = sup.status()["quotes"]
    assert status.state == "gave_up" and status.crashes == 3 and not sup.healthy()
    assert "runtime.task_gave_up" in alerts.codes()


async def test_a_one_shot_task_finishing_is_not_a_crash_and_no_restart_means_no_restart() -> None:
    alerts, runs = MemoryAlertSink(), []
    sup = Supervisor(alerts, FixedClock(NOW), sleep=no_sleep)

    async def once() -> None:
        runs.append(1)

    await sup.spawn("job", once)
    assert sup.status()["job"].state == "done" and runs == [1] and alerts.codes() == []

    async def boom() -> None:
        raise ValueError("x")

    await sup.spawn("fragile", boom, restart=False)
    assert (
        sup.status()["fragile"].state == "gave_up" and "runtime.task_gave_up" not in alerts.codes()
    )


async def test_stop_cancels_everything_and_a_duplicate_name_is_refused() -> None:
    sup = Supervisor(MemoryAlertSink(), FixedClock(NOW), sleep=no_sleep)

    async def forever() -> None:
        await asyncio.sleep(3600)

    t1 = sup.spawn("a", forever)
    sup.spawn("b", forever)
    with pytest.raises(ValueError, match="already running"):
        sup.spawn("a", forever)
    await sup.stop()
    assert t1.done() and {s.state for s in sup.status().values()} == {"stopped"}


async def test_a_failing_alert_sink_never_takes_the_supervisor_down() -> None:
    class Broken:
        def emit(self, alert: object) -> None:
            raise OSError("disk full")

    sup = Supervisor(Broken(), FixedClock(NOW), sleep=no_sleep, max_crashes=2)  # type: ignore[arg-type]

    async def boom() -> None:
        raise RuntimeError("x")

    await asyncio.wait_for(sup.spawn("t", boom), timeout=2)
    assert sup.status()["t"].state == "gave_up"


# ------------------------------------------------------------------------- credentials
def test_every_builtin_adapter_class_can_be_found_and_read() -> None:
    reg = default_registry()
    assert set(ADAPTER_CLASSES) == set(reg.names)
    for name in reg.names:
        cls = reg.adapter_class(name)
        assert cls is not None, name
        credential_specs(cls)  # reading the constructor never fails
    custom = AdapterRegistry()
    custom.register("mine", lambda **kw: None)  # type: ignore[arg-type,return-value]
    assert custom.adapter_class("mine") is None and custom.adapter_class("alpaca") is None


def test_credentials_come_from_the_secrets_chain_by_name_and_options_from_the_config() -> None:
    reg = default_registry()
    setting = BrokerSettings(name="alpaca-live", adapter="alpaca", options={"feed": "sip"})
    env = EnvSecrets(
        {
            "BOT_SECRET_ALPACA_LIVE_KEY_ID": "AKXYZ",
            "BOT_SECRET_ALPACA_LIVE_SECRET": "very-secret-value",
        }
    )
    kwargs = build_adapter_kwargs(setting, reg, env)
    assert (
        kwargs["key_id"] == "AKXYZ"
        and isinstance(kwargs["secret"], Secret)
        and kwargs["secret"].reveal() == "very-secret-value"
    )
    assert (
        kwargs["feed"] == "sip" and "paper" not in kwargs
    )  # the registry derives paper from the mode
    assert "very-secret-value" not in repr(kwargs)


def test_missing_credentials_are_reported_by_name_without_values() -> None:
    reg = default_registry()
    env = EnvSecrets({"BOT_SECRET_ALPACA_LIVE_KEY_ID": "AKXYZ"})
    with pytest.raises(CredentialError) as err:
        build_adapter_kwargs(BrokerSettings(name="alpaca-live", adapter="alpaca"), reg, env)
    assert secret_name("alpaca-live", "secret") in str(err.value) and "AKXYZ" not in str(err.value)
    with pytest.raises(CredentialError, match="unknown option"):
        build_adapter_kwargs(
            BrokerSettings(name="a", adapter="alpaca", options={"nope": "1"}),
            reg,
            EnvSecrets({"BOT_SECRET_A_KEY_ID": "x", "BOT_SECRET_A_SECRET": "yyyyyyyy"}),
        )
    with pytest.raises(CredentialError, match="not a built-in"):
        custom = AdapterRegistry()
        custom.register("mine", lambda **kw: None)  # type: ignore[arg-type,return-value]
        build_adapter_kwargs(BrokerSettings(name="m", adapter="mine"), custom, EnvSecrets({}))


def test_option_values_are_converted_to_the_constructors_types() -> None:
    reg = default_registry()
    cls = reg.adapter_class("alpaca")
    assert cls is not None
    setting = BrokerSettings(
        name="a", adapter="alpaca", options={"extended_hours": "true", "guard_duplicates": "no"}
    )
    env = EnvSecrets({"BOT_SECRET_A_KEY_ID": "x", "BOT_SECRET_A_SECRET": "yyyyyyyy"})
    kwargs = build_adapter_kwargs(setting, reg, env)
    assert kwargs["extended_hours"] is True and kwargs["guard_duplicates"] is False


# ------------------------------------------------------------------------- trusted keys
def test_trusted_keys_load_from_the_package_and_the_environment_without_replacing(
    tmp_path: Path,
) -> None:
    import base64  # noqa: PLC0415

    raw = base64.b64encode(b"k" * 32).decode()
    packaged = tmp_path / "public_keys.json"
    packaged.write_text(json.dumps({"seller-1": raw}))
    other = base64.b64encode(b"o" * 32).decode()
    keys = load_trusted_keys(
        {"BOT_LICENSE_PUBLIC_KEYS": json.dumps({"seller-1": other, "seller-2": other})}, packaged
    )
    assert (
        keys["seller-1"] == b"k" * 32 and keys["seller-2"] == b"o" * 32
    )  # the environment adds keys, never replaces
    assert load_trusted_keys({}, tmp_path / "missing.json") == {}  # no keys: nothing is trusted
    with pytest.raises(LicenseError, match="32-byte"):
        load_trusted_keys(
            {"BOT_LICENSE_PUBLIC_KEYS": json.dumps({"x": base64.b64encode(b"short").decode()})},
            tmp_path / "none",
        )
    with pytest.raises(LicenseError, match="valid public key map"):
        load_trusted_keys({"BOT_LICENSE_PUBLIC_KEYS": "[1,2]"}, tmp_path / "none")


# ------------------------------------------------------------------------- state
def bar(day: int, close: str = "100") -> Bar:
    ts = NOW - timedelta(days=30 - day)
    return Bar(
        instrument_key="XNAS:AAPL",
        timeframe=Timeframe.D1,
        open=D(close),
        high=D(close) + 1,
        low=D(close) - 1,
        close=D(close),
        exchange_ts=ts,
        receive_ts=ts,
    )


def test_bar_store_deduplicates_orders_and_caps() -> None:
    store = BarStore(capacity=5)
    assert (
        store.add(bar(1)) and not store.add(bar(1)) and not store.add(bar(0))
    )  # replay and out of order are ignored
    assert store.seed("XNAS:AAPL", [bar(4), bar(2), bar(3), bar(2)]) == 3
    assert [b.exchange_ts for b in store.get("XNAS:AAPL")] == sorted(
        b.exchange_ts for b in store.get("XNAS:AAPL")
    )
    for d in range(5, 12):
        store.add(bar(d))
    assert (
        len(store.get("XNAS:AAPL")) == 5
        and store.last("XNAS:AAPL") == bar(11)
        and len(store.get("XNAS:AAPL", 2)) == 2
    )
    assert store.get("XNAS:NONE") == [] and store.last("XNAS:NONE") is None


def test_quote_book_keeps_only_newer_quotes_and_the_account_book_flags_unreconciled_adapters() -> (
    None
):
    quotes = QuoteBook()
    old = Quote(instrument_key="K", last=D(1), exchange_ts=NOW, receive_ts=NOW)
    new = Quote(
        instrument_key="K", last=D(2), exchange_ts=NOW + timedelta(seconds=1), receive_ts=NOW
    )
    quotes.update(new)
    quotes.update(old)
    assert quotes.get("K") == new and quotes.get("X") is None
    book = AccountBook()
    summary = AccountSummary(
        account_id="a", broker="b", equity=Money.of("10", "USD"), cash=Money.of("10", "USD"),
        margin_used=Money.of("0", "USD"), margin_available=Money.of("10", "USD"), as_of=NOW,
    )  # fmt: skip
    book.update("b", summary, NOW)
    (snap,) = book.snapshots({"b": True})
    assert snap.reconciled and snap.snapshot_at == NOW and book.adapters() == ["b"]
    assert (
        book.snapshots({})[0].reconciled is False
    )  # unknown reconciliation state is not "reconciled"
    assert (
        ClockState().check is None
        and ClockState(ClockCheck(True, D(1), "s", D(500), "ok"), NOW).check is not None
    )


def test_two_accounts_of_one_broker_use_their_own_credentials() -> None:
    """Multi-account (SPEC §16): the credentials are looked up by each entry's own name."""
    reg = default_registry()
    env = EnvSecrets(
        {
            "BOT_SECRET_ALPACA_MAIN_KEY_ID": "AK-MAIN",
            "BOT_SECRET_ALPACA_MAIN_SECRET": "secret-main",
            "BOT_SECRET_ALPACA_SECOND_KEY_ID": "AK-SECOND",
            "BOT_SECRET_ALPACA_SECOND_SECRET": "secret-second",
        }
    )
    main = build_adapter_kwargs(BrokerSettings(name="alpaca-main", adapter="alpaca"), reg, env)
    second = build_adapter_kwargs(BrokerSettings(name="alpaca-second", adapter="alpaca"), reg, env)
    assert (main["key_id"], main["secret"].reveal()) == ("AK-MAIN", "secret-main")
    assert (second["key_id"], second["secret"].reveal()) == ("AK-SECOND", "secret-second")

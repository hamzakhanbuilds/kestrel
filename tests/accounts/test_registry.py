"""The account model, registry, licence gate, migration and per-account instrument view (Task 9, Phase 1)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from bot.accounts import (
    Account,
    AccountError,
    AccountInstrumentMap,
    AccountRegistry,
    AccountStatus,
    Attestation,
)
from bot.core.config import BrokerSettings
from bot.core.enums import Mode
from bot.risk.state import MemoryStateStore
from tests.risk.harness import aapl

NOW = datetime(2026, 10, 19, 9, 0, tzinfo=UTC)


def allow(_entries):  # type: ignore[no-untyped-def]
    return None


def limit_to(n: int):  # type: ignore[no-untyped-def]
    return lambda entries: (
        None if len(entries) <= n else f"this license allows {n} account(s); upgrade to add more"
    )


def make(account_id: str = "main", broker: str = "alpaca", mode: Mode = Mode.LIVE, **kw) -> Account:  # type: ignore[no-untyped-def]
    attest = Attestation(who="Sam", at=NOW) if mode is Mode.LIVE else None
    return Account(
        account_id=account_id, broker=broker, display_name=account_id.title(), mode=mode,
        owner_attestation=kw.pop("owner_attestation", attest), created_at=NOW, **kw,
    )  # fmt: skip


def registry(check=allow, store=None, mode: Mode = Mode.LIVE) -> AccountRegistry:  # type: ignore[no-untyped-def]
    return AccountRegistry(
        store or MemoryStateStore(), mode=mode, license_check=check, now=lambda: NOW
    )


def test_a_live_account_needs_the_owners_attestation() -> None:
    with pytest.raises(ValidationError, match="attestation"):
        make(owner_attestation=None)
    assert make(mode=Mode.PAPER).owner_attestation is None


def test_only_live_and_paper_accounts_exist() -> None:
    with pytest.raises(ValidationError):
        Account(
            account_id="x", broker="alpaca", display_name="X", mode=Mode.BACKTEST, created_at=NOW
        )


def test_the_registry_persists_across_restarts() -> None:
    store = MemoryStateStore()
    first = registry(store=store)
    first.add(make("main"))
    first.assign_strategy("main", "trend", Decimal("0.5"))
    again = registry(store=store)
    assert [a.account_id for a in again.all()] == ["main"]
    assert again.get("main").strategy_assignments[0].weight == Decimal("0.5")


def test_two_accounts_at_the_same_broker_each_get_their_own_identity() -> None:
    r = registry()
    r.add(make("alpaca-a", "alpaca"))
    r.add(make("alpaca-b", "alpaca"))
    assert r.entries() == [("alpaca-a", "alpaca"), ("alpaca-b", "alpaca")]
    with pytest.raises(AccountError, match="already exists"):
        r.add(make("alpaca-a", "alpaca"))


def test_the_license_limit_is_enforced_in_the_registry_and_fails_closed() -> None:
    r = registry(limit_to(1))
    r.add(make("one"))
    with pytest.raises(AccountError, match="upgrade"):
        r.add(make("two"))
    assert len(r) == 1

    def unreadable(_entries):  # type: ignore[no-untyped-def]
        return "the license could not be read"

    with pytest.raises(AccountError, match="could not be read"):
        registry(unreadable).add(make("one"))


def test_re_enabling_a_disabled_account_counts_against_the_license() -> None:
    r = registry(limit_to(1))
    r.add(make("one"))
    r.set_status("one", AccountStatus.DISABLED)
    r.add(make("two"))  # the disabled one holds no connection
    with pytest.raises(AccountError, match="upgrade"):
        r.set_status("one", AccountStatus.CONNECTED)


def test_live_and_paper_never_mix_in_one_registry() -> None:
    r = registry(mode=Mode.LIVE)
    with pytest.raises(AccountError, match="never mix"):
        r.add(make("practice", "paper", mode=Mode.PAPER))


def test_strategy_assignments_and_routing() -> None:
    r = registry()
    r.add(make("a"))
    r.add(make("b"))
    r.assign_strategy("a", "trend", Decimal("0.6"))
    r.assign_strategy("b", "trend", Decimal(1))
    r.set_routing_tags("a", [" India ", "stocks", "india"])
    assert r.get("a").routing_tags == ("india", "stocks")
    assert [(a.account_id, w) for a, w in r.accounts_for_strategy("trend")] == [
        ("a", Decimal("0.6")),
        ("b", Decimal(1)),
    ]
    assert r.accounts_for_strategy("unassigned") == []  # a signal with no rule goes nowhere
    r.set_status("b", AccountStatus.DISABLED)
    assert [a.account_id for a, _ in r.accounts_for_strategy("trend")] == ["a"]
    with pytest.raises(ValidationError):
        r.assign_strategy("a", "trend", Decimal("1.5"))


def test_an_existing_single_broker_install_migrates_to_one_account() -> None:
    r = registry()
    brokers = [BrokerSettings(name="alpaca", adapter="alpaca")]
    created = r.adopt_configured(brokers, base_currency="USD")
    assert [a.account_id for a in created] == ["alpaca"]
    assert "migrated" in (created[0].owner_attestation.who if created[0].owner_attestation else "")
    assert (
        r.adopt_configured(brokers, base_currency="USD") == []
    )  # running it again changes nothing


def test_instruments_are_resolved_per_account_and_never_guessed() -> None:
    spec = aapl()
    other = spec.model_copy(update={"lot_size": Decimal(10), "tokens": {"zerodha": "123"}})
    m = AccountInstrumentMap({"a": [spec], "b": [other], "c": []}, broker_of={"b": "zerodha"})
    key = spec.instrument.key
    assert m.resolve(key, "a").available and m.resolve(key, "b").token == "123"
    c = m.resolve(key, "c")
    assert not c.available and "doesn't list" in (c.reason or "")
    assert not m.resolve(key, "missing").available
    assert any("lot size" in note for note in m.differences(key))


def test_routing_follows_assignments_and_tags_and_never_falls_back_to_a_default() -> None:
    r = registry()
    r.add(make("us"))
    r.add(make("india", broker="zerodha"))
    r.add(make("spare"))
    r.assign_strategy("us", "trend", Decimal("0.5"))
    r.assign_strategy("india", "trend")
    r.set_routing_tags("us", ["market:xnas", "market:xnys"])
    r.set_routing_tags("india", ["market:xnse"])
    assert r.route("trend", "XNAS", "equity") == [("us", Decimal("0.5"))]
    assert r.route("trend", "XNSE", "equity") == [("india", Decimal(1))]
    assert r.route("trend", "XLON", "equity") == []  # no rule matches: nowhere, not to "spare"
    assert r.route("unassigned", "XNAS", "equity") == []
    r.set_status("us", AccountStatus.TOKEN_EXPIRED)
    assert r.route("trend", "XNAS", "equity") == []  # an account that can't trade is not a target


def test_an_upgraded_install_keeps_each_strategy_where_it_was() -> None:
    r = registry()
    r.adopt_configured([BrokerSettings(name="alpaca", adapter="alpaca")], base_currency="USD")
    assert r.adopt_strategies([("trend", "alpaca"), ("trend", "alpaca"), ("x", "missing")]) == 1
    assert [a.account_id for a, _ in r.accounts_for_strategy("trend")] == ["alpaca"]

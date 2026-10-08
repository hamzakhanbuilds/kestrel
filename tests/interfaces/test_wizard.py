"""First-run wizard (TASK 4 A.3): the whole path against a paper account and a live-mode dry run, plus every refusal."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest

from bot.brokers.base import AuthError, BrokerAdapter, HealthStatus
from bot.brokers.paper import PaperBroker
from bot.core.clock import FixedClock
from bot.core.enums import Mode
from bot.core.journal import EventType, Journal
from bot.interfaces.disclosure import ACKNOWLEDGEMENT_PHRASE, RISK_DISCLOSURE, disclosure_hash
from bot.interfaces.modes import ModeController, ModeStore
from bot.interfaces.preflight import CheckStatus, PreflightInputs
from bot.interfaces.wizard import (
    FirstRunWizard,
    ManagerLicenseChecks,
    SetupStore,
    WizardError,
    WizardStep,
)
from bot.risk.ceilings import SellerCeilings
from bot.risk.keys import StaticKeyProvider
from bot.risk.limits import ProfileName
from bot.risk.signing import SignedLimitsSource, write_signed_limits

NOW = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)
KEY = StaticKeyProvider(b"k" * 32)


class _Licenses:
    def __init__(self) -> None:
        self.id: str | None = "acme-001"
        self.blocked_adapters: set[str] = set()
        self.blocked_strategies: set[str] = set()

    def license_id(self) -> str | None:
        return self.id

    def adapter_problem(self, name: str) -> str | None:
        return f"{name} is not included in this license" if name in self.blocked_adapters else None

    def strategy_allowed(self, strategy_id: str) -> bool:
        return strategy_id not in self.blocked_strategies


class _Live(PaperBroker):
    """A paper simulator standing in for a live-money broker (no ``paper`` flag): used for the live dry run."""


class _SandboxLive(PaperBroker):
    paper = True


class Rig:
    def __init__(self, tmp_path: Path, journal: Journal, good: PreflightInputs) -> None:
        self.tmp, self.journal, self.good = tmp_path, journal, good
        self.licenses = _Licenses()
        self.clock = FixedClock(NOW)
        self.modes = ModeStore(tmp_path)
        self.limits_path = tmp_path / "risk_limits.yaml"
        self.ceilings = SellerCeilings.product_maximums("acme-001")
        self.saved_credentials: list[tuple[str, dict[str, Any]]] = []
        self.currency = "USD"
        self.fail_connect = False
        self.preflight_ok = True

    def factory(self, name: str, *, live: bool, **credentials: Any) -> BrokerAdapter:
        if self.fail_connect:
            raise AuthError("invalid key")
        cls = _Live if live else _SandboxLive
        broker = cls(name=name, clock=self.clock, specs={}, currency=self.currency)
        return broker

    def inputs(self, name: str, adapter: BrokerAdapter, account_id: str) -> PreflightInputs:
        gate = self.good.license_gate if self.preflight_ok else (lambda: "license expired")
        return replace(
            self.good,
            adapters={name: adapter},
            expected_accounts={name: account_id},
            license_gate=gate,
        )

    def write_limits(self, limits: Any) -> None:
        write_signed_limits(limits, self.limits_path, KEY, self.ceilings)

    def wizard(self, controller: ModeController | None = None) -> FirstRunWizard:
        return FirstRunWizard(
            data_dir=self.tmp,
            clock=self.clock,
            journal=self.journal,
            mode_store=self.modes,
            adapter_factory=self.factory,
            preflight_inputs=self.inputs,
            limits_writer=self.write_limits,
            licenses=self.licenses,
            base_currency="USD",
            credential_saver=lambda n, c: self.saved_credentials.append((n, dict(c))),
            mode_controller=controller,
        )


@pytest.fixture
def rig(tmp_path: Path, paper_journal: Journal, good: PreflightInputs) -> Rig:
    return Rig(tmp_path, paper_journal, good)


async def _live_ready(rig: Rig, wizard: FirstRunWizard) -> None:
    checks = await wizard.connect_broker("alpaca", {"key_id": "AK", "secret": "S"}, live=True)
    assert not [c for c in checks if c.status is CheckStatus.FAIL], checks
    report = await wizard.run_preflight()
    assert report.passed, report.as_text()
    wizard.acknowledge(ACKNOWLEDGEMENT_PHRASE, user="owner")
    wizard.choose_profile()
    wizard.choose_strategies()


async def test_paper_path_end_to_end(rig: Rig) -> None:
    wizard = rig.wizard()
    assert wizard.next_step() is WizardStep.BROKER
    checks = await wizard.connect_broker("alpaca", {"key_id": "AK"}, live=False)
    assert all(c.status is not CheckStatus.FAIL for c in checks)
    limits = wizard.choose_profile()  # default: Balanced
    assert limits.profile is ProfileName.BALANCED
    chosen = wizard.choose_strategies(["trend_following", "mean_reversion"])
    result = await wizard.finish(go_live=False)
    assert result.mode is Mode.PAPER and rig.modes.load().mode is Mode.PAPER
    state = SetupStore(rig.tmp).load()
    assert state.completed_mode == "paper" and state.strategies == chosen
    assert (
        SignedLimitsSource(rig.limits_path, KEY, rig.ceilings).current().customer.profile
        is ProfileName.BALANCED
    )


async def test_live_dry_run_walks_the_whole_path_and_saves_nothing_final(rig: Rig) -> None:
    wizard = rig.wizard()
    await _live_ready(rig, wizard)
    result = await wizard.finish(go_live=True, dry_run=True)
    assert (
        result.mode is Mode.LIVE
        and result.dry_run
        and result.preflight is not None
        and result.preflight.passed
    )
    assert any("50%" in n for n in result.notes)  # the ramp-up is announced
    assert not rig.modes.path.exists() and SetupStore(rig.tmp).load().completed_at is None


async def test_going_live_sets_live_mode_and_records_the_acknowledgement(rig: Rig) -> None:
    wizard = rig.wizard()
    await _live_ready(rig, wizard)
    result = await wizard.finish(go_live=True)
    assert result.mode is Mode.LIVE and rig.modes.load().mode is Mode.LIVE
    state = SetupStore(rig.tmp).load()
    assert (
        state.acknowledged_at == NOW
        and state.license_id == "acme-001"
        and state.acknowledged_by == "owner"
    )
    assert state.disclosure_sha256 == disclosure_hash(RISK_DISCLOSURE)
    ack = [e for e in rig.journal.events() if e.payload.get("wizard") == "disclosure"]  # type: ignore[attr-defined]
    assert ack and ack[0].payload["license_id"] == "acme-001"
    assert ack[0].event_type is EventType.CONFIG_CHANGE
    assert rig.saved_credentials and rig.saved_credentials[0][0] == "alpaca"


async def test_acknowledgement_must_be_typed_exactly(rig: Rig) -> None:
    wizard = rig.wizard()
    for typed in ("", "yes", "i understand and accept the risks", "I UNDERSTAND"):
        with pytest.raises(WizardError, match="exactly"):
            wizard.acknowledge(typed, user="owner")
    assert SetupStore(rig.tmp).load().acknowledged_at is None
    wizard.acknowledge(f"  {ACKNOWLEDGEMENT_PHRASE}  ", user="owner")
    assert SetupStore(rig.tmp).load().acknowledged_at == NOW


async def test_live_needs_every_step_first(rig: Rig) -> None:
    wizard = rig.wizard()
    with pytest.raises(WizardError, match="risk profile"):
        await wizard.finish(go_live=True)
    wizard.choose_profile(ProfileName.CONSERVATIVE)
    wizard.choose_strategies()
    with pytest.raises(WizardError) as err:
        await wizard.finish(go_live=True)
    for part in ("verify your broker", "preflight", "acknowledgment"):
        assert part in str(err.value)
    assert not rig.modes.path.exists()


async def test_a_failing_preflight_at_go_live_blocks_even_if_it_passed_earlier(rig: Rig) -> None:
    wizard = rig.wizard()
    await _live_ready(rig, wizard)
    rig.preflight_ok = False  # the license expires between the step and the finish
    with pytest.raises(WizardError, match="preflight failed"):
        await wizard.finish(go_live=True)
    assert not rig.modes.path.exists()


async def test_sandbox_account_cannot_be_used_to_go_live_and_live_cannot_be_paper(rig: Rig) -> None:
    original = rig.factory
    rig.factory = lambda name, *, live, **kw: original(name, live=False, **kw)  # type: ignore[method-assign]
    checks = await rig.wizard().connect_broker("alpaca", {}, live=True)
    assert any(c.name == "environment" and c.status is CheckStatus.FAIL for c in checks)
    assert (
        SetupStore(rig.tmp).load().account_verified_at is None
    )  # a failed verification remembers nothing
    assert not rig.saved_credentials  # and credentials are not stored for it
    rig.factory = lambda name, *, live, **kw: original(name, live=True, **kw)  # type: ignore[method-assign]
    checks = await rig.wizard().connect_broker("alpaca", {}, live=False)
    assert any(c.name == "environment" and c.status is CheckStatus.FAIL for c in checks)


async def test_base_currency_mismatch_and_empty_account_fail_verification(rig: Rig) -> None:
    rig.currency = "INR"
    checks = await rig.wizard().connect_broker("alpaca", {}, live=True)
    row = next(c for c in checks if c.name == "base_currency")
    assert row.status is CheckStatus.FAIL and "base_currency: INR" in row.fix
    rig.currency = "USD"
    original = rig.factory

    def broke(name: str, *, live: bool, **kw: Any) -> BrokerAdapter:
        adapter = original(name, live=live, **kw)
        adapter.starting_cash = D(0)  # type: ignore[attr-defined]
        adapter.cash = D(0)  # type: ignore[attr-defined]
        return adapter

    rig.factory = broke  # type: ignore[method-assign]
    checks = await rig.wizard().connect_broker("alpaca", {}, live=True)
    assert any(c.name == "funds" and c.status is CheckStatus.FAIL for c in checks)


async def test_connection_failures_are_explained_and_never_echo_credentials(rig: Rig) -> None:
    rig.fail_connect = True
    with pytest.raises(WizardError) as err:
        await rig.wizard().connect_broker("alpaca", {"secret": "TOP-SECRET-VALUE"}, live=True)
    assert "could not connect" in str(err.value) and "TOP-SECRET-VALUE" not in str(err.value)
    rig.fail_connect = False

    class _Sick(PaperBroker):
        async def health(self) -> HealthStatus:
            return HealthStatus(ok=False, detail="maintenance", checked_at=NOW)

    rig.factory = lambda name, *, live, **kw: _Sick(name=name, clock=rig.clock, specs={})  # type: ignore[method-assign]
    with pytest.raises(WizardError, match="not healthy"):
        await rig.wizard().connect_broker("alpaca", {}, live=True)


async def test_license_gates_the_broker_and_the_strategies_for_live(rig: Rig) -> None:
    rig.licenses.blocked_adapters.add("alpaca")
    with pytest.raises(WizardError, match="not included"):
        await rig.wizard().connect_broker("alpaca", {}, live=True)
    rig.licenses.blocked_adapters.clear()
    wizard = rig.wizard()
    await _live_ready(rig, wizard)
    wizard.choose_strategies(["trend_following", "cross_sectional_momentum"])
    rig.licenses.blocked_strategies.add("cross_sectional_momentum")
    with pytest.raises(WizardError, match="cross_sectional_momentum is not included"):
        await wizard.finish(go_live=True)
    rig.licenses.id = None
    with pytest.raises(WizardError, match="needs a valid license"):
        await wizard.finish(go_live=True)
    # paper never needs a license
    paper = rig.wizard()
    paper.choose_profile()
    paper.choose_strategies(["trend_following"])
    assert (await paper.finish(go_live=False)).mode is Mode.PAPER


def test_profile_and_strategy_validation(rig: Rig) -> None:
    wizard = rig.wizard()
    with pytest.raises(WizardError, match="unknown risk profile"):
        wizard.choose_profile("reckless")
    with pytest.raises(WizardError, match="custom"):
        wizard.choose_profile(ProfileName.CUSTOM)
    with pytest.raises(WizardError, match="unknown strategy"):
        wizard.choose_strategies(["does_not_exist"])
    with pytest.raises(WizardError, match="opt-in only"):
        wizard.choose_strategies(["options_spreads"])
    with pytest.raises(WizardError, match="at least one"):
        wizard.choose_strategies([])
    assert "options_spreads" not in {
        s[0] for s in wizard.available_strategies()
    }  # opt-in only: never offered by the wizard
    assert wizard.choose_strategies() == tuple(
        sid for sid, _, default, ok in wizard.available_strategies() if default and ok
    )


def test_a_profile_above_the_license_ceilings_is_refused(rig: Rig) -> None:
    rig.ceilings = replace_ceilings(rig.ceilings)
    with pytest.raises(WizardError, match="cannot be used with this license"):
        rig.wizard().choose_profile(ProfileName.AGGRESSIVE)
    assert not rig.limits_path.exists() and SetupStore(rig.tmp).load().profile is None


def replace_ceilings(c: SellerCeilings) -> SellerCeilings:
    return c.model_copy(update={"risk_per_trade_pct": D("0.5"), "max_drawdown_pct": D(12)})


async def test_after_the_first_run_changing_mode_needs_the_2fa_switch(rig: Rig) -> None:
    class _Auth:
        def verify(self, user: str, code: str, now: datetime) -> bool:
            return code == "123456"

    controller = ModeController(
        store=rig.modes,
        authorizer=_Auth(),
        clock=rig.clock,
        trading_active=lambda: False,
        open_positions=list,
    )
    plain = rig.wizard()
    plain.choose_profile()
    plain.choose_strategies(["trend_following"])
    await plain.finish(go_live=False)  # first run: paper
    wizard = rig.wizard(controller)
    await _live_ready(rig, wizard)
    with pytest.raises(WizardError, match="2FA"):
        await wizard.finish(go_live=True)  # no user/code given
    with pytest.raises(WizardError, match="2FA"):
        await wizard.finish(go_live=True, user="owner", code="000000")
    assert rig.modes.load().mode is Mode.PAPER
    result = await wizard.finish(go_live=True, user="owner", code="123456")
    assert result.switch is not None and result.switch.current is Mode.LIVE


async def test_progress_is_saved_so_the_wizard_can_resume(rig: Rig) -> None:
    wizard = rig.wizard()
    await wizard.connect_broker("alpaca", {}, live=True)
    wizard.acknowledge(ACKNOWLEDGEMENT_PHRASE, user="owner")
    resumed = rig.wizard()  # a new process
    progress = resumed.progress()
    assert (
        progress[WizardStep.BROKER]
        and progress[WizardStep.ACCOUNT]
        and progress[WizardStep.DISCLOSURE]
    )
    assert resumed.next_step() is WizardStep.PREFLIGHT
    with pytest.raises(WizardError, match="connect and verify"):
        await resumed.run_preflight()  # the live connection is not carried over: connect again


def test_corrupt_setup_file_is_reported(rig: Rig) -> None:
    (rig.tmp / "setup.json").write_text("{nope")
    with pytest.raises(WizardError, match="unreadable"):
        rig.wizard().progress()


def test_manager_license_checks_adapter_follows_the_manager() -> None:
    class _Claims:
        license_id = "L-1"

    class _Status:
        claims = _Claims()
        entries_allowed = True

    class _Manager:
        def evaluate(self) -> _Status:
            return _Status()

        def check_adapter(self, name: str) -> str | None:
            return None if name == "alpaca" else "nope"

        def strategy_allowed(self, sid: str) -> bool:
            return sid == "trend_following"

    checks = ManagerLicenseChecks(_Manager())  # type: ignore[arg-type]
    assert checks.license_id() == "L-1" and checks.adapter_problem("ibkr") == "nope"
    assert checks.strategy_allowed("trend_following") and not checks.strategy_allowed(
        "pairs_stat_arb"
    )
    _Status.entries_allowed = False
    assert checks.license_id() is None

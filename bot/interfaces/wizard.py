"""First-run wizard (TASK 4 A.3).

Connect broker -> verify account (environment, base currency, funds, permissions) -> Live Preflight -> risk disclosure with a typed
acknowledgment (stored with timestamp and license ID) -> risk profile (default Balanced) -> strategies -> go live, or paper.

The wizard is a small state machine with no user interface of its own: the CLI and the dashboard call the same methods, so both
behave identically.  Progress is saved in ``<data_dir>/setup.json`` (never credentials: those go to the OS keychain through the
injected ``credential_saver``, and only after the account has been verified).  Rules it enforces:

* Going live needs a verified account, a passing preflight *run again at the moment of going live*, the typed acknowledgment, a
  saved risk profile, at least one strategy and a license that allows the broker and every chosen strategy.
* Going to paper needs only a profile and strategies (no real capital is involved).
* The wizard sets the operating mode directly only on the very first run.  After that, changing the mode is a mode *switch* and
  goes through :class:`bot.interfaces.modes.ModeController` (stopped trading, positions, 2FA).
* ``dry_run=True`` walks the whole live path and reports what would happen without saving anything.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from bot.brokers.base import AdapterError, BrokerAdapter
from bot.core.clock import Clock
from bot.core.enums import Mode
from bot.core.journal import EventType, Journal, NewEvent
from bot.interfaces.disclosure import ACKNOWLEDGEMENT_PHRASE, RISK_DISCLOSURE, disclosure_hash
from bot.interfaces.files import atomic_write_text
from bot.interfaces.modes import ModeController, ModeState, ModeStore, ModeSwitchError, SwitchResult
from bot.interfaces.preflight import (
    CheckResult,
    CheckStatus,
    LivePreflight,
    PreflightInputs,
    PreflightReport,
)
from bot.licensing.manager import LicenseManager
from bot.risk.errors import RiskError
from bot.risk.limits import ProfileName, RiskLimits, profile_limits
from bot.strategies.registry import CATALOGUE

__all__ = [
    "FinishResult",
    "FirstRunWizard",
    "LicenseChecks",
    "ManagerLicenseChecks",
    "SetupState",
    "SetupStore",
    "WizardError",
    "WizardStep",
]

PROFILES = (ProfileName.CONSERVATIVE, ProfileName.BALANCED, ProfileName.AGGRESSIVE)
RAMP_UP_NOTE = "The first 10 live trading days run at 50% risk (and again for 10 days after any strategy version change)."


class WizardError(RuntimeError):
    """A step was refused.  The message says what to fix."""


class WizardStep(StrEnum):
    BROKER = "broker"
    ACCOUNT = "account"
    PREFLIGHT = "preflight"
    DISCLOSURE = "disclosure"
    PROFILE = "profile"
    STRATEGIES = "strategies"
    FINISH = "finish"


class LicenseChecks(Protocol):
    """What the wizard asks of licensing (``LicenseManager`` provides these)."""

    def license_id(self) -> str | None: ...

    def adapter_problem(self, name: str) -> str | None: ...

    def strategy_allowed(self, strategy_id: str) -> bool: ...


class ManagerLicenseChecks:
    """Adapts :class:`bot.licensing.manager.LicenseManager` to :class:`LicenseChecks`."""

    def __init__(self, manager: LicenseManager) -> None:
        self._manager = manager

    def license_id(self) -> str | None:
        status = self._manager.evaluate()
        return (
            status.claims.license_id
            if status.claims is not None and status.entries_allowed
            else None
        )

    def adapter_problem(self, name: str) -> str | None:
        return self._manager.check_adapter(name)

    def strategy_allowed(self, strategy_id: str) -> bool:
        return self._manager.strategy_allowed(strategy_id)


@dataclass(frozen=True)
class SetupState:
    broker: str | None = None
    live_environment: bool | None = None
    account_id: str | None = None
    account_currency: str | None = None
    account_verified_at: datetime | None = None
    preflight_passed_at: datetime | None = None
    acknowledged_at: datetime | None = None
    acknowledged_by: str | None = None
    license_id: str | None = None
    disclosure_sha256: str | None = None
    profile: str | None = None
    strategies: tuple[str, ...] = ()
    completed_at: datetime | None = None
    completed_mode: str | None = None

    _DATES = (
        "account_verified_at",
        "preflight_passed_at",
        "acknowledged_at",
        "completed_at",
    )

    def to_json(self) -> str:
        data = asdict(self)
        for key in self._DATES:
            data[key] = data[key].isoformat() if data[key] else None
        data["strategies"] = list(self.strategies)
        return json.dumps(data, indent=2, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> SetupState:
        raw = json.loads(text)
        known = {k: raw.get(k) for k in cls.__dataclass_fields__ if k != "_DATES"}
        for key in cls._DATES:
            known[key] = datetime.fromisoformat(known[key]) if known[key] else None
        known["strategies"] = tuple(known.get("strategies") or ())
        return cls(**known)


class SetupStore:
    def __init__(self, data_dir: Path | str) -> None:
        self.path = Path(data_dir) / "setup.json"

    def load(self) -> SetupState:
        if not self.path.exists():
            return SetupState()
        try:
            return SetupState.from_json(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            raise WizardError(
                f"{self.path} is unreadable ({exc}). Delete it to run the wizard again; your broker "
                "credentials and risk limits are stored elsewhere and are not affected."
            ) from exc

    def save(self, state: SetupState) -> None:
        atomic_write_text(self.path, state.to_json())


@dataclass(frozen=True)
class FinishResult:
    mode: Mode
    dry_run: bool
    notes: tuple[str, ...] = ()
    switch: SwitchResult | None = None
    preflight: PreflightReport | None = None


@dataclass
class _Session:
    adapter: BrokerAdapter | None = None
    live: bool = False
    credentials: Mapping[str, Any] = field(default_factory=dict)


AdapterFactory = Callable[..., BrokerAdapter]  # (name, *, live: bool, **credentials)
PreflightFactory = Callable[[str, BrokerAdapter, str], PreflightInputs]
LimitsWriter = Callable[[RiskLimits], None]
CredentialSaver = Callable[[str, Mapping[str, Any]], None]


class FirstRunWizard:
    def __init__(
        self,
        *,
        data_dir: Path | str,
        clock: Clock,
        journal: Journal,
        mode_store: ModeStore,
        adapter_factory: AdapterFactory,
        preflight_inputs: PreflightFactory,
        limits_writer: LimitsWriter,
        licenses: LicenseChecks,
        base_currency: str,
        credential_saver: CredentialSaver | None = None,
        mode_controller: ModeController | None = None,
    ) -> None:
        self._store = SetupStore(data_dir)
        self._clock, self._journal, self._modes = clock, journal, mode_store
        self._factory, self._preflight_inputs = adapter_factory, preflight_inputs
        self._write_limits, self._licenses = limits_writer, licenses
        self._base_currency = base_currency.upper()
        self._save_credentials, self._controller = credential_saver, mode_controller
        self._session = _Session()

    # ------------------------------------------------------------------ progress
    @property
    def state(self) -> SetupState:
        return self._store.load()

    def progress(self) -> dict[WizardStep, bool]:
        s = self.state
        return {
            WizardStep.BROKER: s.broker is not None,
            WizardStep.ACCOUNT: s.account_verified_at is not None,
            WizardStep.PREFLIGHT: s.preflight_passed_at is not None,
            WizardStep.DISCLOSURE: s.acknowledged_at is not None,
            WizardStep.PROFILE: s.profile is not None,
            WizardStep.STRATEGIES: bool(s.strategies),
            WizardStep.FINISH: s.completed_at is not None,
        }

    def next_step(self) -> WizardStep | None:
        for step, done in self.progress().items():
            if not done:
                return step
        return None

    def _record(self, step: WizardStep, **details: Any) -> None:
        try:
            self._journal.append(
                NewEvent(
                    event_type=EventType.CONFIG_CHANGE, payload={"wizard": step.value, **details}
                )
            )
        except Exception as exc:
            raise WizardError(
                f"could not write the audit record ({exc}); nothing was changed"
            ) from exc

    # ------------------------------------------------------------------ 1. broker + 2. account
    async def connect_broker(
        self, name: str, credentials: Mapping[str, Any], *, live: bool = True
    ) -> list[CheckResult]:
        """Connect and verify the account.  ``live=False`` connects the broker's paper/sandbox environment."""
        if live:
            problem = self._licenses.adapter_problem(name)
            if problem:
                raise WizardError(
                    f"{problem}. Choose another broker, or ask the seller to extend the license."
                )
        try:
            adapter = self._factory(name, live=live, **credentials)
            await adapter.connect()
            health = await adapter.health()
        except AdapterError as exc:
            raise WizardError(
                f"could not connect to {name}: {exc}. Check the credentials, the network and the broker's status page."
            ) from exc
        except (TypeError, ValueError) as exc:
            raise WizardError(
                f"the {name} connection details are incomplete or invalid: {exc}"
            ) from exc
        if not health.ok:
            raise WizardError(f"{name} is reachable but not healthy: {health.detail}")
        self._session = _Session(adapter, live, dict(credentials))
        return await self.verify_account()

    async def verify_account(self) -> list[CheckResult]:
        adapter = self._session.adapter
        if adapter is None:
            raise WizardError("connect a broker first")
        live = self._session.live
        try:
            account = await adapter.account_summary()
        except AdapterError as exc:
            raise WizardError(f"connected, but the account could not be read: {exc}") from exc
        out: list[CheckResult] = []
        out.append(
            CheckResult(
                "account", CheckStatus.PASS, f"account {account.account_id} at {account.broker}"
            )
            if account.account_id
            else CheckResult(
                "account",
                CheckStatus.FAIL,
                "the broker returned no account id",
                "contact the broker",
            )
        )
        is_paper_env = bool(getattr(adapter, "paper", False)) or adapter.name == "paper"
        if live and is_paper_env:
            out.append(
                CheckResult(
                    "environment",
                    CheckStatus.FAIL,
                    "this is a paper/sandbox connection but you chose to trade live",
                    "use the broker's live credentials, or go to paper mode",
                )
            )
        elif not live and not is_paper_env:
            out.append(
                CheckResult(
                    "environment",
                    CheckStatus.FAIL,
                    "this is a live-money connection but paper mode was chosen",
                    "use the broker's paper/sandbox credentials",
                )
            )
        else:
            out.append(
                CheckResult(
                    "environment", CheckStatus.PASS, "live account" if live else "paper account"
                )
            )
        if account.currency != self._base_currency:
            out.append(
                CheckResult(
                    "base_currency",
                    CheckStatus.FAIL,
                    f"the account is held in {account.currency} but the bot's base currency is {self._base_currency}",
                    f"set base_currency: {account.currency} in the configuration (reports and limits are computed in it)",
                )
            )
        else:
            out.append(
                CheckResult("base_currency", CheckStatus.PASS, f"base currency {account.currency}")
            )
        if account.equity.amount <= Decimal(0):
            out.append(
                CheckResult(
                    "funds",
                    CheckStatus.FAIL if live else CheckStatus.WARN,
                    "the account has no equity",
                    "fund the account"
                    if live
                    else "paper accounts need a starting balance to size trades",
                )
            )
        else:
            out.append(CheckResult("funds", CheckStatus.PASS, f"equity {account.equity}"))
        out.append(await self._permissions(adapter))
        if not any(r.status is CheckStatus.FAIL for r in out):
            await self._remember_account(adapter.name, account.account_id, account.currency, live)
        return out

    async def _permissions(self, adapter: BrokerAdapter) -> CheckResult:
        probe = getattr(adapter, "account_profile", None)
        if probe is None:
            return CheckResult(
                "permissions",
                CheckStatus.WARN,
                "this broker's API does not report the account type or trading permissions",
                "check in the broker's portal that the account is enabled for the products and order types you will use",
            )
        profile = await probe()
        if getattr(profile, "trading_allowed", False):
            return CheckResult(
                "permissions",
                CheckStatus.PASS,
                f"trading enabled ({getattr(profile, 'account_type', 'unknown')})",
            )
        return CheckResult(
            "permissions",
            CheckStatus.FAIL,
            "the account is not enabled for trading",
            "enable trading with the broker",
        )

    async def _remember_account(
        self, broker: str, account_id: str, currency: str, live: bool
    ) -> None:
        if self._save_credentials is not None:
            try:
                self._save_credentials(broker, self._session.credentials)
            except Exception as exc:
                raise WizardError(
                    f"could not store the credentials safely ({exc}); nothing was saved"
                ) from exc
        now = self._clock.now()
        self._record(
            WizardStep.ACCOUNT, broker=broker, account_id=account_id, currency=currency, live=live
        )
        self._store.save(
            replace(
                self._store.load(),
                broker=broker,
                live_environment=live,
                account_id=account_id,
                account_currency=currency,
                account_verified_at=now,
                preflight_passed_at=None,  # a different account needs a fresh preflight
            )
        )

    # ------------------------------------------------------------------ 3. preflight
    async def run_preflight(self) -> PreflightReport:
        state = self.state
        adapter = self._session.adapter
        if (
            adapter is None
            or state.account_verified_at is None
            or state.account_id is None
            or state.broker is None
        ):
            raise WizardError("connect and verify a broker account first")
        report = await LivePreflight(
            self._preflight_inputs(state.broker, adapter, state.account_id)
        ).run()
        if report.passed:
            self._store.save(replace(self._store.load(), preflight_passed_at=self._clock.now()))
        else:
            self._store.save(replace(self._store.load(), preflight_passed_at=None))
        return report

    # ------------------------------------------------------------------ 4. disclosure
    @staticmethod
    def disclosure_text() -> str:
        return RISK_DISCLOSURE

    def acknowledge(self, typed: str, *, user: str) -> None:
        if typed.strip() != ACKNOWLEDGEMENT_PHRASE:
            raise WizardError(f"type the phrase exactly: {ACKNOWLEDGEMENT_PHRASE}")
        now, license_id = self._clock.now(), self._licenses.license_id()
        digest = disclosure_hash()
        self._record(
            WizardStep.DISCLOSURE,
            user=user,
            license_id=license_id,
            disclosure_sha256=digest,
            typed=ACKNOWLEDGEMENT_PHRASE,
        )
        self._store.save(
            replace(
                self._store.load(),
                acknowledged_at=now,
                acknowledged_by=user,
                license_id=license_id,
                disclosure_sha256=digest,
            )
        )

    # ------------------------------------------------------------------ 5. profile + 6. strategies
    def choose_profile(self, name: ProfileName | str = ProfileName.BALANCED) -> RiskLimits:
        try:
            profile = ProfileName(name)
        except ValueError:
            raise WizardError(
                f"unknown risk profile {name!r}; choose conservative, balanced or aggressive"
            ) from None
        if profile not in PROFILES:
            raise WizardError(
                "choose conservative, balanced or aggressive; custom limits are edited in the dashboard"
            )
        limits = profile_limits(profile)
        try:
            self._write_limits(
                limits
            )  # signs the file; refuses anything above the license ceilings
        except RiskError as exc:
            raise WizardError(
                f"the {profile.value} profile cannot be used with this license: {exc}"
            ) from exc
        self._record(WizardStep.PROFILE, profile=profile.value)
        self._store.save(replace(self._store.load(), profile=profile.value))
        return limits

    def available_strategies(self) -> list[tuple[str, str, bool, bool]]:
        """``(id, summary, default_enabled, licensed)`` for every strategy that can run today."""
        return [
            (sid, entry.summary, entry.default_enabled, self._licenses.strategy_allowed(sid))
            for sid, entry in sorted(CATALOGUE.items())
            if entry.status == "ready"
        ]

    def choose_strategies(self, strategy_ids: Sequence[str] | None = None) -> tuple[str, ...]:
        if strategy_ids is None:
            chosen = tuple(
                sid
                for sid, _, default, licensed in self.available_strategies()
                if default and licensed
            ) or tuple(sid for sid, _, default, _ in self.available_strategies() if default)
        else:
            chosen = tuple(dict.fromkeys(strategy_ids))
        if not chosen:
            raise WizardError("choose at least one strategy")
        for sid in chosen:
            entry = CATALOGUE.get(sid)
            if entry is None:
                raise WizardError(f"unknown strategy {sid!r}")
            if entry.status != "ready":
                why = (
                    "is opt-in only: enable it in the configuration file, not here"
                    if entry.status == "opt_in"
                    else f"is '{entry.status}' and cannot be run yet"
                )
                raise WizardError(f"{sid} {why}")
        self._record(WizardStep.STRATEGIES, strategies=list(chosen))
        self._store.save(replace(self._store.load(), strategies=chosen))
        return chosen

    # ------------------------------------------------------------------ 7. finish
    async def finish(
        self,
        *,
        go_live: bool,
        dry_run: bool = False,
        user: str | None = None,
        code: str | None = None,
    ) -> FinishResult:
        state = self.state
        missing = self._missing(state, go_live)
        if missing:
            raise WizardError("not finished yet: " + "; ".join(missing))
        report: PreflightReport | None = None
        notes: list[str] = []
        if go_live:
            problems = self._license_problems(state)
            if problems:
                raise WizardError("; ".join(problems))
            report = await self._fresh_preflight(state)
            if not report.passed:
                raise WizardError(
                    "the preflight failed, so live trading cannot start:\n" + report.as_text()
                )
            notes.append(RAMP_UP_NOTE)
            notes.append(
                "Live trading starts only after you start the bot; the preflight runs again at every live start."
            )
        else:
            notes.append(
                "Paper mode uses a separate database and order namespace; no real money is used."
            )
        target = Mode.LIVE if go_live else Mode.PAPER
        if dry_run:
            return FinishResult(
                target,
                True,
                (*notes, "Dry run: nothing was saved and the mode was not changed."),
                None,
                report,
            )
        switch = await self._apply_mode(state, target, user, code)
        self._record(WizardStep.FINISH, mode=target.value, user=user)
        self._store.save(
            replace(self._store.load(), completed_at=self._clock.now(), completed_mode=target.value)
        )
        return FinishResult(target, False, tuple(notes), switch, report)

    @staticmethod
    def _missing(state: SetupState, go_live: bool) -> list[str]:
        missing: list[str] = []
        if state.profile is None:
            missing.append("choose a risk profile")
        if not state.strategies:
            missing.append("choose at least one strategy")
        if go_live:
            if state.account_verified_at is None:
                missing.append("connect and verify your broker account")
            if state.live_environment is not True:
                missing.append("the connected account is not a live account")
            if state.preflight_passed_at is None:
                missing.append("pass the preflight")
            if state.acknowledged_at is None:
                missing.append("type the risk acknowledgment")
        return missing

    def _license_problems(self, state: SetupState) -> list[str]:
        problems: list[str] = []
        if self._licenses.license_id() is None:
            problems.append("live trading needs a valid license: install it, or choose paper mode")
        if state.broker is not None:
            reason = self._licenses.adapter_problem(state.broker)
            if reason:
                problems.append(reason)
        problems.extend(
            f"{sid} is not included in your license"
            for sid in state.strategies
            if not self._licenses.strategy_allowed(sid)
        )
        return problems

    async def _fresh_preflight(self, state: SetupState) -> PreflightReport:
        adapter = self._session.adapter
        if adapter is None or state.broker is None or state.account_id is None:
            raise WizardError("the broker connection was lost; connect again")
        return await LivePreflight(
            self._preflight_inputs(state.broker, adapter, state.account_id)
        ).run()

    async def _apply_mode(
        self, state: SetupState, target: Mode, user: str | None, code: str | None
    ) -> SwitchResult | None:
        first_run = state.completed_at is None
        current = self._modes.load()
        if first_run and not (self._modes.path.exists() and current.history):
            self._modes.save(
                ModeState(target, self._clock.now(), user or "wizard", current.history)
            )
            return None
        if current.mode is target:
            return None
        if self._controller is None or user is None or code is None:
            raise WizardError(
                f"the bot is already set up in {current.mode.value} mode; changing the mode needs a 2FA code (use the mode switch)"
            )
        try:
            return await self._controller.switch(target, user=user, code=code)
        except ModeSwitchError as exc:
            raise WizardError(str(exc)) from exc

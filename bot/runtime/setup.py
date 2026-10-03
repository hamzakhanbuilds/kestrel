"""``bot setup``: the first-run wizard as a terminal conversation (TASK 4 A.3).

It drives :class:`bot.interfaces.wizard.FirstRunWizard`, so the dashboard and the CLI cannot disagree about the rules.  What it adds
is the human side: choosing the broker, asking for credentials (hidden input for secrets), showing each verification result in
plain words, printing the risk disclosure and requiring the typed phrase, and writing ``config.yaml`` and the keychain entries
**only after** the broker has been verified.

Two deliberate details, both recorded in DECISIONS.md:

* the wizard's preflight runs *before* the customer picks a risk profile, yet the preflight checks that signed limits exist, so
  the default Balanced limits are saved (signed) first and replaced when the customer chooses;
* a preflight run during set-up cannot probe the dashboard and Telegram kill-switch channels (nothing is running yet).  Those two
  are checked at every real LIVE start, where they are mandatory.
"""

from __future__ import annotations

import getpass
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TextIO

import yaml

from bot.brokers.base import BrokerAdapter
from bot.brokers.registry import AdapterRegistry, default_registry
from bot.compliance.jurisdiction import apply_jurisdiction_defaults
from bot.core.clock import Clock, SystemClock, check_clock
from bot.core.config import AppConfig, load_config
from bot.core.enums import Mode
from bot.core.journal import Journal
from bot.core.secrets import Secret
from bot.data.freshness import FreshnessGuard
from bot.data.instrument_master import MasterStatus
from bot.interfaces.modes import ModeStore
from bot.interfaces.preflight import CheckStatus, PreflightInputs
from bot.interfaces.wizard import FirstRunWizard, LicenseChecks, ManagerLicenseChecks, WizardError
from bot.licensing.manager import LicenseManager
from bot.licensing.trusted_keys import load_trusted_keys
from bot.markets.registry import build_registry
from bot.risk.ceilings import SellerCeilings
from bot.risk.limits import RiskLimits, profile_limits
from bot.risk.signing import write_signed_limits
from bot.runtime.credentials import CredentialError, credential_specs, secret_name
from bot.runtime.stores import stores_for

__all__ = ["run_setup"]


class _NoLicense:
    """Set-up before a license exists is allowed for PAPER; going live needs one."""

    def license_id(self) -> str | None:
        return None

    def adapter_problem(self, name: str) -> str | None:
        return None

    def strategy_allowed(self, strategy_id: str) -> bool:
        return True


def _license_checks(config: AppConfig) -> tuple[LicenseChecks, SellerCeilings]:
    data = Path(config.data_dir)
    from bot.runtime import _license_file  # noqa: PLC0415

    path = _license_file(data)
    if not path.exists():
        return _NoLicense(), SellerCeilings.product_maximums()
    manager = LicenseManager(
        license_text=path.read_text(encoding="utf-8"),
        trusted_keys=load_trusted_keys(),
        state_file=data / "license_state.json",
    )
    try:
        return ManagerLicenseChecks(manager), manager.ceilings()
    except Exception:
        return _NoLicense(), SellerCeilings.product_maximums()


def _write_config(path: Path, updates: Mapping[str, Any]) -> None:
    current: dict[str, Any] = {}
    if path.exists():
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        current = loaded if isinstance(loaded, dict) else {}
    current.update(updates)
    path.write_text(yaml.safe_dump(current, sort_keys=False), encoding="utf-8")


def run_setup(
    *,
    out: TextIO,
    err: TextIO,
    ask: Callable[[str], str] = input,
    secret: Callable[[str], str] = getpass.getpass,
    config: AppConfig | None = None,
    registry: AdapterRegistry | None = None,
    secrets_writer: Callable[[str, str], None] | None = None,
    clock: Clock | None = None,
    config_path: Path = Path("config.yaml"),
    limits_keys: Any = None,
    ntp: Callable[..., Any] = check_clock,
    adapter_override: Callable[..., BrokerAdapter] | None = None,
) -> int:
    config = config or load_config()
    clock = clock or SystemClock()
    registry = registry or default_registry()
    stores = stores_for(config)
    store = secrets_writer or stores.write_secret
    data_dir = Path(config.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    licenses, ceilings = _license_checks(config)
    keys = limits_keys or stores.limits_keys
    limits_path = data_dir / "risk_limits.yaml"

    out.write("Trading Bot setup\n=================\n")
    live = (
        ask(
            "Connect a LIVE account (real money) or start with PAPER (no real money)? [live/paper]: "
        )
        .strip()
        .lower()
    )
    if live not in ("live", "paper"):
        err.write("Please answer live or paper.\n")
        return 1
    is_live = live == "live"
    mode = Mode.LIVE if is_live else Mode.PAPER

    names = [n for n in registry.names if n != "paper" or not is_live]
    out.write("Brokers: " + ", ".join(names) + "\n")
    adapter_name = ask("Broker: ").strip().lower()
    if adapter_name not in names:
        err.write(f"Unknown broker {adapter_name!r}.\n")
        return 1
    label = (
        ask(f"A short name for this connection [{adapter_name}]: ").strip().lower() or adapter_name
    )
    cls = registry.adapter_class(adapter_name)
    credentials: dict[str, Any] = {}
    if cls is not None:
        for spec in credential_specs(cls):
            if spec.parameter in ("paper", "name", "clock", "specs"):
                continue
            prompt = f"{spec.parameter}{'' if spec.required else ' (optional, Enter to skip)'}: "
            value = (
                secret(prompt)
                if spec.secret or "key" in spec.parameter or "token" in spec.parameter
                else ask(prompt)
            )
            if not value and not spec.required:
                continue
            credentials[spec.parameter] = Secret(value) if spec.secret else value
    account_id = (
        ask("Your account id at the broker (the live preflight checks it matches): ").strip()
        or None
    )
    instruments = [
        k.strip()
        for k in ask("Instruments to trade, e.g. XNAS:AAPL,XNAS:MSFT: ").split(",")
        if k.strip()
    ]

    journal = Journal.open(config, mode)
    mode_store = ModeStore(
        data_dir, config.mode if config.mode in (Mode.LIVE, Mode.PAPER) else Mode.LIVE
    )

    def factory(name: str, *, live: bool, **creds: Any) -> BrokerAdapter:
        return (adapter_override or registry.create_for_mode)(
            adapter_name, Mode.LIVE if live else Mode.PAPER, **creds
        )

    def preflight_factory(name: str, adapter: BrokerAdapter, account: str) -> PreflightInputs:
        return PreflightInputs(
            clock=clock,
            journal=journal,
            data_dir=data_dir,
            adapters={name: adapter},
            expected_accounts={name: account},
            instruments={name: []},
            last_quote=lambda key: None,
            freshness=FreshnessGuard(),
            clock_check=lambda: ntp(config.clock.ntp_servers, config.clock.max_drift_ms),
            reconciliation=dict,
            load_limits=lambda: _load_limits(limits_path, keys, ceilings),
            master_status=lambda: MasterStatus(True),
            registry=build_registry(clock.now().date()),
            required_kill_switch_channels=(),  # nothing is running yet: checked at every real LIVE start
            license_gate=lambda: (
                None if (not is_live or licenses.license_id()) else "no valid license installed"
            ),
            min_free_mb=config.retention.min_free_disk_mb,
            min_free_percent=config.retention.min_free_disk_percent,
        )

    def save_credentials(name: str, creds: Mapping[str, Any]) -> None:
        for parameter, value in creds.items():
            store(
                secret_name(label, parameter),
                value.reveal() if isinstance(value, Secret) else str(value),
            )

    def write_limits(limits: RiskLimits) -> None:
        adjusted = apply_jurisdiction_defaults(
            limits, config.jurisdiction, config.compliance, adapters=(adapter_name,)
        )
        write_signed_limits(adjusted, limits_path, keys, ceilings)

    wizard = FirstRunWizard(
        data_dir=data_dir, clock=clock, journal=journal, mode_store=mode_store, adapter_factory=factory,
        preflight_inputs=preflight_factory, limits_writer=write_limits, licenses=licenses,
        base_currency=config.base_currency, credential_saver=save_credentials,
    )  # fmt: skip

    import asyncio  # noqa: PLC0415

    async def conversation() -> int:
        try:
            checks = await wizard.connect_broker(label, credentials, live=is_live)
        except WizardError as exc:
            err.write(f"{exc}\n")
            return 1
        for c in checks:
            out.write(
                f"  [{c.status.value.upper():4s}] {c.name}: {c.detail}"
                + (f"  -> {c.fix}" if c.fix and c.status is not CheckStatus.PASS else "")
                + "\n"
            )
        if any(c.status is CheckStatus.FAIL for c in checks):
            err.write("Fix the items marked FAIL and run `bot setup` again. Nothing was saved.\n")
            return 1
        if not limits_path.exists():
            write_limits(
                profile_limits("balanced")
            )  # so the preflight can verify signed limits; replaced below
        connected = wizard.state.account_id
        if account_id is not None and connected is not None and account_id != connected:
            err.write(
                f"The connected account is {connected}, but you typed {account_id}. Check which account the credentials belong to.\n"
            )
            return 1
        report = await wizard.run_preflight()
        out.write(report.as_text() + "\n")
        if is_live and not report.passed:
            err.write("The preflight failed: live trading cannot be enabled until it passes.\n")
            return 1
        if is_live:
            out.write("\n" + wizard.disclosure_text() + "\n")
            typed = ask("> ")
            try:
                wizard.acknowledge(typed, user=_os_user())
            except WizardError as exc:
                err.write(f"{exc}\n")
                return 1
        profile = (
            ask("Risk profile [conservative/balanced/aggressive] (Enter = balanced): ")
            .strip()
            .lower()
            or "balanced"
        )
        try:
            wizard.choose_profile(profile)
        except WizardError as exc:
            err.write(f"{exc}\n")
            return 1
        out.write("Strategies you can run:\n")
        for sid, summary, default, licensed in wizard.available_strategies():
            out.write(
                f"  {sid}: {summary}{' (default)' if default else ''}{'' if licensed else ' [not in your license]'}\n"
            )
        picked = [
            s.strip()
            for s in ask("Strategies, comma separated (Enter = the defaults): ").split(",")
            if s.strip()
        ]
        try:
            chosen = wizard.choose_strategies(picked or None)
            result = await wizard.finish(go_live=is_live, user=_os_user())
        except WizardError as exc:
            err.write(f"{exc}\n")
            return 1
        _write_config(
            config_path,
            {
                "mode": result.mode.value,
                "brokers": [
                    {
                        "name": label,
                        "adapter": adapter_name,
                        "account_id": wizard.state.account_id,
                        "instruments": instruments,
                    }
                ],
                "strategies": [
                    {"id": sid, "instruments": instruments, "broker": label} for sid in chosen
                ],
            },
        )
        for note in result.notes:
            out.write(note + "\n")
        out.write(
            f"\nSetup complete: {result.mode.value.upper()} mode. Start the bot with `bot run`.\n"
        )
        return 0

    try:
        return asyncio.run(conversation())
    except CredentialError as exc:
        err.write(f"{exc}\n")
        return 1
    finally:
        journal.dispose()


def _os_user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return "owner"


def _load_limits(path: Path, keys: Any, ceilings: SellerCeilings) -> object:
    from bot.risk.signing import SignedLimitsSource  # noqa: PLC0415

    return SignedLimitsSource(path, keys, ceilings).current()

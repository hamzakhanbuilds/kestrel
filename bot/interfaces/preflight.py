"""Live Preflight (TASK 4 A.2): runs at every LIVE start-up.  Any failure blocks trading and says exactly what to fix.

Checks, in order: license; broker connection and account id; market data for every traded instrument; NTP clock drift;
reconciliation clean; signed risk limits; static IP (India); today's instrument master; trading calendar known for today;
kill switch reachable from the dashboard and Telegram; disk space and writable data directory and journal; broker session valid
for the day; crypto API keys with withdrawals disabled (where the venue lets us check).

Every check is fail-closed: a check whose inputs are missing *fails* with "not configured" rather than passing.  A check that
cannot be performed for a reason outside the customer's control (a venue that does not expose key permissions) is a WARN and
says so; it never silently passes.
"""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any

from bot.brokers.base import AdapterError, BrokerAdapter
from bot.core.clock import Clock, ClockCheck
from bot.core.disk import check_disk_space, check_writable
from bot.core.instruments import Instrument
from bot.core.journal import EventType, Journal, NewEvent
from bot.core.market import Quote
from bot.data.events import EventCalendar
from bot.data.freshness import FreshnessGuard
from bot.data.instrument_master import MasterStatus
from bot.markets.fees import FeeRulesMissingError
from bot.markets.pack import DataDrivenRulePack
from bot.markets.registry import RulePackRegistry

__all__ = ["CheckResult", "CheckStatus", "LivePreflight", "PreflightInputs", "PreflightReport"]


class CheckStatus(StrEnum):
    PASS = "pass"  # noqa: S105 - a status, not a password
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: CheckStatus
    detail: str
    fix: str = ""


@dataclass(frozen=True)
class PreflightReport:
    at: datetime
    results: tuple[CheckResult, ...]

    @property
    def passed(self) -> bool:
        return all(r.status is not CheckStatus.FAIL for r in self.results)

    @property
    def failures(self) -> list[CheckResult]:
        return [r for r in self.results if r.status is CheckStatus.FAIL]

    def as_text(self) -> str:
        lines = [f"Live preflight {'PASSED' if self.passed else 'FAILED'} at {self.at.isoformat()}"]
        for r in self.results:
            lines.append(
                f"[{r.status.value.upper():4s}] {r.name}: {r.detail}"
                + (f"  -> fix: {r.fix}" if r.fix and r.status is not CheckStatus.PASS else "")
            )
        return "\n".join(lines)


@dataclass
class PreflightInputs:
    """What the preflight needs.  Anything left ``None``/empty makes its check FAIL as "not configured"."""

    clock: Clock
    journal: Journal
    data_dir: Path
    adapters: Mapping[str, BrokerAdapter] = field(default_factory=dict)
    expected_accounts: Mapping[str, str] = field(default_factory=dict)  # adapter -> account id
    instruments: Mapping[str, Sequence[Instrument]] = field(
        default_factory=dict
    )  # adapter -> traded instruments
    last_quote: Callable[[str], Quote | None] | None = None
    freshness: FreshnessGuard | None = None
    clock_check: Callable[[], ClockCheck] | None = None
    reconciliation: Callable[[], Mapping[str, str]] | None = None  # adapter -> unresolved mismatch
    load_limits: Callable[[], Any] | None = (
        None  # raises if missing / unsigned / tampered / above ceilings
    )
    public_ip: Callable[[], Awaitable[str | None]] | None = None
    static_ips: Mapping[str, str] = field(
        default_factory=dict
    )  # adapter -> whitelisted IP (required ones)
    master_status: Callable[[], MasterStatus] | None = None
    registry: RulePackRegistry | None = None
    kill_switch_channels: Mapping[str, Callable[[], Awaitable[bool]]] = field(default_factory=dict)
    required_kill_switch_channels: tuple[str, ...] = ("dashboard", "telegram")
    session_needed_for: timedelta = timedelta(hours=8)
    license_gate: Callable[[], str | None] | None = None  # None = allowed, else the reason
    min_free_mb: int = 1024
    min_free_percent: Decimal = Decimal(5)
    event_calendar: EventCalendar | None = None  # the event blackout's calendar (SPEC §5)
    event_calendar_warn_days: int = 14


class LivePreflight:
    def __init__(self, inputs: PreflightInputs) -> None:
        self.i = inputs

    async def run(self) -> PreflightReport:
        checks: list[Callable[[], Awaitable[list[CheckResult]]]] = [
            self._license,
            self._brokers,
            self._market_data,
            self._clock,
            self._reconciliation,
            self._limits,
            self._static_ip,
            self._instrument_master,
            self._calendar,
            self._events,
            self._fee_rules,
            self._kill_switch,
            self._storage,
            self._sessions,
            self._crypto_keys,
        ]
        results: list[CheckResult] = []
        for check in checks:
            try:
                results.extend(await check())
            except Exception as exc:
                results.append(
                    CheckResult(
                        check.__name__.lstrip("_"),
                        CheckStatus.FAIL,
                        f"check crashed: {exc!r}",
                        "report this to support",
                    )
                )
        report = PreflightReport(self.i.clock.now(), tuple(results))
        with contextlib.suppress(
            Exception
        ):  # an unwritable journal is reported by the storage check
            self.i.journal.append(
                NewEvent(
                    event_type=EventType.PREFLIGHT,
                    payload={
                        "passed": report.passed,
                        "results": [r.__dict__ | {"status": r.status.value} for r in results],
                    },
                )
            )
        return report

    # ------------------------------------------------------------------ checks
    async def _license(self) -> list[CheckResult]:
        if self.i.license_gate is None:
            return [
                CheckResult(
                    "license",
                    CheckStatus.FAIL,
                    "no license manager configured",
                    "install the license file",
                )
            ]
        reason = self.i.license_gate()
        if reason:
            return [
                CheckResult(
                    "license",
                    CheckStatus.FAIL,
                    reason,
                    "renew or install a valid license (PAPER mode still works)",
                )
            ]
        return [CheckResult("license", CheckStatus.PASS, "license allows live trading")]

    async def _brokers(self) -> list[CheckResult]:
        if not self.i.adapters:
            return [
                CheckResult(
                    "broker",
                    CheckStatus.FAIL,
                    "no broker configured",
                    "connect a broker in the wizard",
                )
            ]
        out: list[CheckResult] = []
        for name, adapter in self.i.adapters.items():
            check = f"broker:{name}"
            try:
                health = await adapter.health()
                if not health.ok:
                    out.append(
                        CheckResult(
                            check,
                            CheckStatus.FAIL,
                            f"not healthy: {health.detail}",
                            "log in again / check the broker's status page",
                        )
                    )
                    continue
                account = await adapter.account_summary()
            except AdapterError as exc:
                out.append(
                    CheckResult(
                        check,
                        CheckStatus.FAIL,
                        f"cannot reach the broker: {exc}",
                        "check credentials, network and the broker's status",
                    )
                )
                continue
            expected = self.i.expected_accounts.get(name)
            if expected is None:
                out.append(
                    CheckResult(
                        check,
                        CheckStatus.FAIL,
                        "no expected account id configured",
                        f"set the account id for {name} in the config",
                    )
                )
            elif account.account_id != expected:
                out.append(
                    CheckResult(
                        check,
                        CheckStatus.FAIL,
                        f"connected to account {account.account_id}, expected {expected}",
                        "log in to the right account or fix the config",
                    )
                )
            else:
                out.append(
                    CheckResult(check, CheckStatus.PASS, f"connected to {account.account_id}")
                )
        return out

    async def _market_data(self) -> list[CheckResult]:
        if self.i.last_quote is None or self.i.freshness is None:
            return [
                CheckResult(
                    "market_data",
                    CheckStatus.FAIL,
                    "no market data feed configured",
                    "configure market data",
                )
            ]
        if not any(self.i.instruments.values()):
            return [
                CheckResult(
                    "market_data",
                    CheckStatus.FAIL,
                    "no traded instruments configured",
                    "choose strategies and their instruments",
                )
            ]
        now, missing = self.i.clock.now(), []
        for instruments in self.i.instruments.values():
            for inst in instruments:
                quote = self.i.last_quote(inst.key)
                if (
                    quote is None
                    or not self.i.freshness.evaluate(quote, now, inst.exchange).tradeable
                ):
                    missing.append(inst.key)
        if missing:
            return [
                CheckResult(
                    "market_data",
                    CheckStatus.FAIL,
                    f"no fresh quote for {', '.join(sorted(missing)[:10])}",
                    "check the data subscription / market data permissions with the broker",
                )
            ]
        return [
            CheckResult("market_data", CheckStatus.PASS, "fresh quotes for every traded instrument")
        ]

    async def _clock(self) -> list[CheckResult]:
        if self.i.clock_check is None:
            return [
                CheckResult(
                    "clock", CheckStatus.FAIL, "NTP check not configured", "configure NTP servers"
                )
            ]
        check = self.i.clock_check()
        if check.ok:
            return [CheckResult("clock", CheckStatus.PASS, check.detail)]
        return [
            CheckResult(
                "clock",
                CheckStatus.FAIL,
                check.detail,
                "enable time synchronisation (NTP) on this machine",
            )
        ]

    async def _reconciliation(self) -> list[CheckResult]:
        if self.i.reconciliation is None:
            return [
                CheckResult(
                    "reconciliation",
                    CheckStatus.FAIL,
                    "reconciliation has not run",
                    "start the OMS recovery first",
                )
            ]
        flagged = self.i.reconciliation()
        if flagged:
            text = "; ".join(f"{a}: {r}" for a, r in sorted(flagged.items()))
            return [
                CheckResult(
                    "reconciliation",
                    CheckStatus.FAIL,
                    text,
                    "resolve the mismatch on the reconciliation screen",
                )
            ]
        return [
            CheckResult("reconciliation", CheckStatus.PASS, "internal state matches every broker")
        ]

    async def _limits(self) -> list[CheckResult]:
        if self.i.load_limits is None:
            return [
                CheckResult(
                    "risk_limits",
                    CheckStatus.FAIL,
                    "risk limits not configured",
                    "choose a risk profile in the wizard",
                )
            ]
        try:
            self.i.load_limits()
        except Exception as exc:
            return [
                CheckResult(
                    "risk_limits",
                    CheckStatus.FAIL,
                    f"risk limits unusable: {exc}",
                    "re-save the limits from the dashboard (re-signs them)",
                )
            ]
        return [
            CheckResult(
                "risk_limits",
                CheckStatus.PASS,
                "risk limits present, signed and within the seller ceilings",
            )
        ]

    async def _static_ip(self) -> list[CheckResult]:
        if not self.i.static_ips:
            return [
                CheckResult("static_ip", CheckStatus.PASS, "no broker requires a whitelisted IP")
            ]
        if self.i.public_ip is None:
            return [
                CheckResult(
                    "static_ip",
                    CheckStatus.FAIL,
                    "cannot determine this machine's public IP",
                    "configure the IP lookup",
                )
            ]
        ip = await self.i.public_ip()
        out: list[CheckResult] = []
        for adapter, expected in sorted(self.i.static_ips.items()):
            if ip is None:
                out.append(
                    CheckResult(
                        f"static_ip:{adapter}",
                        CheckStatus.FAIL,
                        "public IP lookup failed",
                        "check the internet connection",
                    )
                )
            elif ip != expected:
                out.append(
                    CheckResult(
                        f"static_ip:{adapter}",
                        CheckStatus.FAIL,
                        f"public IP is {ip}, the broker has {expected} whitelisted",
                        "run from the whitelisted server or update the IP with the broker (docs/india-static-ip.md)",
                    )
                )
            else:
                out.append(
                    CheckResult(
                        f"static_ip:{adapter}", CheckStatus.PASS, f"public IP {ip} is whitelisted"
                    )
                )
        return out

    async def _instrument_master(self) -> list[CheckResult]:
        if self.i.master_status is None:
            return [
                CheckResult(
                    "instrument_master",
                    CheckStatus.FAIL,
                    "instrument master not configured",
                    "configure the instrument master refresh",
                )
            ]
        status = self.i.master_status()
        if status.ok:
            return [
                CheckResult(
                    "instrument_master", CheckStatus.PASS, "today's instrument files are loaded"
                )
            ]
        return [
            CheckResult(
                "instrument_master",
                CheckStatus.FAIL,
                "; ".join(status.details),
                "refresh the instrument master (it downloads each morning)",
            )
        ]

    async def _fee_rules(self) -> list[CheckResult]:
        """Every traded market's fee data covers today (an order whose costs cannot be computed is
        refused), with a warning before it runs out."""
        if self.i.registry is None:
            return []  # the calendar check reports the missing rules
        today = self.i.clock.now().date()
        out: list[CheckResult] = []
        seen: set[str] = set()
        for instruments in self.i.instruments.values():
            for inst in instruments:
                pack = self.i.registry.pack_for_exchange(inst.exchange)
                if not isinstance(pack, DataDrivenRulePack) or pack.pack_id in seen:
                    continue
                seen.add(pack.pack_id)
                name = f"fee_rules:{pack.pack_id}"
                try:
                    until = pack.fees_covered_until(today)
                except FeeRulesMissingError as exc:
                    out.append(
                        CheckResult(
                            name, CheckStatus.FAIL, str(exc),
                            "install the current release (it carries the new fee rates)",
                        )
                    )  # fmt: skip
                    continue
                except LookupError:
                    continue  # no exchange-level fees (crypto, forex): the broker's are measured
                if until is not None and (until - today).days < self.i.event_calendar_warn_days:
                    out.append(
                        CheckResult(
                            name, CheckStatus.WARN,
                            f"fee rules end on {until.isoformat()}: orders stop then",
                            "install the next release before then",
                        )
                    )  # fmt: skip
                else:
                    out.append(CheckResult(name, CheckStatus.PASS, "fee rules cover today"))
        return out

    async def _events(self) -> list[CheckResult]:
        cal = self.i.event_calendar
        if cal is None:
            return [
                CheckResult(
                    "event_calendar",
                    CheckStatus.FAIL,
                    "no event calendar is configured: the event blackout cannot work",
                    "install the bundled calendar (it ships with every release)",
                )
            ]
        today = self.i.clock.now().date()
        until = cal.valid_until
        out: list[CheckResult] = []
        problem = getattr(cal, "problem", None)
        if problem:
            out.append(
                CheckResult(
                    "event_calendar_local",
                    CheckStatus.WARN,
                    f"your events file was ignored: {problem}",
                    "fix data/events.yaml (the bundled calendar still applies)",
                )
            )
        if until is None:
            out.append(
                CheckResult(
                    "event_calendar",
                    CheckStatus.WARN,
                    "the event calendar declares no end date",
                    "use a calendar with valid_until",
                )
            )
        elif today > until:
            out.append(
                CheckResult(
                    "event_calendar",
                    CheckStatus.FAIL,
                    f"the event calendar ended on {until.isoformat()}",
                    "install the current release (it carries a new calendar) or extend data/events.yaml",
                )
            )
        elif (until - today).days < self.i.event_calendar_warn_days:
            out.append(
                CheckResult(
                    "event_calendar",
                    CheckStatus.WARN,
                    f"the event calendar ends in {(until - today).days} day(s) ({until.isoformat()})",
                    "install the next release before then (new entries stop when it ends)",
                )
            )
        else:
            out.append(
                CheckResult(
                    "event_calendar",
                    CheckStatus.PASS,
                    f"event calendar valid until {until.isoformat()}",
                )
            )
        return out

    async def _calendar(self) -> list[CheckResult]:
        if self.i.registry is None:
            return [
                CheckResult(
                    "calendar",
                    CheckStatus.FAIL,
                    "market rules not loaded",
                    "reinstall the rule packs",
                )
            ]
        now, unknown = self.i.clock.now(), []
        for instruments in self.i.instruments.values():
            for inst in instruments:
                pack = self.i.registry.pack_for_exchange(inst.exchange)
                if not isinstance(pack, DataDrivenRulePack):
                    unknown.append(f"{inst.exchange} (no rule pack)")
                    continue
                if (
                    pack.is_trading_day(
                        inst.exchange, inst.asset_class, pack.local_date(inst.exchange, now)
                    )
                    is None
                ):
                    unknown.append(f"{inst.exchange} {inst.asset_class.value}")
        if unknown:
            return [
                CheckResult(
                    "calendar",
                    CheckStatus.FAIL,
                    f"today's session is unknown for {', '.join(sorted(set(unknown)))}",
                    "update the rule-pack holiday data",
                )
            ]
        return [
            CheckResult(
                "calendar", CheckStatus.PASS, "today's sessions are known for every traded market"
            )
        ]

    async def _kill_switch(self) -> list[CheckResult]:
        out: list[CheckResult] = []
        for channel in self.i.required_kill_switch_channels:
            probe = self.i.kill_switch_channels.get(channel)
            if probe is None:
                out.append(
                    CheckResult(
                        f"kill_switch:{channel}",
                        CheckStatus.FAIL,
                        "not configured",
                        f"set up the {channel} so the kill switch can be reached from it",
                    )
                )
                continue
            try:
                ok = await probe()
            except Exception as exc:
                ok, why = False, repr(exc)
            else:
                why = "no answer"
            out.append(
                CheckResult(f"kill_switch:{channel}", CheckStatus.PASS, "reachable")
                if ok
                else CheckResult(
                    f"kill_switch:{channel}",
                    CheckStatus.FAIL,
                    f"not reachable ({why})",
                    f"check the {channel} service",
                )
            )
        return out

    async def _storage(self) -> list[CheckResult]:
        out: list[CheckResult] = []
        disk = check_disk_space(
            self.i.data_dir,
            min_free_mb=self.i.min_free_mb,
            min_free_percent=self.i.min_free_percent,
        )
        out.append(
            CheckResult(
                "disk_space",
                CheckStatus.PASS if disk.ok else CheckStatus.FAIL,
                disk.detail,
                "" if disk.ok else "free up disk space",
            )
        )
        writable = check_writable(self.i.data_dir)
        out.append(
            CheckResult(
                "data_dir",
                CheckStatus.PASS if writable.ok else CheckStatus.FAIL,
                writable.detail,
                "" if writable.ok else "fix the data directory permissions",
            )
        )
        try:
            self.i.journal.append(
                NewEvent(event_type=EventType.SYSTEM, payload={"preflight": "journal write probe"})
            )
            out.append(CheckResult("journal", CheckStatus.PASS, "journal writable"))
        except Exception as exc:
            out.append(
                CheckResult(
                    "journal",
                    CheckStatus.FAIL,
                    f"journal not writable: {exc}",
                    "check the database file and disk",
                )
            )
        return out

    async def _sessions(self) -> list[CheckResult]:
        out: list[CheckResult] = []
        needed = self.i.clock.now() + self.i.session_needed_for
        for name, adapter in self.i.adapters.items():
            expires = getattr(adapter, "session_expires_at", None)
            if expires is None:
                continue
            if expires <= self.i.clock.now():
                out.append(
                    CheckResult(
                        f"session:{name}",
                        CheckStatus.FAIL,
                        "broker session has expired",
                        "log in to the broker again",
                    )
                )
            elif expires < needed:
                out.append(
                    CheckResult(
                        f"session:{name}",
                        CheckStatus.FAIL,
                        f"broker session ends at {expires.isoformat()}, before the trading day is over",
                        "log in again to get a full-day token",
                    )
                )
            else:
                out.append(
                    CheckResult(
                        f"session:{name}", CheckStatus.PASS, f"valid until {expires.isoformat()}"
                    )
                )
        return out or [CheckResult("session", CheckStatus.PASS, "no broker uses expiring sessions")]

    async def _crypto_keys(self) -> list[CheckResult]:
        out: list[CheckResult] = []
        for name, adapter in self.i.adapters.items():
            probe = getattr(adapter, "withdrawals_disabled", None)
            if probe is None:
                continue
            state = await probe()
            if state is True:
                out.append(
                    CheckResult(f"crypto_key:{name}", CheckStatus.PASS, "API key cannot withdraw")
                )
            elif state is False:
                out.append(
                    CheckResult(
                        f"crypto_key:{name}",
                        CheckStatus.FAIL,
                        "API key can WITHDRAW funds",
                        "create a trade-only key with withdrawals disabled",
                    )
                )
            else:
                out.append(
                    CheckResult(
                        f"crypto_key:{name}",
                        CheckStatus.WARN,
                        "this exchange does not expose key permissions",
                        "make sure the key has withdrawals disabled in the exchange's settings",
                    )
                )
        return out

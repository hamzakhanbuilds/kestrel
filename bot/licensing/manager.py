"""License evaluation: what the product may do right now.

Rules (SPEC section 16, TASK_5 Part B):

* A valid license allows everything its tier and ceilings allow.
* After expiry there is a grace period (default 14 days): everything keeps working with loud warnings.
* **Restricted** states (expired beyond grace, invalid, revoked, wrong machine, clock set back): *new entries are frozen*; stops,
  exits and flatten orders keep working and open positions are never abandoned.  Nothing here ever cancels or closes anything.
* PAPER mode needs no license (evaluation); LIVE does.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path

from bot.core.enums import Mode
from bot.licensing.codec import RevocationList, verify_license, verify_revocations
from bot.licensing.errors import LicenseError
from bot.licensing.machine import machine_fingerprint
from bot.licensing.models import CORE_STRATEGY_IDS, Feature, LicenseClaims
from bot.licensing.state import LicenseState
from bot.risk.ceilings import SellerCeilings

__all__ = ["LicenseManager", "LicenseStateName", "LicenseStatus"]

EXPIRING_SOON = timedelta(days=14)
CLOCK_TOLERANCE = timedelta(days=1)


class LicenseStateName(StrEnum):
    VALID = "valid"
    EXPIRING = "expiring"
    GRACE = "grace"
    EXPIRED = "expired"
    INVALID = "invalid"
    REVOKED = "revoked"
    WRONG_MACHINE = "wrong_machine"
    CLOCK_ROLLBACK = "clock_rollback"
    MISSING = "missing"


_FULL = {LicenseStateName.VALID, LicenseStateName.EXPIRING, LicenseStateName.GRACE}


@dataclass(frozen=True)
class LicenseStatus:
    state: LicenseStateName
    message: str
    claims: LicenseClaims | None = None
    days_left: int | None = None  # negative once expired

    @property
    def entries_allowed(self) -> bool:
        return self.state in _FULL

    @property
    def exits_allowed(self) -> bool:
        return True  # always: positions are never abandoned


class LicenseManager:
    def __init__(
        self,
        *,
        license_text: str | None,
        trusted_keys: Mapping[str, bytes],
        state_file: Path,
        revocations_text: str | None = None,
        fingerprint: Callable[[], str | None] = machine_fingerprint,
    ) -> None:
        self._text, self._keys = license_text, dict(trusted_keys)
        self._state = LicenseState(state_file)
        self._fingerprint = fingerprint
        self._revoked = self._load_revocations(revocations_text)

    def _load_revocations(self, text: str | None) -> RevocationList | None:
        if not text:
            return None
        try:
            return verify_revocations(text, self._keys)
        except LicenseError:
            return None  # an unverifiable list is ignored, never trusted

    def evaluate(self, now: datetime | None = None) -> LicenseStatus:
        now = (now or datetime.now(UTC)).astimezone(UTC)
        if not self._text:
            return LicenseStatus(LicenseStateName.MISSING, "no license installed")
        try:
            claims = verify_license(self._text, self._keys)
        except LicenseError as exc:
            return LicenseStatus(LicenseStateName.INVALID, f"license rejected: {exc}")
        last = self._state.last_seen
        if last is not None and now < last - CLOCK_TOLERANCE:
            return LicenseStatus(
                LicenseStateName.CLOCK_ROLLBACK,
                f"the system clock is {last - now} behind the last time this product ran: fix the clock",
                claims,
            )
        self._state.record(now)
        if self._revoked is not None and claims.license_id in self._revoked.revoked:
            return LicenseStatus(LicenseStateName.REVOKED, "this license has been revoked", claims)
        if claims.machine_ids:
            mine = self._fingerprint()
            if mine is None or mine not in claims.machine_ids:
                return LicenseStatus(
                    LicenseStateName.WRONG_MACHINE,
                    "this license is bound to another machine: ask the seller for a transfer",
                    claims,
                )
        left = claims.expires_at - now
        days = (
            left.days if left >= timedelta(0) else -((-left).days + (1 if (-left).seconds else 0))
        )
        if left >= timedelta(0):
            if left <= EXPIRING_SOON:
                return LicenseStatus(
                    LicenseStateName.EXPIRING,
                    f"license expires in {days} day(s): renew it",
                    claims,
                    days,
                )
            return LicenseStatus(LicenseStateName.VALID, "license valid", claims, days)
        if -left <= timedelta(days=claims.grace_days):
            return LicenseStatus(
                LicenseStateName.GRACE,
                f"license EXPIRED {-days} day(s) ago; grace ends in {claims.grace_days + days} day(s): renew now",
                claims,
                days,
            )
        return LicenseStatus(
            LicenseStateName.EXPIRED,
            "license expired: new entries are frozen; stops and exits keep working. Renew to resume.",
            claims,
            days,
        )

    # ------------------------------------------------------------------ decisions
    def entry_gate(self, mode: Mode, now: datetime | None = None) -> str | None:
        """``None`` if new entries may go out, else the reason they are frozen (PAPER and backtests are always allowed)."""
        if mode is not Mode.LIVE:
            return None
        status = self.evaluate(now)
        return None if status.entries_allowed else status.message

    def check_adapter(self, name: str, now: datetime | None = None) -> str | None:
        status = self.evaluate(now)
        if status.claims is None:
            return status.message
        return (
            None
            if status.claims.allows_adapter(name)
            else f"{name} is not included in this license"
        )

    def check_broker_count(self, names: set[str], now: datetime | None = None) -> str | None:
        status = self.evaluate(now)
        if status.claims is None:
            return status.message
        if len(names) > status.claims.max_brokers:
            return f"this license allows {status.claims.max_brokers} broker(s), {len(names)} configured"
        return None

    def check_accounts(
        self, entries: Sequence[tuple[str, str]], now: datetime | None = None
    ) -> str | None:
        """``entries`` are ``(label, adapter)`` pairs.  A second account of the *same* broker needs the multi-account
        feature, and no broker may have more accounts than ``max_accounts`` (SPEC §16)."""
        status = self.evaluate(now)
        if status.claims is None:
            return status.message
        per_adapter: dict[str, list[str]] = {}
        for label, adapter in entries:
            per_adapter.setdefault(adapter, []).append(label)
        for adapter, labels in sorted(per_adapter.items()):
            if len(labels) > 1 and Feature.MULTI_ACCOUNT not in status.claims.features:
                return (
                    f"{len(labels)} accounts of {adapter} are configured ({', '.join(labels)}): "
                    "several accounts of one broker need the Enterprise (multi-account) license"
                )
            if len(labels) > status.claims.max_accounts:
                return (
                    f"this license allows {status.claims.max_accounts} account(s) per broker, "
                    f"{len(labels)} of {adapter} configured"
                )
        return None

    def has_feature(self, feature: Feature, now: datetime | None = None) -> bool:
        status = self.evaluate(now)
        return (
            status.claims is not None
            and status.entries_allowed
            and feature in status.claims.features
        )

    def strategy_allowed(self, strategy_id: str, now: datetime | None = None) -> bool:
        if self.has_feature(Feature.FULL_STRATEGY_LIBRARY, now):
            return True
        return strategy_id in CORE_STRATEGY_IDS and self.has_feature(Feature.CORE_STRATEGIES, now)

    def ceilings(self, now: datetime | None = None) -> SellerCeilings:
        """The signed ceilings.  Raises if there is no verifiable license (callers then trade nothing new)."""
        status = self.evaluate(now)
        if status.claims is None:
            raise LicenseError(status.message)
        return status.claims.ceilings

    def seller_jurisdictions(self, now: datetime | None = None) -> tuple[str, ...]:
        status = self.evaluate(now)
        return status.claims.seller_jurisdictions if status.claims else ()

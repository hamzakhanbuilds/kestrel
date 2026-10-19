"""The account registry (Task 9, Phase 1): which accounts exist, their status and their assignments.

It is the one place that decides whether another account may be added: the license is checked here, in code, and fails closed (a
license that cannot be read refuses).  It persists in the risk state store (the journal's key-value table), so it survives restarts.

Mode: one process runs one mode, so every account in a registry shares the registry's mode.  LIVE and PAPER accounts therefore can
never be combined into one basket or one total; a PAPER view belongs to a PAPER installation.

Adding an account here records it and refuses it if the license or the rules say no.  Building its adapter and wiring it into the
running OMS happens at start-up from ``config.yaml`` (one adapter per account, its own credentials under the account's name), so a
newly added account is live after the bot restarts; the dashboard says so.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from bot.accounts.models import (
    ACCOUNT_COLORS,
    Account,
    AccountColor,
    AccountStatus,
    Attestation,
    StrategyAssignment,
    account_id_pattern,
)
from bot.core.config import BrokerSettings
from bot.core.enums import Mode
from bot.risk.state import StateStore

__all__ = ["AccountError", "AccountRegistry"]

_KEY = "accounts"
_ID = re.compile(account_id_pattern())

# a refusal reason, or None to allow: (account labels with their broker types) -> reason
LicenseCheck = Callable[[Sequence[tuple[str, str]]], str | None]


class AccountError(Exception):
    """A change to the registry was refused.  The message says why, in words fit for the dashboard."""


class AccountRegistry:
    def __init__(
        self,
        store: StateStore,
        *,
        mode: Mode,
        license_check: LicenseCheck,
        now: Callable[[], datetime],
    ) -> None:
        if mode not in (Mode.LIVE, Mode.PAPER):
            raise AccountError("accounts exist in LIVE or PAPER mode")
        self._store = store
        self.mode = mode
        self._license_check = license_check
        self._now = now
        self._accounts: dict[str, Account] = {}
        saved = store.load(_KEY) or {}
        for raw in saved.get("accounts", []):
            account = Account.model_validate(raw)
            self._accounts[account.account_id] = account

    # ------------------------------------------------------------------ reading
    def all(self) -> list[Account]:
        return sorted(self._accounts.values(), key=lambda a: (a.created_at, a.account_id))

    def get(self, account_id: str) -> Account:
        try:
            return self._accounts[account_id]
        except KeyError:
            raise AccountError(f"there is no account called {account_id!r}") from None

    def __contains__(self, account_id: str) -> bool:
        return account_id in self._accounts

    def __len__(self) -> int:
        return len(self._accounts)

    def enabled(self) -> list[Account]:
        return [a for a in self.all() if a.status is not AccountStatus.DISABLED]

    def entries(self) -> list[tuple[str, str]]:
        """``(account_id, broker)`` for the license check: disabled accounts do not count, they hold no connection."""
        return [(a.account_id, a.broker) for a in self.enabled()]

    def license_refusal(self, entries: Sequence[tuple[str, str]]) -> str | None:
        """Why these accounts could not all exist under the licence (``None`` when they can)."""
        return self._license_check(entries)

    # ------------------------------------------------------------------ changing
    def _save(self) -> None:
        self._store.save(_KEY, {"accounts": [a.model_dump(mode="json") for a in self.all()]})

    def add(self, account: Account) -> Account:
        if account.account_id in self._accounts:
            raise AccountError(f"an account called {account.account_id!r} already exists")
        if account.mode is not self.mode:
            raise AccountError(
                f"this installation runs in {self.mode.value.upper()} mode: a "
                f"{account.mode.value.upper()} account cannot be added to it (LIVE and PAPER never mix)"
            )
        if account.status is not AccountStatus.DISABLED:
            refusal = self._license_check([*self.entries(), (account.account_id, account.broker)])
            if refusal:
                raise AccountError(refusal)  # fails closed: an unreadable license refuses too
        self._accounts[account.account_id] = account
        self._save()
        return account

    def _replace(self, account_id: str, **changes: Any) -> Account:
        current = self.get(account_id)
        updated = Account.model_validate({**current.model_dump(), **changes})
        self._accounts[account_id] = updated
        self._save()
        return updated

    def set_status(self, account_id: str, status: AccountStatus) -> Account:
        current = self.get(account_id)
        if status is not AccountStatus.DISABLED and current.status is AccountStatus.DISABLED:
            refusal = self._license_check([*self.entries(), (account_id, current.broker)])
            if refusal:
                raise AccountError(
                    refusal
                )  # re-enabling counts against the license like adding does
        return self._replace(account_id, status=status)

    def rename(
        self, account_id: str, display_name: str, color: AccountColor | None = None
    ) -> Account:
        return self._replace(
            account_id, display_name=display_name, **({"color": color} if color else {})
        )

    def assign_strategy(
        self, account_id: str, strategy_id: str, weight: Decimal = Decimal(1)
    ) -> Account:
        current = self.get(account_id)
        kept = [a for a in current.strategy_assignments if a.strategy_id != strategy_id]
        kept.append(StrategyAssignment(strategy_id=strategy_id, weight=weight))
        return self._replace(account_id, strategy_assignments=tuple(kept))

    def unassign_strategy(self, account_id: str, strategy_id: str) -> Account:
        current = self.get(account_id)
        kept = tuple(a for a in current.strategy_assignments if a.strategy_id != strategy_id)
        return self._replace(account_id, strategy_assignments=kept)

    def set_routing_tags(self, account_id: str, tags: Iterable[str]) -> Account:
        return self._replace(
            account_id, routing_tags=tuple(sorted({t.strip().lower() for t in tags if t.strip()}))
        )

    def accounts_for_strategy(self, strategy_id: str) -> list[tuple[Account, Decimal]]:
        """Where a strategy's signals may go, with the weight at each.  Enabled, connected accounts only."""
        found: list[tuple[Account, Decimal]] = []
        for account in self.enabled():
            for assignment in account.strategy_assignments:
                if assignment.strategy_id == strategy_id:
                    found.append((account, assignment.weight))
        return found

    def route(self, strategy_id: str, exchange: str, asset_class: str) -> list[tuple[str, Decimal]]:
        """Where a strategy's signal goes: the enabled, connected accounts it is assigned to, with their weights, narrowed by each
        account's routing tags.  An account with no tags takes any market; one with tags takes a signal only when one of them
        matches (``market:<exchange>``, ``asset:<class>`` or ``strategy:<id>``).  An empty answer means nowhere: never a default."""
        facts = {
            f"market:{exchange.lower()}",
            f"asset:{asset_class.lower()}",
            f"strategy:{strategy_id.lower()}",
        }
        out: list[tuple[str, Decimal]] = []
        for account, weight in self.accounts_for_strategy(strategy_id):
            if account.status is not AccountStatus.CONNECTED:
                continue
            if account.routing_tags and not facts.intersection(account.routing_tags):
                continue
            out.append((account.account_id, weight))
        return out

    def adopt_strategies(self, assignments: Iterable[tuple[str, str]]) -> int:
        """Give each configured ``(strategy, account)`` pair an assignment when the strategy has none yet, so an upgraded install
        keeps sending each strategy where it always did.  Returns how many were added."""
        added = 0
        for strategy_id, account_id in assignments:
            if account_id not in self._accounts or self.accounts_for_strategy(strategy_id):
                continue
            self.assign_strategy(account_id, strategy_id)
            added += 1
        return added

    # ------------------------------------------------------------------ migration of single-broker installs
    def adopt_configured(
        self, brokers: Iterable[BrokerSettings], *, base_currency: str
    ) -> list[Account]:
        """Create an account for every configured broker that has none yet.  An existing single-broker install ends up with one
        account and the same behaviour; the attestation says it was migrated, not freshly given."""
        created: list[Account] = []
        for index, setting in enumerate(brokers):
            if setting.name in self._accounts:
                continue
            at = self._now()
            account = Account(
                account_id=setting.name,
                broker=setting.adapter,
                display_name=setting.name,
                color=ACCOUNT_COLORS[(len(self._accounts) + index) % len(ACCOUNT_COLORS)],  # type: ignore[arg-type]
                mode=self.mode,
                base_currency=base_currency,
                owner_attestation=Attestation(
                    who="migrated from the existing configuration",
                    at=at,
                    statement="The owner configured this account before accounts were recorded.",
                )
                if self.mode is Mode.LIVE
                else None,
                created_at=at,
            )
            self._accounts[account.account_id] = account
            created.append(account)
        if created:
            self._save()
        return created

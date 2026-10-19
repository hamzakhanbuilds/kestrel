"""The account model (Task 9, Phase 1).

An *account* is one connected broker account that belongs to the customer.  Its ``account_id`` is the adapter-handle name used
everywhere else in the system (DECISIONS 105), so the OMS, the risk engine, reconciliation and the kill switch already key by it.

Rules the model enforces:

* LIVE accounts need an owner attestation (who, when): the platform is for a customer's own accounts, never other people's money.
* The mode is LIVE or PAPER; the two never mix inside one registry (see ``registry``).
* Limit overrides can only make an account *stricter*; they are applied on top of the customer's signed limits and the seller's
  ceilings and can never loosen either (see ``tighten``).
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from bot.core.currency import CurrencyCode
from bot.core.enums import Mode

__all__ = [
    "ACCOUNT_COLORS",
    "Account",
    "AccountStatus",
    "Attestation",
    "StrategyAssignment",
    "account_id_pattern",
]

# colour *names*; the dashboard maps each to a token (never a raw hex), so themes and contrast stay controlled
ACCOUNT_COLORS = ("russet", "ember", "teal", "plum", "slate", "moss", "sand", "rose")
AccountColor = Literal["russet", "ember", "teal", "plum", "slate", "moss", "sand", "rose"]


def account_id_pattern() -> str:
    return r"^[a-z0-9][a-z0-9_\-:]{0,31}$"  # the same shape as BrokerSettings.name


class AccountStatus(StrEnum):
    CONNECTED = "connected"
    TOKEN_EXPIRED = "token_expired"  # noqa: S105 - a status name, not a credential
    NEEDS_ATTENTION = "needs_attention"
    DISABLED = "disabled"

    @property
    def can_enter(self) -> bool:
        return self is AccountStatus.CONNECTED


class Attestation(BaseModel):
    """The customer's statement that they own this account, with who and when."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    who: str = Field(min_length=1, max_length=120)
    at: datetime
    statement: str = "I own this account and I am trading my own money."


class StrategyAssignment(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    strategy_id: str
    weight: Decimal = Field(
        default=Decimal(1), gt=0, le=1
    )  # a share of the strategy's signals sized at this account


class Account(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    account_id: str = Field(pattern=account_id_pattern())
    broker: str  # the adapter type: alpaca, zerodha, ibkr ...
    display_name: str = Field(min_length=1, max_length=60)
    color: AccountColor = "russet"
    mode: Mode
    base_currency: CurrencyCode = "USD"
    owner_attestation: Attestation | None = None
    status: AccountStatus = AccountStatus.CONNECTED
    risk_profile: str | None = None
    limit_overrides: dict[str, Decimal] = Field(
        default_factory=dict
    )  # stricter-only, validated where applied
    strategy_assignments: tuple[StrategyAssignment, ...] = ()
    routing_tags: tuple[str, ...] = ()
    created_at: datetime

    @field_validator("mode")
    @classmethod
    def _mode(cls, v: Mode) -> Mode:
        if v not in (Mode.LIVE, Mode.PAPER):
            raise ValueError("an account is LIVE or PAPER")
        return v

    @model_validator(mode="after")
    def _owner(self) -> Account:
        if self.mode is Mode.LIVE and self.owner_attestation is None:
            raise ValueError("a LIVE account needs the owner's attestation (who, and when)")
        ids = [a.strategy_id for a in self.strategy_assignments]
        if len(ids) != len(set(ids)):
            raise ValueError("a strategy can be assigned to an account once")
        return self

    @property
    def is_live(self) -> bool:
        return self.mode is Mode.LIVE

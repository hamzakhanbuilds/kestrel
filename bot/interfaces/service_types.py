"""The control plane's views, errors and constants.

Split out of ``bot.interfaces.service``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol

from bot.core.enums import Mode
from bot.core.journal import Journal
from bot.risk.switch_state import KillSwitchState

if TYPE_CHECKING:  # the desk imports this module
    pass

# "system": actions the bot takes on its own (outage auto-flatten, a demoted strategy's pause);
# they are audited like a person's, and no client can claim it (the control socket allows cli/hotkey)
SOURCES = ("dashboard", "telegram", "cli", "hotkey", "ai", "system")
ALERT_KINDS = ("drawdown_pct", "daily_loss_pct", "price_above", "price_below")
_ZERO = Decimal(0)
RAMP_DISABLE_TEXT = (
    "I understand that turning off the live ramp-up exposes my account to the full configured risk from the first day, "
    "and that the ramp-up exists to limit losses while the software is new to my account."
)


def _account_of(account_id: str | None, payload: Mapping[str, Any]) -> str | None:
    """The account an event belongs to: the journal column, else what the event itself recorded."""
    if account_id:
        return account_id
    for key in ("account_id", "adapter"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    inputs = payload.get("inputs")
    if isinstance(inputs, Mapping) and isinstance(inputs.get("adapter"), str):
        return str(inputs["adapter"])
    return None


class ControlError(RuntimeError):
    """The operation was refused; the message says why and what to do."""


class FeatureUnavailableError(ControlError):
    """The operation needs something that is not configured in this installation."""


class ComplianceExporter(Protocol):
    """Task 5 Part A: audit trail, tax lots and white-box strategy documents."""

    def export(
        self, kind: str, fmt: str, *, since: datetime | None = None, until: datetime | None = None
    ) -> bytes: ...

    def kinds(self) -> Sequence[str]: ...


@dataclass(frozen=True)
class AlertRule:
    rule_id: str
    kind: str
    threshold: Decimal
    instrument_key: str | None
    created_by: str
    created_at: datetime
    fired: bool = False


@dataclass(frozen=True)
class PositionView:
    adapter: str
    instrument_key: str
    quantity: Decimal
    avg_price: Decimal
    strategy_id: str
    product: str
    stop_price: Decimal | None
    stop_kind: str | None
    mark_price: Decimal | None
    unrealized_pnl: Decimal | None  # instrument currency, ``None`` without a mark


@dataclass(frozen=True)
class PnlView:
    currency: str
    equity: Decimal | None
    realized_today: Decimal
    realized_week: Decimal
    realized_total: Decimal
    partial: bool  # an account could not be read or converted: the equity is incomplete
    as_of: datetime


@dataclass(frozen=True)
class BrokerView:
    """One broker connection as the top bar shows it.  ``state`` is one of ``connected``, ``reconnecting``,
    ``login_needed`` and ``new_orders_paused``; ``detail`` is the plain reason when it is not ``connected``."""

    name: str
    state: str
    detail: str = ""


@dataclass(frozen=True)
class StrategyView:
    strategy_id: str
    version: str | None
    paused: bool
    paused_by: str | None
    breaker_paused: bool
    allocation_multiplier: Decimal | None
    ramp: str | None


@dataclass(frozen=True)
class StatusView:
    mode: Mode
    trading_active: bool
    kill_switch: KillSwitchState
    license: str | None
    strategies: list[StrategyView]
    daily_halt: bool
    weekly_halt: bool
    drawdown_halt: bool
    reconciliation: dict[str, str]
    open_positions: int
    as_of: datetime
    brokers: list[BrokerView] = field(default_factory=list)


def jsonable(value: Any) -> Any:
    """Plain JSON data from views: Decimal and datetime become strings, dataclasses and enums become dicts and values."""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [jsonable(v) for v in value]
    if hasattr(value, "__dataclass_fields__"):
        return {name: jsonable(getattr(value, name)) for name in value.__dataclass_fields__}
    return value


class StrategySwitchboard:
    """Which strategies a person has paused.  Persisted; the strategy runner asks :meth:`is_paused` before it emits a signal."""

    _KEY = "interfaces.switchboard"

    def __init__(self, journal: Journal) -> None:
        self._journal = journal
        found = journal.get_state(self._KEY)
        self._paused: dict[str, dict[str, str]] = dict(found[0].get("paused", {})) if found else {}

    def _save(self) -> None:
        self._journal.put_state(self._KEY, {"paused": self._paused})

    def pause(self, strategy_id: str, by: str, at: datetime, reason: str = "") -> None:
        self._paused[strategy_id] = {"by": by, "at": at.isoformat(), "reason": reason}
        self._save()

    def resume(self, strategy_id: str) -> bool:
        removed = self._paused.pop(strategy_id, None) is not None
        if removed:
            self._save()
        return removed

    def is_paused(self, strategy_id: str) -> bool:
        return strategy_id in self._paused

    def paused(self) -> dict[str, dict[str, str]]:
        return {k: dict(v) for k, v in self._paused.items()}

"""The control plane's parts and the helpers every part of it uses.

Split out of ``bot.interfaces.service``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bot.accounts import AccountRegistry
from bot.ai.service import AiService
from bot.core.clock import Clock
from bot.core.enums import Mode
from bot.core.journal import EventType, Journal, NewEvent
from bot.interfaces.modes import ModeController
from bot.interfaces.preflight import PreflightReport
from bot.interfaces.tickets import TradeTickets
from bot.learning.loop import AllocationBook
from bot.learning.promotion import PromotionPipeline
from bot.oms.baskets import BasketManager
from bot.oms.manager import OrderManager
from bot.risk.killswitch import KillSwitchController
from bot.risk.limits import RiskLimits
from bot.risk.reporting import LimitUtilization
from bot.risk.system import RiskSystem
from bot.risk.twofactor import ReArmAuthorizer

if TYPE_CHECKING:  # the desk imports this module
    from bot.interfaces.hamza import HamzaDesk
from bot.interfaces.service_types import (
    SOURCES,
    BrokerView,
    ComplianceExporter,
    ControlError,
    FeatureUnavailableError,
    StrategySwitchboard,
    jsonable,
)


@dataclass
class PlaneCore:
    """The control plane's parts and the helpers every part of it uses."""

    clock: Clock
    journal: Journal
    system: RiskSystem
    oms: OrderManager
    kill: KillSwitchController
    modes: ModeController
    authorizer: ReArmAuthorizer
    switchboard: StrategySwitchboard
    strategies: Callable[[], Sequence[tuple[str, str]]]  # enabled (strategy id, live version tag)
    pipeline: PromotionPipeline | None = None
    allocations: AllocationBook | None = None
    ai: AiService | None = None
    license_status: Callable[[], str] | None = None
    utilization: Callable[[], Awaitable[list[LimitUtilization]]] | None = None
    backtest: Callable[[str], Awaitable[dict[str, Any]]] | None = None
    exporter: ComplianceExporter | None = None
    reports_dir: Path | None = None  # where generated PDF reports are written
    save_limits: Callable[[RiskLimits], None] | None = None
    load_limits: Callable[[], RiskLimits] | None = None
    preflight: Callable[[], Awaitable[PreflightReport]] | None = None
    on_start: Callable[[], Awaitable[None]] | None = None
    on_stop: Callable[[], Awaitable[None]] | None = None
    trading_active_flag: Callable[[], bool] = field(default=lambda: False)
    trading_day: Callable[[], date] | None = None
    accounts: AccountRegistry | None = None
    baskets: BasketManager | None = None
    tickets: TradeTickets | None = None
    hamza: HamzaDesk | None = None

    # ------------------------------------------------------------------ helpers
    def _day(self) -> date:
        return self.trading_day() if self.trading_day else self.clock.now().date()

    def _audit(self, action: str, by: str, source: str, **details: Any) -> None:
        if source not in SOURCES:
            raise ControlError(f"unknown source {source!r}")
        if not by.strip():
            raise ControlError("the operation needs the name of the person asking")
        try:
            self.journal.append(
                NewEvent(
                    event_type=EventType.SYSTEM,
                    payload={
                        "control": action,
                        "by": by,
                        "source": source,
                        **{k: jsonable(v) for k, v in details.items()},
                    },
                )
            )
        except Exception as exc:
            raise ControlError(
                f"could not write the audit record ({exc}); nothing was changed"
            ) from exc

    def _need(self, feature: Any, what: str) -> Any:
        if feature is None:
            raise FeatureUnavailableError(f"{what} is not configured in this installation")
        return feature

    def confirm_code(self, user: str, code: str) -> None:
        """Raise ``ControlError`` unless ``code`` is the user's current authenticator code (it is consumed)."""
        self._check_2fa(user, code)

    def _check_2fa(self, user: str, code: str) -> None:
        if not self.authorizer.verify(user, code, self.clock.now()):
            raise ControlError("2FA code rejected: enter the current code from your authenticator")

    def confirm_person(self, action: str, *, user: str, code: str, source: str) -> None:
        """A person proves it is them (2FA) before ``action``; the request is audited."""
        self._check_2fa(user, code)
        self._audit(action, user, source)

    def record(self, action: str, *, by: str, source: str, **details: Any) -> None:
        self._audit(action, by, source, **details)

    def today(self) -> date:
        """The trading day the loss limits are counted over."""
        return self._day()

    # ================================================================== reads
    def current_mode(self) -> Mode:
        return self.modes.current

    def trading_active(self) -> bool:
        return self.trading_active_flag()

    def _market_of(self, strategy_id: str) -> str | None:
        for p in self.oms.positions():
            if p.strategy_id == strategy_id:
                spec = self.oms.spec_for(p.instrument_key)
                return spec.instrument.exchange if spec else None
        return None

    def brokers(self) -> list[BrokerView]:
        """Each adapter's connection as the order system sees it (read only; nothing here changes a connection)."""
        views: list[BrokerView] = []
        for name, handle in sorted(self.oms.handles.items()):
            if handle.blocked_reason:
                views.append(BrokerView(name, "login_needed", str(handle.blocked_reason)))
            elif not handle.usable:
                views.append(
                    BrokerView(name, "reconnecting", "the connection dropped; retrying by itself")
                )
            elif getattr(handle, "entries_blocked", None):
                views.append(BrokerView(name, "new_orders_paused", str(handle.entries_blocked)))
            else:
                views.append(BrokerView(name, "connected"))
        return views

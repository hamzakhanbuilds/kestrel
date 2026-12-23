"""The control plane: the one set of operations behind the dashboard, Telegram, the CLI and the local hotkey (TASK 4 Part D).

Every entry point calls these methods and nothing else, so they cannot drift apart: a test lists each operation with its
dashboard route and CLI command and fails when one is missing.  Rules:

* **Read operations** (``status``, ``pnl``, ``positions``, ``risk`` ...) return plain data and change nothing.
* **Write operations** take the *name of the person* and the *source* (dashboard, telegram, cli, hotkey, ai) and write an audit
  record to the journal first.  Operations that loosen anything (re-arm, mode switch, ramp-up off, approving a strategy version,
  saving limits) need that person's 2FA code, verified here, once, single-use.
* The kill switch (``freeze`` / ``flatten``) needs no code: it only ever makes the account safer.
* Nothing here can send an order except through the OMS and the Risk Engine's exit approval (``close_position`` asks the OMS to
  exit, which asks the Risk Engine); nothing here reads a signing key.
* A feature that is not configured raises :class:`FeatureUnavailableError` with what to configure; it is never silently faked.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from bot.accounts import AccountError, AccountRegistry, AccountStatus
from bot.ai.commands import (
    ClosePosition,
    Command,
    Freeze,
    PauseStrategy,
    ResumeStrategy,
    SetAlert,
    ShowPnl,
    ShowPositions,
    ShowRisk,
    Universe,
)
from bot.ai.service import AiService
from bot.core.clock import Clock
from bot.core.enums import Mode
from bot.core.journal import EventType, Journal, NewEvent
from bot.core.money import Money
from bot.interfaces.explain import explain_event
from bot.interfaces.modes import ModeController, OpenPositionInfo, SwitchResult
from bot.interfaces.preflight import PreflightReport
from bot.interfaces.tickets import TicketError, TradeTickets, basket_view
from bot.learning.loop import AllocationBook
from bot.learning.promotion import Candidate, PromotionPipeline, Stage
from bot.learning.versions import VersionError
from bot.oms.baskets import BasketManager
from bot.oms.manager import OrderManager
from bot.oms.recovery import accept_broker_position, reconcile_adapter
from bot.risk.killswitch import KillSwitchController, KillSwitchReport, ScopeReport
from bot.risk.limits import ProfileName, RiskLimits, limits_from_mapping, profile_limits
from bot.risk.reporting import LimitUtilization
from bot.risk.switch_state import KillSwitchState
from bot.risk.system import RiskSystem
from bot.risk.twofactor import ReArmAuthorizer

if TYPE_CHECKING:  # the desk imports this module
    from bot.interfaces.hamza import HamzaDesk

__all__ = [
    "SOURCES",
    "AlertRule",
    "BrokerView",
    "ComplianceExporter",
    "ControlCommandExecutor",
    "ControlError",
    "ControlPlane",
    "FeatureUnavailableError",
    "PnlView",
    "PositionView",
    "StatusView",
    "StrategySwitchboard",
    "StrategyView",
    "jsonable",
]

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


@dataclass
class ControlPlane:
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

    async def hamza_send(self, ticket_id: str, *, by: str) -> dict[str, Any]:
        """The Hamza desk's own trade: only while a person has it switched on (the desk checks)."""
        self._audit("hamza_send", by, "ai", ticket=ticket_id)
        try:
            return await self._need_tickets().send_from_desk(ticket_id, user=by)
        except TicketError as exc:
            raise ControlError(str(exc)) from exc

    def today(self) -> date:
        """The trading day the loss limits are counted over."""
        return self._day()

    # ================================================================== reads
    def current_mode(self) -> Mode:
        return self.modes.current

    def trading_active(self) -> bool:
        return self.trading_active_flag()

    def strategy_views(self) -> list[StrategyView]:
        breaker = set(self.system.breaker_state(self._day()).paused_strategies)
        paused = self.switchboard.paused()
        limits = self.system.effective_limits()
        out: list[StrategyView] = []
        for sid, version in self.strategies():
            ramp = None
            try:
                ramp = self.system.ramp.status(
                    limits, self.modes.current, sid, version, self._day()
                ).reason
            except Exception:  # a ramp read failing must not hide the strategy list
                ramp = None
            market = self._market_of(sid)
            out.append(
                StrategyView(
                    sid,
                    version,
                    sid in paused,
                    paused.get(sid, {}).get("by"),
                    sid in breaker,
                    self.allocations.multiplier(sid, market)
                    if self.allocations is not None and market
                    else None,
                    ramp,
                )
            )
        return out

    def _market_of(self, strategy_id: str) -> str | None:
        for p in self.oms.positions():
            if p.strategy_id == strategy_id:
                spec = self.oms.spec_for(p.instrument_key)
                return spec.instrument.exchange if spec else None
        return None

    def status(self) -> StatusView:
        state = self.system.breaker_state(self._day())
        return StatusView(
            mode=self.modes.current,
            trading_active=self.trading_active(),
            kill_switch=self.kill.state,
            license=self.license_status() if self.license_status else None,
            strategies=self.strategy_views(),
            daily_halt=state.daily_halt,
            weekly_halt=state.weekly_halt,
            drawdown_halt=state.drawdown_halt,
            reconciliation=self.system.reconciliation.flagged,
            open_positions=len(self.oms.positions()),
            as_of=self.clock.now(),
            brokers=self.brokers(),
        )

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

    def positions(self) -> list[PositionView]:
        out: list[PositionView] = []
        for p in self.oms.positions():
            protection = self.oms.store.protection(p.adapter, p.instrument_key)
            quote = self.oms.quotes.get(p.instrument_key)
            mark = quote.reference_price if quote is not None else None
            spec = self.oms.spec_for(p.instrument_key)
            pnl = None
            if mark is not None and spec is not None:
                pnl = (mark - p.avg_price) * p.quantity * spec.multiplier / spec.price_divisor
            out.append(
                PositionView(
                    p.adapter,
                    p.instrument_key,
                    p.quantity,
                    p.avg_price,
                    p.strategy_id,
                    p.product,
                    protection.stop_price if protection else None,
                    protection.kind if protection else None,
                    mark,
                    pnl,
                )
            )
        return sorted(out, key=lambda v: (v.adapter, v.instrument_key))

    async def pnl(self) -> PnlView:
        base = self.system.base_currency
        now = self.clock.now()
        equity: Decimal | None = _ZERO
        partial = False
        for adapter in self.oms.handles:
            handle = self.oms.handle(adapter)
            try:
                broker = handle.adapter
                summary = await handle.call(broker.account_summary, op="account_summary")
                money = summary.equity
                if money.currency != base:
                    if self.oms.fx is None:
                        raise ControlError("no FX service")
                    money = self.oms.fx.convert(money, base)
                equity = (equity or _ZERO) + money.amount
            except Exception:
                partial = True
        if not self.oms.handles:
            equity = None
        trades = self.journal.trades()
        day_start = datetime(now.year, now.month, now.day, tzinfo=now.tzinfo)
        week_start = day_start - timedelta(days=day_start.weekday())

        def total(since: datetime | None) -> Decimal:
            return sum(
                (
                    t.pnl_base.amount
                    for t in trades
                    if t.pnl_base.currency == base and (since is None or t.closed_at >= since)
                ),
                _ZERO,
            )

        return PnlView(base, equity, total(day_start), total(week_start), total(None), partial, now)

    async def accounts_overview(self) -> dict[str, Any]:
        """Every account as a card, and the combined total of the verified ones (Task 9).

        An account that is not verified (reconciliation flag, connection down, equity unreadable or stale FX) is shown with the
        reason and left out of the combined figures; it is never silently dropped and never guessed.
        """
        registry = self.accounts
        if registry is None:
            raise ControlError("accounts are not set up")
        base, day = self.system.base_currency, self._day()
        states = {b.name: b for b in self.brokers()}
        several = len(registry.enabled()) > 1
        cards: list[dict[str, Any]] = []
        combined = _ZERO
        counted = 0
        for account in registry.all():
            handle = self.oms.handles.get(account.account_id)
            link = states.get(account.account_id)
            flag = self.system.reconciliation.reason(account.account_id)
            card: dict[str, Any] = {
                "account_id": account.account_id,
                "display_name": account.display_name,
                "broker": account.broker,
                "color": account.color,
                "mode": account.mode.value,
                "status": account.status.value,
                "connection": link.state if link else "unknown",
                "kill_switch": self.system.kill_holder.account_state(account.account_id).value,
                "positions": len(self.oms.positions(account.account_id)),
                "currency": None,
                "equity": None,
                "equity_base": None,
                "change_today_base": None,
                "verified": False,
                "reason": None,
            }
            try:
                if handle is None:
                    raise ControlError(
                        "this account is not connected in this run (restart the bot to bring it online)"
                    )
                summary = await handle.call(handle.adapter.account_summary, op="account_summary")
                card["currency"], card["equity"] = summary.equity.currency, summary.equity.amount
                money = summary.equity
                if money.currency != base:
                    if self.oms.fx is None:
                        raise ControlError(
                            "no exchange rate to convert this account to the base currency"
                        )
                    money = self.oms.fx.convert(money, base)
                card["equity_base"] = money.amount
                board = (
                    self.system.engine.account_breakers(account.account_id)
                    if several
                    else self.system.breakers
                )
                start = board.state(day).day_start_equity
                if start is not None:
                    card["change_today_base"] = money.amount - start
            except Exception as exc:  # unreadable: shown with the reason, kept out of the total
                card["reason"] = str(exc) or type(exc).__name__
            if card["reason"] is None and flag:
                card["reason"] = f"its positions don't match the broker's: {flag}"
            if card["reason"] is None and account.status.value != "connected":
                card["reason"] = f"status: {account.status.value.replace('_', ' ')}"
            if card["reason"] is None and link is not None and link.state != "connected":
                card["reason"] = link.detail or link.state.replace("_", " ")
            card["verified"] = card["reason"] is None and card["equity_base"] is not None
            if card["verified"]:
                combined += card["equity_base"]
                counted += 1
            cards.append(card)
        exposure = self._exposure_by_instrument(base)
        for card in cards:
            mine = [
                h
                for row in exposure
                for h in row["holders"]
                if h["account_id"] == card["account_id"]
            ]
            gross = sum(
                (abs(Decimal(h["notional_base"])) for h in mine if h["notional_base"] is not None),
                _ZERO,
            )
            card["gross_exposure_base"] = gross
            equity = card["equity_base"]
            card["gross_exposure_x"] = (gross / equity) if equity else None
            change, start = (
                card["change_today_base"],
                (equity - card["change_today_base"])
                if equity is not None and card["change_today_base"] is not None
                else None,
            )
            card["daily_loss_pct"] = (
                (-change / start * 100)
                if change is not None and start and change < 0
                else _ZERO
                if change is not None
                else None
            )
        verified = [c for c in cards if c["verified"]]
        portfolio_gross = sum((c["gross_exposure_base"] for c in verified), _ZERO)
        known_change = [
            c["change_today_base"] for c in verified if c["change_today_base"] is not None
        ]
        portfolio_change = sum(known_change, _ZERO)
        portfolio_start = combined - portfolio_change if counted else _ZERO
        return {
            "base_currency": base,
            "mode": self.modes.current.value,
            "exposure": exposure,
            "portfolio": {
                "gross_exposure_base": portfolio_gross,
                "gross_exposure_x": (portfolio_gross / combined) if counted and combined else None,
                "change_today_base": portfolio_change if known_change else None,
                "daily_loss_pct": (-portfolio_change / portfolio_start * 100)
                if counted and portfolio_start and portfolio_change < 0
                else _ZERO,
                "limits": self._portfolio_limits(),
            },
            "accounts": cards,
            "combined": {
                "equity_base": combined if counted else None,
                "accounts_counted": counted,
                "accounts_total": len(cards),
                "excluded": [c["account_id"] for c in cards if not c["verified"]],
                "note": None
                if counted == len(cards)
                else "Some accounts are left out of the total until they are verified.",
            },
            "as_of": self.clock.now(),
        }

    # ---- one account (Task 9, Phase 6.5)
    def _registry(self) -> AccountRegistry:
        if self.accounts is None:
            raise FeatureUnavailableError("accounts are not set up")
        return self.accounts

    async def account_detail(self, account_id: str) -> dict[str, Any]:
        registry = self._registry()
        try:
            account = registry.get(account_id)
        except AccountError as exc:
            raise ControlError(str(exc)) from exc
        overview = await self.accounts_overview()
        card = next(c for c in overview["accounts"] if c["account_id"] == account_id)
        handle = self.oms.handles.get(account_id)
        return {
            **card,
            "attestation": account.owner_attestation.model_dump(mode="json")
            if account.owner_attestation
            else None,
            "created_at": account.created_at,
            "strategies": [
                {"strategy_id": a.strategy_id, "weight": a.weight}
                for a in account.strategy_assignments
            ],
            "routing_tags": list(account.routing_tags),
            "reconciliation": self.system.reconciliation.reason(account_id) or "matches the broker",
            "session": (
                f"login needed: {handle.blocked_reason}"
                if handle is not None and handle.blocked_reason
                else "this broker does not report when its login expires"
                if handle is not None
                else "not connected in this run"
            ),
            "exposure": [
                r
                for r in overview["exposure"]
                if any(h["account_id"] == account_id for h in r["holders"])
            ],
            "portfolio_limits": overview["portfolio"]["limits"],
            "baskets": [
                b
                for b in self.baskets_recent()
                if any(leg["account_id"] == account_id for leg in b["legs"])
            ][:10],
            "performance": self.performance_by_account().get(account_id),
        }

    def performance_by_account(self) -> dict[str, dict[str, Any]]:
        """Closed trades per account: count, realized result, costs and slippage in the base currency, as measured, so
        brokers' costs can be compared.  Trades recorded before accounts existed are filed under ""."""
        out: dict[str, dict[str, Any]] = {}
        for t in self.journal.trades():
            row = out.setdefault(
                t.account_id or "",
                {
                    "trades": 0,
                    "realized_base": _ZERO,
                    "costs_base": _ZERO,
                    "slippage_base": _ZERO,
                    "currency": t.pnl_base.currency,
                },
            )
            row["trades"] += 1
            row["realized_base"] += t.pnl_base.amount
            row["costs_base"] += t.costs.amount
            if t.slippage is not None and t.slippage.currency == t.pnl_base.currency:
                row["slippage_base"] += t.slippage.amount
        return out

    def account_update(
        self,
        account_id: str,
        *,
        by: str,
        source: str,
        display_name: str | None = None,
        color: str | None = None,
        routing_tags: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        registry = self._registry()
        self._audit("account_update", by, source, account=account_id)
        try:
            if display_name is not None or color is not None:
                current = registry.get(account_id)
                registry.rename(account_id, display_name or current.display_name, color)  # type: ignore[arg-type]
            if routing_tags is not None:
                registry.set_routing_tags(account_id, routing_tags)
            return registry.get(account_id).model_dump(mode="json")
        except (AccountError, ValueError) as exc:
            raise ControlError(str(exc).splitlines()[0]) from exc

    def account_assign(
        self, account_id: str, strategy_id: str, weight: Decimal | None, *, by: str, source: str
    ) -> dict[str, Any]:
        registry = self._registry()
        self._audit(
            "account_assign",
            by,
            source,
            account=account_id,
            strategy=strategy_id,
            weight=str(weight),
        )
        known = {sid for sid, _ in self.strategies()}
        try:
            if weight is None or weight == 0:
                registry.unassign_strategy(account_id, strategy_id)
            elif strategy_id not in known:
                raise ControlError(f"unknown strategy {strategy_id!r}")
            else:
                registry.assign_strategy(account_id, strategy_id, weight)
            return registry.get(account_id).model_dump(mode="json")
        except (AccountError, ValueError) as exc:
            raise ControlError(str(exc).splitlines()[0]) from exc

    async def account_disable(
        self, account_id: str, *, by: str, source: str, confirm_open_positions: bool = False
    ) -> dict[str, Any]:
        """Disconnect an account: no new orders go there.  Open positions are NOT closed: their stops stay where the broker
        holds them.  With positions open this needs an explicit confirmation."""
        registry = self._registry()
        held = [p for p in self.oms.positions(account_id) if p.quantity != 0]
        if held and not confirm_open_positions:
            raise ControlError(
                f"{account_id} has {len(held)} open position(s). Disconnecting stops new orders there but does not close them; "
                "their protective stops stay at the broker. Confirm to go ahead, or flatten the account first."
            )
        self._audit("account_disable", by, source, account=account_id, open_positions=len(held))
        report = await self.kill.freeze_scope(
            "account", account_id, "account disconnected", f"{source}:{by}"
        )
        try:
            registry.set_status(account_id, AccountStatus.DISABLED)
        except AccountError as exc:
            raise ControlError(str(exc)) from exc
        return {
            "account_id": account_id,
            "status": "disabled",
            "open_positions": len(held),
            "freeze": report,
        }

    def account_enable(self, account_id: str, *, by: str, source: str) -> dict[str, Any]:
        registry = self._registry()
        self._audit("account_enable", by, source, account=account_id)
        try:
            registry.set_status(
                account_id, AccountStatus.CONNECTED
            )  # counts against the licence again
        except AccountError as exc:
            raise ControlError(str(exc)) from exc
        held = self.system.kill_holder.account_state(account_id)
        return {
            "account_id": account_id,
            "status": "connected",
            "note": None
            if held is KillSwitchState.ARMED
            else "Trading there is still stopped by the kill switch: re-arm it with your authenticator code.",
        }

    def _portfolio_limits(self) -> dict[str, Any]:
        limits = self.system.effective_limits()
        return {
            "max_daily_loss_pct": limits.max_daily_loss_pct,
            "max_gross_exposure_x": limits.max_gross_exposure,
            "max_drawdown_pct": limits.max_drawdown_pct,
        }

    def _exposure_by_instrument(self, base: str) -> list[dict[str, Any]]:
        """Where each instrument is held, account by account, in the base currency (marks from the last quote).  A row is marked
        ``opposite`` when one account is long and another short the same thing: an accidental hedge that costs fees twice."""
        rows: dict[str, dict[str, Any]] = {}
        for p in self.oms.positions():
            if p.quantity == 0:
                continue
            spec = self.oms.spec_for(p.instrument_key)
            quote = self.oms.quotes.get(p.instrument_key)
            mark = (quote.reference_price if quote is not None else None) or p.avg_price
            notional: Decimal | None = None
            if spec is not None:
                local = spec.notional(mark, p.quantity)
                try:
                    money = local if local.currency == base else self.oms.fx.convert(local, base)
                    notional = money.amount
                except Exception:
                    notional = None  # no rate: shown as unknown, never guessed
            row = rows.setdefault(
                p.instrument_key,
                {
                    "instrument": p.instrument_key,
                    "net_base": _ZERO,
                    "holders": [],
                    "opposite": False,
                    "complete": True,
                },
            )
            row["holders"].append(
                {"account_id": p.adapter, "quantity": p.quantity, "notional_base": notional}
            )
            if notional is None:
                row["complete"] = False
            else:
                row["net_base"] += notional
        for row in rows.values():
            signs = {h["quantity"] > 0 for h in row["holders"]}
            row["opposite"] = len(signs) > 1
        return sorted(rows.values(), key=lambda r: -abs(r["net_base"]))

    async def risk(self) -> dict[str, Any]:
        view = self.system.read_only_view()
        day = self._day()
        utilization: list[LimitUtilization] = []
        if self.utilization is not None:
            utilization = await self.utilization()
        limits = view.limits()
        return {
            "limits": limits.model_dump(mode="json"),
            "breakers": view.breakers(day),
            "kill_switch": view.kill_switch(),
            "ramp_up": {
                sid: view.ramp_up(self.modes.current, sid, version, day).reason
                for sid, version in self.strategies()
            },
            "utilization": utilization,
            "recent_decisions": view.recent_decisions(20),
        }

    def journal_events(
        self, *, event_type: str | None = None, since_seq: int = 0, limit: int = 100
    ) -> list[dict[str, Any]]:
        try:
            kind = EventType(event_type) if event_type else None
        except ValueError:
            raise ControlError(f"unknown event type {event_type!r}") from None
        events = self.journal.events(
            event_type=kind, since_seq=since_seq, limit=max(1, min(limit, 1000))
        )
        return [
            {"seq": e.seq, "ts": e.ts, "type": e.event_type.value, "payload": e.payload}
            for e in events
        ]

    def activity(
        self,
        *,
        limit: int = 40,
        category: str | None = None,
        include_hidden: bool = False,
        before_seq: int | None = None,
    ) -> dict[str, Any]:
        """The journal as plain sentences, newest first (Task 8). Each entry is a deterministic explanation of one
        event: what happened, why, and what the customer can do, with a link back to the event it came from."""
        window = 600  # the most recent events scanned; the journal is append-only with contiguous sequence numbers
        last = self.journal.count_events()
        since = max(0, (before_seq - 1 if before_seq else last) - window)
        stored = self.journal.events(since_seq=since, limit=window)
        out: list[dict[str, Any]] = []
        for e in reversed(stored):
            if before_seq and e.seq >= before_seq:
                continue
            x = explain_event(
                {
                    "seq": e.seq,
                    "ts": e.ts.isoformat(),
                    "type": e.event_type.value,
                    "phase": e.phase.value if e.phase else None,
                    "entity_type": e.entity_type,
                    "payload": e.payload,
                },
                currency=self.system.base_currency,
            )
            if (x.hidden and not include_hidden) or (category and x.category != category):
                continue
            item = asdict(x)
            item["account"] = _account_of(
                e.account_id, e.payload
            )  # every entry names its account, when it has one
            item["basket_id"] = e.basket_id
            out.append(item)
            if len(out) >= max(1, min(limit, 200)):
                break
        return {
            "items": out,
            "currency": self.system.base_currency,
            "as_of": self.clock.now().isoformat(),
        }

    def allocation(self) -> dict[str, Any]:
        if self.allocations is None:
            raise FeatureUnavailableError(
                "the learning loop is not configured in this installation"
            )
        return {
            market: self.allocations.latest(market)
            for market in sorted({self._market_name(p) for p in self.oms.positions()})
        }

    def _market_name(self, position: Any) -> str:
        spec = self.oms.spec_for(position.instrument_key)
        return spec.instrument.exchange if spec else "unknown"

    def reconciliation(self) -> dict[str, str]:
        return self.system.reconciliation.flagged

    def alerts(self, limit: int = 50) -> list[dict[str, Any]]:
        sink = self.system.alerts
        items = getattr(sink, "alerts", [])
        return [
            {"at": a.at, "level": a.level.value, "code": a.code, "message": a.message}
            for a in list(items)[-limit:]
        ][::-1]

    def candidates(self) -> list[Candidate]:
        return self._need(self.pipeline, "the promotion pipeline").candidates()

    # ================================================================== kill switch
    async def freeze(
        self, *, by: str, source: str, reason: str = "manual freeze"
    ) -> KillSwitchReport:
        self._audit("freeze", by, source, reason=reason)
        return await self.kill.freeze(reason, f"{source}:{by}")

    async def flatten(
        self, *, by: str, source: str, reason: str = "manual flatten"
    ) -> KillSwitchReport:
        self._audit("flatten", by, source, reason=reason)
        return await self.kill.flatten(reason, f"{source}:{by}")

    # ---- the same, for one account, every account at one broker, or everything (Task 9)
    @staticmethod
    def _scope(kind: str, target: str | None) -> tuple[str, str | None]:
        if kind not in ("account", "broker", "all"):
            raise ControlError(f"unknown scope {kind!r}: use account, broker or all")
        if kind != "all" and not target:
            raise ControlError(f"name the {kind}")
        return kind, (None if kind == "all" else target)

    async def freeze_scope(
        self,
        kind: str,
        target: str | None = None,
        *,
        by: str,
        source: str,
        reason: str = "manual freeze",
    ) -> ScopeReport:
        kind, target = self._scope(kind, target)
        self._audit("freeze", by, source, reason=reason, scope=kind, target=target)
        try:
            return await self.kill.freeze_scope(kind, target, reason, f"{source}:{by}")
        except ValueError as exc:
            raise ControlError(str(exc)) from exc

    async def flatten_scope(
        self,
        kind: str,
        target: str | None = None,
        *,
        by: str,
        source: str,
        reason: str = "manual flatten",
    ) -> ScopeReport:
        kind, target = self._scope(kind, target)
        self._audit("flatten", by, source, reason=reason, scope=kind, target=target)
        try:
            return await self.kill.flatten_scope(kind, target, reason, f"{source}:{by}")
        except ValueError as exc:
            raise ControlError(str(exc)) from exc

    def rearm_scope(
        self, kind: str, target: str | None = None, *, user: str, code: str, source: str
    ) -> bool:
        kind, target = self._scope(kind, target)
        self._audit("rearm_kill_switch", user, source, scope=kind, target=target)
        try:
            return self.kill.rearm_scope(kind, target, user, code, self.authorizer)
        except ValueError as exc:
            raise ControlError(str(exc)) from exc

    # ---- the multi-account trade ticket (Task 9)
    def _need_tickets(self) -> TradeTickets:
        if self.tickets is None:
            raise FeatureUnavailableError("the trade ticket is not set up in this installation")
        return self.tickets

    def ticket_accounts(self, instrument_key: str) -> list[dict[str, Any]]:
        return self._need_tickets().accounts_for(instrument_key)

    def ticket_preview(
        self, form: Mapping[str, Any], accounts: Sequence[str], *, by: str
    ) -> dict[str, Any]:
        try:
            return self._need_tickets().preview(form, accounts, user=by)
        except TicketError as exc:
            raise ControlError(str(exc)) from exc

    async def ticket_send(
        self,
        ticket_id: str,
        *,
        by: str,
        source: str,
        code: str | None = None,
        sequential: bool = False,
    ) -> dict[str, Any]:
        self._audit("ticket_send", by, source, ticket=ticket_id)
        try:
            return await self._need_tickets().send(
                ticket_id, user=by, code=code, authorizer=self.authorizer, sequential=sequential
            )
        except TicketError as exc:
            raise ControlError(str(exc)) from exc

    def baskets_recent(self) -> list[dict[str, Any]]:
        if self.baskets is None:
            return []
        return [basket_view(b) for b in self.baskets.recent()[:30]]

    def find_instruments(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        q = query.strip().lower()
        found = []
        for key, spec in sorted(self.oms.specs.items()):
            if not q or q in key.lower() or q in (spec.name or "").lower():
                found.append(
                    {
                        "key": key,
                        "symbol": spec.instrument.symbol,
                        "name": spec.name,
                        "exchange": spec.instrument.exchange,
                        "currency": spec.instrument.currency,
                    }
                )
        return found[:limit]

    def quote_of(self, instrument_key: str) -> dict[str, Any]:
        quote = self.oms.quotes.get(instrument_key)
        if quote is None:
            return {"instrument": instrument_key, "available": False}
        return {
            "instrument": instrument_key,
            "available": True,
            "bid": quote.bid,
            "ask": quote.ask,
            "last": quote.last,
        }

    def rearm_kill_switch(self, *, user: str, code: str, source: str) -> bool:
        self._audit("rearm_kill_switch", user, source)
        return self.kill.rearm(user, code, self.authorizer)

    def rearm_drawdown(
        self, *, user: str, code: str, source: str, new_high_water_mark: Money
    ) -> bool:
        self._audit("rearm_drawdown", user, source)
        return self.system.breakers.rearm_drawdown(
            user, code, self.authorizer, self.clock.now(), new_high_water_mark
        )

    # ================================================================== strategies
    def pause(self, strategy_id: str, *, by: str, source: str, reason: str = "") -> None:
        self._known_strategy(strategy_id)
        self._audit("pause", by, source, strategy_id=strategy_id, reason=reason)
        self.switchboard.pause(strategy_id, by, self.clock.now(), reason)

    def resume(self, strategy_id: str, *, by: str, source: str) -> None:
        self._known_strategy(strategy_id)
        if self.kill.state is not KillSwitchState.ARMED:
            raise ControlError(
                "the kill switch is not armed: re-arm it (with 2FA) before resuming strategies"
            )
        self._audit("resume", by, source, strategy_id=strategy_id)
        if not self.switchboard.resume(strategy_id):
            raise ControlError(f"{strategy_id} was not paused")

    def _known_strategy(self, strategy_id: str) -> None:
        if strategy_id not in {sid for sid, _ in self.strategies()}:
            raise ControlError(
                f"unknown strategy {strategy_id!r}; running: {', '.join(sid for sid, _ in self.strategies())}"
            )

    async def start_trading(self, *, by: str, source: str) -> None:
        hook = self._need(self.on_start, "starting trading from here")
        if self.kill.state is not KillSwitchState.ARMED:
            raise ControlError("the kill switch is not armed: re-arm it first")
        self._audit("start_trading", by, source, mode=self.modes.current)
        await hook()

    async def stop_trading(self, *, by: str, source: str) -> None:
        hook = self._need(self.on_stop, "stopping trading from here")
        self._audit("stop_trading", by, source)
        await hook()

    async def close_position(
        self,
        adapter: str,
        instrument_key: str,
        *,
        by: str,
        source: str,
        fraction: Decimal = Decimal(1),
    ) -> bool:
        """Close part or all of a position through the OMS (which asks the Risk Engine to approve the exit)."""
        if not Decimal(0) < fraction <= Decimal(1):
            raise ControlError("fraction must be in (0, 1]")
        if self.oms.store.position(adapter, instrument_key) is None:
            raise ControlError(f"no open position in {instrument_key} at {adapter}")
        self._audit(
            "close_position",
            by,
            source,
            adapter=adapter,
            instrument=instrument_key,
            fraction=fraction,
        )
        order = await self.oms.exit_position(
            adapter, instrument_key, reason=f"closed by {source}:{by}", fraction=fraction
        )
        return order is not None

    # ================================================================== modes and limits
    async def switch_mode(
        self,
        target: Mode,
        *,
        user: str,
        code: str,
        source: str,
        confirm_open_positions: bool = False,
        flatten: bool = False,
    ) -> SwitchResult:
        self._audit("switch_mode", user, source, target=target)
        from bot.interfaces.modes import ModeSwitchError  # noqa: PLC0415

        try:
            return await self.modes.switch(
                target,
                user=user,
                code=code,
                confirm_open_positions=confirm_open_positions,
                flatten=flatten,
            )
        except ModeSwitchError as exc:
            raise ControlError(str(exc)) from exc

    def open_positions_info(self) -> list[OpenPositionInfo]:
        return [
            OpenPositionInfo(p.adapter, p.instrument_key, p.quantity) for p in self.oms.positions()
        ]

    def set_limits(
        self,
        *,
        user: str,
        code: str,
        source: str,
        profile: str | None = None,
        overrides: Mapping[str, Any] | None = None,
    ) -> RiskLimits:
        """Save new limits (re-signs the file).  Anything above the license ceilings is refused by the writer."""
        save = self._need(self.save_limits, "saving risk limits")
        load = self._need(self.load_limits, "reading risk limits")
        self._check_2fa(user, code)
        self._audit("set_limits", user, source, profile=profile, overrides=dict(overrides or {}))
        current = load()
        base = (
            profile_limits(ProfileName(profile)).model_dump() if profile else current.model_dump()
        )
        try:
            new = limits_from_mapping({**base, **dict(overrides or {})})
            save(new)
        except Exception as exc:
            raise ControlError(f"the limits were not saved: {exc}") from exc
        return new

    def acknowledge_ramp_disable(self, *, user: str, code: str, source: str, text: str) -> None:
        """Record the acknowledgment the Risk Engine requires before the live ramp-up can be switched off."""
        self._check_2fa(user, code)
        if text.strip() != RAMP_DISABLE_TEXT:
            raise ControlError("type the confirmation text exactly as shown")
        self._audit("acknowledge_ramp_disable", user, source)
        self.system.ramp.acknowledge_disable(user, text, self.clock.now())

    # ================================================================== promotion pipeline
    def approve_candidate(
        self, candidate_id: str, *, user: str, code: str, source: str
    ) -> Candidate:
        pipeline = self._need(self.pipeline, "the promotion pipeline")
        self._check_2fa(user, code)
        self._audit("approve_candidate", user, source, candidate=candidate_id)
        try:
            return pipeline.approve(candidate_id, approved_by=user, now=self.clock.now())
        except Exception as exc:
            raise ControlError(str(exc)) from exc

    def reject_candidate(
        self, candidate_id: str, *, by: str, source: str, reason: str
    ) -> Candidate:
        pipeline = self._need(self.pipeline, "the promotion pipeline")
        self._audit("reject_candidate", by, source, candidate=candidate_id, reason=reason)
        try:
            return pipeline.reject(candidate_id, by=by, reason=reason, now=self.clock.now())
        except Exception as exc:
            raise ControlError(str(exc)) from exc

    def rollback_strategy(self, strategy_id: str, *, by: str, source: str) -> str:
        pipeline = self._need(self.pipeline, "the promotion pipeline")
        self._known_strategy(strategy_id)
        self._audit("rollback_strategy", by, source, strategy_id=strategy_id)
        try:
            return pipeline.rollback(strategy_id, by=by, now=self.clock.now()).tag
        except VersionError as exc:
            raise ControlError(str(exc)) from exc

    def pending_approvals(self) -> list[Candidate]:
        return self._need(self.pipeline, "the promotion pipeline").candidates(
            stage=Stage.AWAITING_APPROVAL
        )

    # ================================================================== reconciliation
    async def resolve_reconciliation(
        self, adapter: str, instrument_key: str, *, by: str, source: str
    ) -> bool:
        """Accept the broker's position as the truth for one instrument, then re-check the whole adapter."""
        if adapter not in self.oms.handles:
            raise ControlError(f"unknown adapter {adapter!r}")
        self._audit(
            "resolve_reconciliation", by, source, adapter=adapter, instrument=instrument_key
        )
        await accept_broker_position(self.oms, adapter, instrument_key)
        report = await reconcile_adapter(self.oms, adapter)
        return report.clean

    # ================================================================== backtest, exports, preflight
    async def run_backtest(self, strategy_id: str, *, by: str, source: str) -> dict[str, Any]:
        runner = self._need(self.backtest, "the backtest runner")
        self._audit("run_backtest", by, source, strategy_id=strategy_id)
        return await runner(strategy_id)

    def export_kinds(self) -> list[str]:
        return list(self._need(self.exporter, "compliance exports").kinds())

    def export(
        self,
        kind: str,
        fmt: str,
        *,
        by: str,
        source: str,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> bytes:
        exporter = self._need(self.exporter, "compliance exports")
        if kind not in exporter.kinds():
            raise ControlError(f"unknown export {kind!r}; available: {', '.join(exporter.kinds())}")
        self._audit("export", by, source, kind=kind, fmt=fmt)
        return exporter.export(kind, fmt, since=since, until=until)

    def reports_folder(self, period: str, *, by: str, source: str) -> Path:
        """Where a PDF report may be written (audited); a typed error if no reports folder is configured."""
        if self.reports_dir is None:
            raise FeatureUnavailableError("PDF reports are not configured in this installation")
        self._audit("report_pdf", by, source, period=period)
        return self.reports_dir

    async def run_preflight(self, *, by: str, source: str) -> PreflightReport:
        runner = self._need(self.preflight, "the live preflight")
        self._audit("preflight", by, source)
        return await runner()

    # ================================================================== alert rules
    def alert_rules(self) -> list[AlertRule]:
        found = self.journal.get_state("interfaces.alert_rules")
        rows = found[0].get("rules", []) if found else []
        return [
            AlertRule(
                r["rule_id"],
                r["kind"],
                Decimal(r["threshold"]),
                r.get("instrument_key"),
                r["created_by"],
                datetime.fromisoformat(r["created_at"]),
                bool(r.get("fired", False)),
            )
            for r in rows
        ]

    def _save_rules(self, rules: Sequence[AlertRule]) -> None:
        self.journal.put_state(
            "interfaces.alert_rules",
            {
                "rules": [
                    {
                        "rule_id": r.rule_id,
                        "kind": r.kind,
                        "threshold": format(r.threshold, "f"),
                        "instrument_key": r.instrument_key,
                        "created_by": r.created_by,
                        "created_at": r.created_at.isoformat(),
                        "fired": r.fired,
                    }
                    for r in rules
                ]
            },
        )

    def set_alert(
        self, kind: str, threshold: Decimal, instrument_key: str | None, *, by: str, source: str
    ) -> AlertRule:
        if kind not in ALERT_KINDS:
            raise ControlError(
                f"unknown alert kind {kind!r}; choose one of {', '.join(ALERT_KINDS)}"
            )
        if not threshold.is_finite() or threshold <= 0:
            raise ControlError("the alert threshold must be a positive number")
        if kind.startswith("price_") and not instrument_key:
            raise ControlError("a price alert needs an instrument")
        self._audit(
            "set_alert", by, source, kind=kind, threshold=threshold, instrument=instrument_key
        )
        rules = self.alert_rules()
        rule = AlertRule(
            f"a{len(rules) + 1}-{int(self.clock.now().timestamp())}",
            kind,
            threshold,
            instrument_key,
            by,
            self.clock.now(),
        )
        self._save_rules([*rules, rule])
        return rule

    def evaluate_alert_rules(
        self, *, drawdown_pct: Decimal | None, daily_loss_pct: Decimal | None
    ) -> list[AlertRule]:
        """Rules that fire now (each fires once).  The caller pushes them to the notifiers."""
        fired: list[AlertRule] = []
        updated: list[AlertRule] = []
        for r in self.alert_rules():
            hit = False
            if not r.fired:
                if r.kind == "drawdown_pct" and drawdown_pct is not None:
                    hit = drawdown_pct >= r.threshold
                elif r.kind == "daily_loss_pct" and daily_loss_pct is not None:
                    hit = daily_loss_pct >= r.threshold
                elif r.instrument_key is not None:
                    quote = self.oms.quotes.get(r.instrument_key)
                    price = quote.reference_price if quote else None
                    if price is not None:
                        hit = (
                            price >= r.threshold
                            if r.kind == "price_above"
                            else price <= r.threshold
                        )
            if hit:
                fired.append(r)
                updated.append(
                    AlertRule(
                        r.rule_id,
                        r.kind,
                        r.threshold,
                        r.instrument_key,
                        r.created_by,
                        r.created_at,
                        True,
                    )
                )
            else:
                updated.append(r)
        if fired:
            self._save_rules(updated)
        return fired

    # ================================================================== AI
    async def ask(self, question: str, *, user: str) -> str:
        ai = self._need(self.ai, "the AI assistant")
        pnl = await self.pnl()
        facts = {
            "mode": self.modes.current.value,
            "positions": [jsonable(p) for p in self.positions()],
            "pnl": jsonable(pnl),
            "kill_switch": self.kill.state.value,
            "strategies": [jsonable(s) for s in self.strategy_views()],
        }
        return await ai.research.ask(question, facts)

    def universe(self) -> Universe:
        return Universe(
            strategies=frozenset(sid for sid, _ in self.strategies()),
            held_instruments=frozenset(p.instrument_key for p in self.oms.positions()),
            instruments=frozenset(self.oms.specs),
        )

    async def command(self, text: str, *, user: str) -> Any:
        """Free text -> a typed command or a pending confirmation (the AI only proposes; confirm executes)."""
        ai = self._need(self.ai, "the AI assistant")
        return await ai.control.handle(text, user, self.universe())

    async def confirm_command(self, token: str, *, user: str) -> str:
        ai = self._need(self.ai, "the AI assistant")
        return await ai.control.confirm(token, user)


class ControlCommandExecutor:
    """Executes the AI layer's confirmed commands through the control plane (source ``ai``): the only bridge from the AI to action.

    The AI proposes a typed command, a person confirms it within 60 seconds, and only then does this run.  It can pause and resume
    strategies, ask for a position to be closed (through the OMS and the Risk Engine's exit approval), set an alert, freeze, and
    show read-only views.  It has no way to change limits, modes, keys or approvals.
    """

    def __init__(self, plane: ControlPlane) -> None:
        self.plane = plane

    async def execute(self, command: Command, user_id: str) -> str:
        p = self.plane
        match command:
            case PauseStrategy(sid):
                p.pause(sid, by=user_id, source="ai")
                return f"Paused {sid}."
            case ResumeStrategy(sid):
                p.resume(sid, by=user_id, source="ai")
                return f"Resumed {sid}."
            case ClosePosition(key, fraction):
                holders = [x.adapter for x in p.oms.positions() if x.instrument_key == key]
                if not holders:
                    return f"No open position in {key}."
                results = [
                    await p.close_position(adapter, key, by=user_id, source="ai", fraction=fraction)
                    for adapter in holders
                ]
                return (
                    "Exit requested."
                    if all(results)
                    else "The exit was refused or could not be sent: see the alerts."
                )
            case SetAlert(kind, threshold, key):
                rule = p.set_alert(kind, threshold, key, by=user_id, source="ai")
                return f"Alert set ({rule.kind} {rule.threshold})."
            case Freeze(reason):
                report = await p.freeze(by=user_id, source="ai", reason=reason)
                return f"Frozen: {report.state.value}."
            case ShowRisk():
                data = await p.risk()
                return "Kill switch: {}; daily halt: {}; drawdown halt: {}.".format(
                    data["kill_switch"].value,
                    data["breakers"].daily_halt,
                    data["breakers"].drawdown_halt,
                )
            case ShowPositions():
                rows = p.positions()
                return (
                    "\n".join(f"{v.instrument_key}: {v.quantity} @ {v.avg_price}" for v in rows)
                    or "No open positions."
                )
            case ShowPnl():
                v = await p.pnl()
                return f"Realized today {v.realized_today} {v.currency}; week {v.realized_week}; equity {v.equity}."
        raise ControlError("unsupported command")  # unreachable: Command is a closed union

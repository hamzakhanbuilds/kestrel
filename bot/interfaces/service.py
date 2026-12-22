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

from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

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
from bot.core.enums import Mode
from bot.core.journal import EventType
from bot.core.money import Money
from bot.interfaces.explain import explain_event
from bot.interfaces.modes import OpenPositionInfo, SwitchResult
from bot.interfaces.preflight import PreflightReport
from bot.interfaces.tickets import TicketError, TradeTickets
from bot.learning.promotion import Candidate, Stage
from bot.learning.versions import VersionError
from bot.oms.recovery import accept_broker_position, reconcile_adapter
from bot.risk.killswitch import KillSwitchReport, ScopeReport
from bot.risk.limits import ProfileName, RiskLimits, limits_from_mapping, profile_limits
from bot.risk.reporting import LimitUtilization
from bot.risk.switch_state import KillSwitchState

if TYPE_CHECKING:  # the desk imports this module
    pass
from bot.interfaces.service_alerts import PlaneAlerts
from bot.interfaces.service_types import (
    _ZERO,
    RAMP_DISABLE_TEXT,
    SOURCES,
    AlertRule,
    BrokerView,
    ComplianceExporter,
    ControlError,
    FeatureUnavailableError,
    PnlView,
    PositionView,
    StatusView,
    StrategySwitchboard,
    StrategyView,
    _account_of,
    jsonable,
)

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


class ControlPlane(PlaneAlerts):
    async def hamza_send(self, ticket_id: str, *, by: str) -> dict[str, Any]:
        """The Hamza desk's own trade: only while a person has it switched on (the desk checks)."""
        self._audit("hamza_send", by, "ai", ticket=ticket_id)
        try:
            return await self._need_tickets().send_from_desk(ticket_id, user=by)
        except TicketError as exc:
            raise ControlError(str(exc)) from exc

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

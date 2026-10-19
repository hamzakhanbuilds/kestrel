"""The Risk Engine (SPEC §8): the single gate every order must pass.

Public API::

    engine.evaluate(signal, context)            -> Decision   # new entries (all 14 checks)
    engine.evaluate_exit(request, context)      -> Decision   # reduce/close existing positions
    engine.evaluate_flatten(request, fcontext)  -> Decision   # kill-switch flatten (rules only)
    engine.evaluate_spread(spread, long_ctx, short_ctx) -> Decision  # defined-risk option verticals

Design rules (TASK 2): deterministic (no LLM, no network, no randomness in the *decision*);
fail closed (any exception, missing or non-finite input, stale data, unknown state -> reject and
alert); one approval token per approved order; every decision journalled - and if the journal
cannot be written, the order is rejected.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

from pydantic import BaseModel, ValidationError

from bot.core.decimals import ZERO
from bot.core.enums import AssetClass, Mode, OrderType, Side, TimeInForce
from bot.core.ids import new_client_order_id, new_ulid
from bot.core.instruments import InstrumentSpec
from bot.core.journal import EventType, NewEvent
from bot.core.market import Quote
from bot.core.money import Money
from bot.core.orders import OrderRequest, Signal
from bot.data.events import active_blackout
from bot.markets.fees import FeeRulesMissingError
from bot.markets.pack import RulePack
from bot.markets.registry import RulePackRegistry
from bot.markets.types import CircuitLock, MarketState, SessionState, Violation, ViolationCode
from bot.risk.alerts import Alert, AlertLevel, AlertSink
from bot.risk.breakers import BreakerBoard
from bot.risk.context import FlattenContext, RiskContext
from bot.risk.decision import CheckOutcome, CheckResult, Decision
from bot.risk.errors import StateError
from bot.risk.heartbeat import HeartbeatRegistry, ReconciliationFlags
from bot.risk.ledger import is_leveraged
from bot.risk.limits import OptionsPolicy, RiskLimits
from bot.risk.margin import MarginLevel, margin_level
from bot.risk.options import SpreadError, VerticalSpread, vertical_max_loss_per_share
from bot.risk.rampup import RampUpTracker
from bot.risk.ratelimit import DuplicateGuard, OrderRateLimiter
from bot.risk.signing import LimitsSnapshot
from bot.risk.sizing import SizingError, SizingInputs, SizingResult, size_position
from bot.risk.switch_state import KillSwitchState, KillSwitchStateReader
from bot.risk.tokens import ApprovalIssuer, ApprovalKind, ApprovedOrder

__all__ = ["DecisionJournal", "LimitsProvider", "RiskEngine"]

_HUNDRED = Decimal(100)
_ONE = Decimal(1)
_CLOCK_BACKWARDS_TOLERANCE = timedelta(seconds=1)
_FEE_BUFFER = Decimal("0.01")  # a market without fee data: assume 1 % of notional
_FLATTEN_OFFSET = Decimal("0.02")  # marketable limit without a band: 2 % through the market


class LimitsProvider(Protocol):
    def current(self) -> LimitsSnapshot: ...


class DecisionJournal(Protocol):
    def append(self, event: NewEvent) -> Any: ...


class _Reject(Exception):
    def __init__(
        self, reason: str, *, fault: bool = False, details: dict[str, str] | None = None
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.fault = fault
        self.details = dict(details or {})


@dataclass
class _Work:
    """Mutable scratch space for one evaluation."""

    kind: ApprovalKind
    ctx: RiskContext | None = None
    fctx: FlattenContext | None = None
    signal: Signal | None = None
    request: OrderRequest | None = None
    spread: VerticalSpread | None = None
    short_ctx: RiskContext | None = None
    snapshot: LimitsSnapshot | None = None
    pack: RulePack | None = None
    equity: Money | None = None  # the whole portfolio (every account), base currency
    account_equity: Money | None = (
        None  # the order's own account, base currency: sizing and per-account limits use this
    )
    entry_price: Decimal | None = None
    fx_rate: Decimal | None = None
    sizing: SizingResult | None = None
    notional_base: Money | None = None
    requires_slicing: bool = False
    freeze_quantity: Decimal | None = None
    leg_requests: list[OrderRequest] = field(default_factory=list)
    details: dict[str, str] = field(default_factory=dict)

    @property
    def limits(self) -> RiskLimits:
        if self.snapshot is None:
            raise _Reject("risk limits are not loaded", fault=True)
        return self.snapshot.effective

    @property
    def context(self) -> RiskContext:
        if self.ctx is None:
            raise _Reject("missing risk context", fault=True)
        return self.ctx


_is_leveraged = is_leveraged  # kept for the existing call sites


def _find_non_finite(value: object, path: str = "", depth: int = 0) -> str | None:
    """Path of the first NaN/Infinity Decimal inside ``value`` (models, dataclasses, containers)."""
    if depth > 8:
        return None
    if isinstance(value, Decimal):
        return None if value.is_finite() else path or "<value>"
    if isinstance(value, BaseModel):
        items: Iterator[tuple[str, object]] = (
            (n, getattr(value, n)) for n in type(value).model_fields
        )
    elif is_dataclass(value) and not isinstance(value, type):
        items = ((f.name, getattr(value, f.name)) for f in fields(value))
    elif isinstance(value, dict):
        items = ((str(k), v) for k, v in value.items())
    elif isinstance(value, list | tuple | frozenset | set):
        items = ((str(i), v) for i, v in enumerate(value))
    else:
        return None
    for name, child in items:
        found = _find_non_finite(child, f"{path}.{name}" if path else name, depth + 1)
        if found:
            return found
    return None


class RiskEngine:
    def __init__(
        self,
        *,
        mode: Mode,
        base_currency: str,
        limits: LimitsProvider,
        registry: RulePackRegistry,
        issuer: ApprovalIssuer,
        journal: DecisionJournal,
        breakers: BreakerBoard,
        account_breakers: Callable[[str], BreakerBoard] | None = None,
        ramp: RampUpTracker,
        heartbeats: HeartbeatRegistry,
        reconciliation: ReconciliationFlags,
        kill_switch: KillSwitchStateReader,
        alerts: AlertSink,
        client_order_id_factory: Callable[[Mode], str] = new_client_order_id,
        decision_id_factory: Callable[[], str] = new_ulid,
        history_size: int = 500,
    ) -> None:
        self.mode = mode
        self.base_currency = base_currency
        self._limits = limits
        self._registry = registry
        self._issuer = issuer
        self._journal = journal
        self._breakers = breakers  # the portfolio board: total equity, every account
        self._account_board_factory = account_breakers
        self._account_boards: dict[
            str, BreakerBoard
        ] = {}  # one board per account, made on first use
        self._ramp = ramp
        self._heartbeats = heartbeats
        self._recon = reconciliation
        self._kill = kill_switch
        self._alerts = alerts
        self._rates: dict[
            str, OrderRateLimiter
        ] = {}  # one window per account: brokers' limits are never pooled
        self._dupes = DuplicateGuard()
        self._new_cid = client_order_id_factory
        self._new_decision_id = decision_id_factory
        self._history: deque[Decision] = deque(maxlen=history_size)
        self._last_now: datetime | None = None
        self._lock = threading.RLock()

    # ================================================================== public API
    def evaluate(self, signal: Signal, context: RiskContext) -> Decision:
        """Decide on a new entry.  Runs every pre-trade check in SPEC order."""
        work = _Work(ApprovalKind.ENTRY, ctx=context, signal=signal)
        return self._run(work, self._entry_checks())

    def preview(self, signal: Signal, context: RiskContext) -> Decision:
        """Run the real entry checks and report what would happen without approving anything: no
        token, and nothing recorded (no rate, duplicate or ramp-up count, no journal row).  This
        is the trade ticket's per-account preview."""
        work = _Work(ApprovalKind.ENTRY, ctx=context, signal=signal)
        return self._run(work, self._entry_checks(), preview=True)

    def _entry_checks(self) -> list[tuple[str, Callable[[_Work], str | None]]]:
        return [
            ("inputs", self._c_inputs),
            ("mode_and_state", self._c_mode_and_state),
            ("instrument", self._c_instrument),
            ("market_rules", self._c_market_rules_provisional),
            ("stop", self._c_stop),
            ("sizing", self._c_sizing),
            ("exposure", self._c_exposure),
            ("margin", self._c_margin),
            ("cash_settlement", self._c_cash),
            ("fat_finger", self._c_fat_finger),
            ("order_rate", self._c_rate),
            ("duplicate", self._c_duplicate),
            ("event_blackout", self._c_event_blackout),
            ("correlation", self._c_correlation),
            ("options", self._c_options),
        ]

    def evaluate_exit(self, request: OrderRequest, context: RiskContext) -> Decision:
        """Decide on an order that only reduces/closes an existing position.

        Entry-only checks (sizing, exposure growth, blackout, correlation, duplicate) are skipped;
        market rules, fat-finger and rate limits still apply.  Breaker halts do not block exits.
        """
        work = _Work(ApprovalKind.EXIT, ctx=context, request=request)
        checks = [
            ("inputs", self._c_inputs),
            ("account", self._c_account),
            ("exit_state", self._c_exit_state),
            ("exit_integrity", self._c_exit_integrity),
            ("market_rules", self._c_market_rules_final),
            ("fat_finger", self._c_fat_finger_exit),
            ("order_rate", self._c_rate),
        ]
        return self._run(work, checks)

    def _c_account(self, w: _Work) -> str | None:
        """One order, one account: the request must name the account it is evaluated for."""
        context = w.ctx if w.ctx is not None else w.fctx
        if context is None or w.request is None:
            raise _Reject("missing context", fault=True)
        if w.request.account_id != context.adapter:
            raise _Reject(
                f"order is for account {w.request.account_id!r} "
                f"but was evaluated for {context.adapter!r}",
                fault=True,
            )
        return None

    def evaluate_flatten(self, request: OrderRequest, context: FlattenContext) -> Decision:
        """Kill-switch flatten order: only allowed while flattening; market rules only.

        It still must reduce the position it closes (an exit can never increase exposure).
        """
        work = _Work(ApprovalKind.FLATTEN, fctx=context, request=request)
        checks = [
            ("inputs", self._c_inputs),
            ("account", self._c_account),
            ("flatten_state", self._c_flatten_state),
            ("exit_integrity", self._c_exit_integrity),
            ("market_rules", self._c_market_rules_final),
        ]
        return self._run(work, checks)

    def evaluate_spread(
        self, spread: VerticalSpread, long_ctx: RiskContext, short_ctx: RiskContext
    ) -> Decision:
        """Decide on a defined-risk vertical option spread (two legs, one decision)."""
        work = _Work(ApprovalKind.SPREAD_LEG, ctx=long_ctx, short_ctx=short_ctx, spread=spread)
        checks = [
            ("inputs", self._c_inputs),
            ("mode_and_state", self._c_mode_and_state),
            ("spread_structure", self._c_spread_structure),
            ("instrument", self._c_spread_instruments),
            ("options", self._c_spread_options),
            ("sizing", self._c_spread_sizing),
            ("fat_finger", self._c_spread_fat_finger),
            ("order_rate", self._c_spread_rate),
            ("duplicate", self._c_duplicate),
            ("event_blackout", self._c_event_blackout),
        ]
        return self._run(work, checks)

    def record_trade_closed(
        self, strategy_id: str, pnl_base: Money, context_now: datetime, trading_day: date
    ) -> bool:
        """Feed a closed trade to the consecutive-loss breaker.  Returns True if it paused."""
        snapshot = self._limits.current()
        return self._breakers.on_trade_closed(
            strategy_id, pnl_base, trading_day, context_now, snapshot.effective
        )

    def marketable_limit(
        self, spec: InstrumentSpec, market: MarketState, side: Side, quote: Quote | None
    ) -> Decimal | None:
        """Most aggressive limit price the market accepts (for sessions that refuse market
        orders): the price-band edge, else the reference price +/- 2 %, on the tick grid."""
        pack = self._registry.pack_for_exchange(spec.instrument.exchange)
        if pack is None:
            return None
        band = pack.price_band(spec, market)
        table = pack.tick_table(spec)
        edge = None
        if band is not None:
            edge = band.lower if side is Side.SELL else band.upper
        if edge is None:
            ref = quote.reference_price if quote is not None else None
            if ref is None or ref <= 0:
                return None
            edge = (
                ref * (_ONE - _FLATTEN_OFFSET)
                if side is Side.SELL
                else ref * (_ONE + _FLATTEN_OFFSET)
            )
        if table is None:
            return edge
        # stay inside the band: a SELL rounds up, a BUY rounds down
        return table.round_for_side(edge, side)

    def recent_decisions(self, n: int = 50) -> list[Decision]:
        with self._lock:
            return list(self._history)[-n:]

    # ================================================================== runner
    def _run(
        self,
        work: _Work,
        checks: Sequence[tuple[str, Callable[[_Work], str | None]]],
        *,
        preview: bool = False,
    ) -> Decision:
        with self._lock:
            decision_id = self._new_decision_id()
            now = self._now_of(work)
            results: list[CheckResult] = []
            failure: CheckResult | None = None
            for name, check in checks:
                if failure is not None:
                    results.append(CheckResult(name, CheckOutcome.NOT_RUN))
                    continue
                try:
                    note = check(work)
                    outcome = CheckOutcome.SKIPPED if note == "skipped" else CheckOutcome.PASS
                    results.append(
                        CheckResult(name, outcome, note or "", details=dict(work.details))
                    )
                except _Reject as rej:
                    failure = CheckResult(
                        name, CheckOutcome.FAIL, rej.reason, rej.fault, rej.details
                    )
                    results.append(failure)
                except Exception as exc:  # fail closed on *anything* unexpected
                    failure = CheckResult(
                        name,
                        CheckOutcome.FAIL,
                        f"internal error in check '{name}': {type(exc).__name__}: {exc}",
                        True,
                    )
                    results.append(failure)
                work.details = {}

            approved_orders: tuple[ApprovedOrder, ...] = ()
            shadow: bool | None = None
            if preview:
                shadow = failure is None  # "would approve": reported, never issued
            elif failure is None and self.mode is Mode.SHADOW:
                shadow = True
            elif failure is None:
                try:
                    approved_orders = self._issue(work, decision_id, now)
                except Exception as exc:
                    failure = CheckResult(
                        "approval",
                        CheckOutcome.FAIL,
                        f"could not issue approval token: {type(exc).__name__}: {exc}",
                        True,
                    )
                    results.append(failure)
            elif self.mode is Mode.SHADOW:
                shadow = False

            decision = Decision(
                decision_id=decision_id,
                kind=work.kind,
                approved=failure is None and bool(approved_orders),
                reason=(
                    "preview: would be approved, nothing was sent"
                    if preview and shadow
                    else "shadow mode: would approve, no order sent"
                    if shadow
                    else (failure.reason if failure else "approved")
                ),
                rejected_by=failure.name if failure else None,
                fault=bool(failure and failure.fault),
                checks=tuple(results),
                evaluated_at=now,
                sizing=work.sizing,
                approved_orders=approved_orders,
                limits_sha256=work.snapshot.content_sha256 if work.snapshot else None,
                shadow_would_approve=shadow,
                preview_request=work.request if preview else None,
                preview_notional=work.notional_base if preview else None,
            )
            if preview:
                return decision  # a preview leaves no trace: no journal row, no counters, no alert
            decision = self._journal_decision(work, decision)
            if decision.approved:
                self._commit(work, now)
            if decision.fault:
                self._alerts.emit(
                    Alert(
                        AlertLevel.CRITICAL,
                        f"risk.reject.{decision.rejected_by}",
                        decision.reason,
                        now,
                        {"decision_id": decision_id},
                    )
                )
            self._history.append(decision)
            return decision

    def _now_of(self, work: _Work) -> datetime:
        if work.ctx is not None:
            return work.ctx.now
        if work.fctx is not None:
            return work.fctx.now
        raise _Reject("no context", fault=True)  # pragma: no cover

    def _journal_decision(self, work: _Work, decision: Decision) -> Decision:
        """Persist the decision.  If that fails, the decision becomes a rejection."""
        try:
            self._journal.append(
                NewEvent(
                    event_type=EventType.RISK_DECISION,
                    entity_type="decision",
                    entity_id=decision.decision_id,
                    account_id=self._account_of(work) or None,
                    basket_id=work.ctx.basket_id if work.ctx is not None else None,
                    strategy_id=self._strategy_of(work),
                    ts=decision.evaluated_at,
                    payload=self._payload(work, decision),
                )
            )
        except Exception as exc:
            failure = CheckResult(
                "journal",
                CheckOutcome.FAIL,
                f"decision could not be journalled ({type(exc).__name__}); rejected",
                True,
            )
            return Decision(
                decision_id=decision.decision_id,
                kind=decision.kind,
                approved=False,
                reason=failure.reason,
                rejected_by="journal",
                fault=True,
                checks=(*decision.checks, failure),
                evaluated_at=decision.evaluated_at,
                sizing=decision.sizing,
                approved_orders=(),
                limits_sha256=decision.limits_sha256,
                shadow_would_approve=None,
            )
        return decision

    def _commit(self, work: _Work, now: datetime) -> None:
        """Record rate/duplicate/ramp state for an approved decision."""
        requests = work.leg_requests or ([work.request] if work.request else [])
        for _ in requests:
            self._rate_for(work).record(now)
        dup = self._duplicate_key(work)
        if dup is not None:
            self._dupes.record(*dup, now)
        if work.kind in (ApprovalKind.ENTRY, ApprovalKind.SPREAD_LEG) and work.ctx is not None:
            strategy, version = self._strategy_version(work)
            try:
                self._ramp.record_approval(
                    work.ctx.mode, strategy, version, work.ctx.trading_day, account=work.ctx.adapter
                )
            except Exception as exc:
                self._alerts.emit(
                    Alert(
                        AlertLevel.CRITICAL,
                        "risk.state.ramp_up",
                        f"ramp-up state not persisted: {exc}",
                        now,
                    )
                )

    # ================================================================== issuing
    def _issue(self, work: _Work, decision_id: str, now: datetime) -> tuple[ApprovedOrder, ...]:
        ttl = timedelta(seconds=work.limits.approval_ttl_seconds if work.snapshot else 30)
        if work.kind is ApprovalKind.SPREAD_LEG:
            group = decision_id
            risk = work.sizing.risk_at_stop if work.sizing else None
            return tuple(
                self._issuer.issue(
                    req,
                    decision_id=decision_id,
                    kind=ApprovalKind.SPREAD_LEG,
                    now=now,
                    ttl=ttl,
                    group_id=group,
                    risk_amount=risk,
                )
                for req in work.leg_requests
            )
        assert work.request is not None
        signal = work.signal
        return (
            self._issuer.issue(
                work.request,
                decision_id=decision_id,
                kind=work.kind,
                now=now,
                ttl=ttl,
                stop_price=signal.stop_price if signal else None,
                target_price=signal.target_price if signal else None,
                requires_slicing=work.requires_slicing,
                freeze_quantity=work.freeze_quantity,
                risk_amount=work.sizing.risk_at_stop if work.sizing else None,
            ),
        )

    # ================================================================== shared checks
    def _c_inputs(self, w: _Work) -> str | None:
        """Re-validate every model (catches objects built without validation) and reject any
        NaN/Infinity anywhere in the inputs."""
        for label, model in (("signal", w.signal), ("request", w.request)):
            if model is not None:
                try:
                    type(model).model_validate(model.model_dump())
                except ValidationError as exc:
                    raise _Reject(f"invalid {label}: {exc.errors()[0]['msg']}", fault=True) from exc
        for label, value in (
            ("signal", w.signal),
            ("request", w.request),
            ("context", w.ctx),
            ("context", w.fctx),
            ("short_leg_context", w.short_ctx),
            ("spread", w.spread),
        ):
            if value is None:
                continue
            bad = _find_non_finite(value)
            if bad:
                raise _Reject(f"non-finite number in {label}.{bad}", fault=True)
        spec = w.ctx.spec if w.ctx else (w.fctx.spec if w.fctx else None)
        if spec is not None:
            try:
                InstrumentSpec.model_validate(spec.model_dump())
            except ValidationError as exc:
                raise _Reject(
                    f"invalid instrument spec: {exc.errors()[0]['msg']}", fault=True
                ) from exc
        return None

    def _load_limits(self, w: _Work) -> None:
        try:
            w.snapshot = self._limits.current()
        except Exception as exc:
            raise _Reject(
                f"risk limits unusable ({type(exc).__name__}): {exc}", fault=True
            ) from exc

    def _check_clock(self, now: datetime) -> None:
        if self._last_now is not None and now < self._last_now - _CLOCK_BACKWARDS_TOLERANCE:
            raise _Reject(
                f"clock jumped backwards ({now.isoformat()} < {self._last_now.isoformat()})",
                fault=True,
            )
        if self._last_now is None or now > self._last_now:
            self._last_now = now

    def _pack_for(self, spec: InstrumentSpec) -> RulePack:
        pack = self._registry.pack_for_exchange(spec.instrument.exchange)
        if pack is None:
            raise _Reject(f"no market rules for exchange {spec.instrument.exchange}", fault=True)
        return pack

    def _equity(self, ctx: RiskContext, limits: RiskLimits, only: str | None = None) -> Money:
        """Equity in base currency over every account, or just ``only``.  Each must be reconciled,
        fresh and convertible, or the evaluation is refused (fail closed)."""
        accounts = [s for s in ctx.accounts if only is None or s.adapter == only]
        if not accounts:
            raise _Reject(
                "no account snapshot" if only is None else f"no account snapshot for {only}",
                fault=True,
            )
        total = Money.zero(self.base_currency)
        max_age = timedelta(seconds=limits.equity_snapshot_max_age_seconds)
        for snap in accounts:
            if not snap.reconciled:
                raise _Reject(f"account snapshot for {snap.adapter} is not reconciled", fault=True)
            age = ctx.now - snap.snapshot_at
            if age > max_age or age < -_CLOCK_BACKWARDS_TOLERANCE:
                raise _Reject(
                    f"account snapshot for {snap.adapter} is {age} old (limit {max_age})",
                    fault=True,
                )
            try:
                total = total + ctx.fx.convert(snap.summary.equity, self.base_currency)
            except Exception as exc:
                raise _Reject(f"cannot convert equity to base currency: {exc}", fault=True) from exc
        if total.amount <= 0:
            raise _Reject("equity is not positive", fault=True)
        return total

    def account_breakers(self, account: str) -> BreakerBoard:
        """The loss breakers of one account (daily, weekly, drawdown on its own equity)."""
        board = self._account_boards.get(account)
        if board is None:
            if self._account_board_factory is None:
                raise StateError("account breakers are not configured")
            board = self._account_boards[account] = self._account_board_factory(account)
        return board

    def _observe_accounts(self, ctx: RiskContext, limits: RiskLimits) -> bool:
        """With several accounts, feed each account's own equity to its own breaker board, so a loss
        at one account is judged on that account, not diluted by the others.  True if it did."""
        names = sorted({s.adapter for s in ctx.accounts})
        if len(names) < 2 or self._account_board_factory is None:
            return False
        for name in names:
            equity = self._equity(ctx, limits, only=name)
            self.account_breakers(name).observe_equity(equity, ctx.trading_day, ctx.now, limits)
        return True

    def _system_guards(self, ctx: RiskContext, limits: RiskLimits) -> None:
        self._check_clock(ctx.now)
        check = ctx.clock_check
        if check is None or ctx.clock_checked_at is None:
            raise _Reject("clock drift has not been verified", fault=True)
        if not check.ok:
            raise _Reject(f"clock drift check failed: {check.detail}", fault=True)
        if ctx.now - ctx.clock_checked_at > timedelta(seconds=limits.clock_check_max_age_seconds):
            raise _Reject("clock drift check is out of date", fault=True)
        beats = self._heartbeats.status(ctx.now, ctx.adapter)
        if beats.prolonged:
            self._alerts.emit(
                Alert(
                    AlertLevel.CRITICAL,
                    "risk.heartbeat.prolonged",
                    f"prolonged outage: {', '.join(beats.prolonged)}",
                    ctx.now,
                )
            )
        if beats.missing:
            raise _Reject(f"missing heartbeat: {', '.join(beats.missing)}", fault=True)
        flag = self._recon.reason(ctx.adapter)
        if flag is not None:
            raise _Reject(
                f"adapter {ctx.adapter} halted by reconciliation mismatch: {flag}", fault=True
            )

    def _c_mode_and_state(self, w: _Work) -> str | None:
        ctx = w.context
        self._load_limits(w)
        limits = w.limits
        if ctx.mode is not self.mode:
            raise _Reject(
                f"context is {ctx.mode.value} but the engine is {self.mode.value}", fault=True
            )
        state = self._kill.state
        if not state.allows_new_orders:
            raise _Reject(f"kill switch is {state.value}: new orders are blocked")
        held = self._kill.account_state(ctx.adapter)
        if not held.allows_new_orders:
            raise _Reject(
                f"account {ctx.adapter} is {held.value} by the kill switch: new orders are blocked"
            )
        self._system_guards(ctx, limits)
        account = ctx.account()
        if account is None:
            raise _Reject(f"no account snapshot for adapter {ctx.adapter}", fault=True)
        w.equity = self._equity(ctx, limits)
        w.account_equity = self._equity(ctx, limits, only=ctx.adapter)
        self._breakers.observe_equity(w.equity, ctx.trading_day, ctx.now, limits)
        strategy, _ = self._strategy_version(w)
        blocked = self._breakers.entry_block_reason(strategy, ctx.trading_day)
        if blocked:
            raise _Reject(blocked)  # the portfolio breaker: every account stops together
        if self._observe_accounts(ctx, limits):  # several accounts: each has its own breakers too
            own = self.account_breakers(ctx.adapter).entry_block_reason(strategy, ctx.trading_day)
            if own:
                raise _Reject(f"account {ctx.adapter}: {own}")
        level = margin_level(account.summary, limits)
        if level is not MarginLevel.NORMAL:
            raise _Reject(f"margin usage is at {level.value} level: new entries are blocked")
        w.details = {
            "equity": format(w.equity.amount, "f"),
            "account_equity": format(w.account_equity.amount, "f"),
            "kill_switch": state.value,
        }
        return None

    # ------------------------------------------------------------------ entry checks
    def _c_instrument(self, w: _Work) -> str | None:
        ctx, signal, limits = w.context, w.signal, w.limits
        assert signal is not None
        self._instrument_checks(ctx, signal.instrument.key, signal.side, limits, w)
        return None

    def _instrument_checks(  # noqa: PLR0912 - one branch per SPEC check, kept flat to audit
        self, ctx: RiskContext, key: str, side: Side, limits: RiskLimits, w: _Work
    ) -> None:
        spec = ctx.spec
        if key != spec.key:
            raise _Reject(f"signal is for {key} but the spec is for {spec.key}", fault=True)
        if key in limits.instrument_blacklist:
            raise _Reject(f"{key} is blacklisted")
        if limits.instrument_whitelist and key not in limits.instrument_whitelist:
            raise _Reject(f"{key} is not on the instrument whitelist")
        if not spec.is_tradable:
            raise _Reject(f"{key} is not tradable")
        market = ctx.market
        if market.halted:
            raise _Reject(f"{key} is halted")
        if (market.circuit_lock is CircuitLock.UPPER and side is Side.BUY) or (
            market.circuit_lock is CircuitLock.LOWER and side is Side.SELL
        ):
            raise _Reject(f"{key} is locked at its {market.circuit_lock.value} circuit")
        pack = self._pack_for(spec)
        w.pack = pack
        session, window = pack.session_state(
            spec.instrument.exchange, spec.instrument.asset_class, ctx.now
        )
        if session is SessionState.UNKNOWN:
            raise _Reject("trading calendar unknown for today", fault=True)
        if session is not SessionState.CONTINUOUS:
            raise _Reject(f"new entries only in the continuous session (now: {session.value})")
        if window is not None:
            opens = window.start + timedelta(minutes=limits.no_trade_open_minutes)
            closes = window.end - timedelta(minutes=limits.no_trade_close_minutes)
            if ctx.now < opens:
                raise _Reject(f"no new entries in the first {limits.no_trade_open_minutes} minutes")
            if ctx.now >= closes:
                raise _Reject(f"no new entries in the last {limits.no_trade_close_minutes} minutes")
        fresh = ctx.freshness
        if fresh is None or fresh.instrument_key != key:
            raise _Reject(f"no freshness verdict for {key}", fault=True)
        if not fresh.tradeable:
            raise _Reject(f"market data for {key} is not fresh: {fresh.detail}", fault=True)
        if ctx.quote is None or ctx.quote.instrument_key != key:
            raise _Reject(f"no quote for {key}", fault=True)
        if limits.min_average_daily_volume > 0:
            if ctx.adv is None:
                raise _Reject("average daily volume unknown", fault=True)
            if ctx.adv < limits.min_average_daily_volume:
                raise _Reject(
                    f"average daily volume {ctx.adv} below the minimum "
                    f"{limits.min_average_daily_volume}"
                )

    def _provisional_request(
        self, ctx: RiskContext, signal: Signal, spec: InstrumentSpec
    ) -> OrderRequest:
        step = spec.quantity_step
        qty = max(step, spec.min_quantity or step)
        return OrderRequest(
            client_order_id=f"{ctx.mode.id_prefix}{'0' * 26}",
            mode=ctx.mode,
            instrument=spec.instrument,
            side=signal.side,
            order_type=signal.entry_type,
            quantity=qty,
            limit_price=signal.entry_price if signal.entry_type is OrderType.LIMIT else None,
            product=ctx.product,
            strategy_id=signal.strategy_id,
            strategy_version=signal.strategy_version,
            signal_id=signal.signal_id,
            account_id=ctx.adapter,
            created_at=ctx.now,
        )

    @staticmethod
    def _blocking(violations: list[Violation], *, allow_freeze: bool) -> list[Violation]:
        return [
            v for v in violations if not (allow_freeze and v.code is ViolationCode.FREEZE_QUANTITY)
        ]

    def _c_market_rules_provisional(self, w: _Work) -> str | None:
        ctx, signal = w.context, w.signal
        assert signal is not None and w.pack is not None
        provisional = self._provisional_request(ctx, signal, ctx.spec)
        blocking = self._blocking(
            w.pack.validate(provisional, ctx.spec, ctx.market), allow_freeze=True
        )
        if blocking:
            raise _Reject(
                "market rules: " + "; ".join(str(v) for v in blocking),
                details={"codes": ",".join(v.code.value for v in blocking)},
            )
        return None

    def _c_stop(self, w: _Work) -> str | None:
        ctx, signal, limits = w.context, w.signal, w.limits
        assert signal is not None and w.pack is not None
        spec = ctx.spec
        if signal.entry_type is OrderType.LIMIT:
            entry = signal.entry_price
        else:
            entry = ctx.quote.reference_price if ctx.quote else None
        if entry is None:
            raise _Reject("no entry/reference price to measure the stop against", fault=True)
        w.entry_price = entry
        stop = signal.stop_price
        if stop == 0:
            raise _Reject("stop price is zero")
        if stop < 0 and not spec.allows_negative_price:
            raise _Reject(
                "stop price is negative but the instrument does not allow negative prices"
            )
        if (signal.side is Side.BUY and stop >= entry) or (
            signal.side is Side.SELL and stop <= entry
        ):
            raise _Reject(f"stop {stop} is on the wrong side of the entry {entry}")
        table = w.pack.tick_table(spec)
        if table is None:
            raise _Reject("no tick size known for the stop", fault=True)
        if not table.is_valid(stop):
            raise _Reject(f"stop {stop} is not on the tick grid ({table.tick_for(stop)})")
        distance = abs(entry - stop)
        min_distance = table.tick_for(stop) * limits.min_stop_ticks
        if distance < min_distance:
            raise _Reject(
                f"stop distance {distance} is below {limits.min_stop_ticks} ticks ({min_distance})"
            )
        if ctx.atr is None or ctx.atr <= 0:
            raise _Reject("ATR is unknown; cannot sanity-check the stop distance", fault=True)
        max_distance = ctx.atr * limits.max_stop_atr_multiple
        if distance > max_distance:
            raise _Reject(
                f"stop distance {distance} exceeds {limits.max_stop_atr_multiple} x ATR "
                f"({max_distance})"
            )
        w.details = {"entry": str(entry), "stop": str(stop), "distance": str(distance)}
        return None

    def _fx_to_base(self, ctx: RiskContext, currency: str) -> Decimal:
        try:
            return ctx.fx.rate(currency, self.base_currency)
        except Exception as exc:
            raise _Reject(
                f"FX rate {currency}/{self.base_currency} unavailable: {exc}", fault=True
            ) from exc

    def _multipliers(self, w: _Work) -> tuple[Decimal, Decimal, Decimal, str]:
        ctx, limits = w.context, w.limits
        strategy, version = self._strategy_version(w)
        ramp = self._ramp.status(
            limits, ctx.mode, strategy, version, ctx.trading_day, account=ctx.adapter
        )
        pct = ctx.volatility_percentile
        if pct is None:
            vol, vol_note = limits.volatility_breaker_multiplier, "volatility unknown: size reduced"
        elif pct >= limits.volatility_breaker_percentile:
            vol, vol_note = (
                limits.volatility_breaker_multiplier,
                f"volatility breaker ({pct}th pct)",
            )
        else:
            vol, vol_note = _ONE, "normal volatility"
        alloc = ctx.allocator_weight
        if not ZERO <= alloc <= _ONE:
            raise _Reject(f"allocator weight {alloc} outside [0, 1]", fault=True)
        return ramp.multiplier, vol, alloc, f"{ramp.reason}; {vol_note}"

    def _c_sizing(self, w: _Work) -> str | None:
        ctx, signal, limits = w.context, w.signal, w.limits
        assert (
            signal is not None
            and w.pack is not None
            and w.account_equity is not None
            and w.entry_price is not None
        )
        spec = ctx.spec
        fx = self._fx_to_base(ctx, spec.instrument.currency)
        w.fx_rate = fx
        ramp, vol, alloc, note = self._multipliers(w)
        try:
            sizing = size_position(
                SizingInputs(
                    equity=w.account_equity,
                    risk_pct=limits.risk_per_trade_pct,
                    entry=w.entry_price,
                    stop=signal.stop_price,
                    multiplier=spec.multiplier,
                    price_divisor=spec.price_divisor,
                    fx_to_base=fx,
                    quantity_step=spec.quantity_step,
                    min_quantity=spec.min_quantity,
                    ramp_multiplier=ramp,
                    volatility_multiplier=vol,
                    allocator_weight=alloc,
                    kelly=ctx.kelly,
                    kelly_fraction_cap=limits.kelly_fraction_cap,
                    vol_target=ctx.vol_target,
                )
            )
        except SizingError as exc:
            raise _Reject(f"sizing failed: {exc}", fault=True) from exc
        w.sizing = sizing
        if not sizing.ok:
            raise _Reject(
                "position too small for the risk budget (rounds down to zero)",
                details=dict(sizing.breakdown),
            )
        request = OrderRequest(
            client_order_id=self._new_cid(ctx.mode),
            mode=ctx.mode,
            instrument=spec.instrument,
            side=signal.side,
            order_type=signal.entry_type,
            quantity=sizing.quantity,
            limit_price=signal.entry_price if signal.entry_type is OrderType.LIMIT else None,
            time_in_force=TimeInForce.DAY,
            product=ctx.product,
            strategy_id=signal.strategy_id,
            strategy_version=signal.strategy_version,
            signal_id=signal.signal_id,
            account_id=ctx.adapter,
            basket_id=ctx.basket_id,
            created_at=ctx.now,
        )
        violations = w.pack.validate(request, spec, ctx.market)
        blocking = self._blocking(violations, allow_freeze=True)
        if blocking:
            raise _Reject("market rules (sized order): " + "; ".join(str(v) for v in blocking))
        if any(v.code is ViolationCode.FREEZE_QUANTITY for v in violations):
            w.requires_slicing, w.freeze_quantity = True, spec.freeze_quantity
        w.request = request
        w.notional_base = Money(
            amount=spec.notional(w.entry_price, sizing.quantity).amount * fx,
            currency=self.base_currency,
        )
        w.details = {**sizing.breakdown, "note": note, "requires_slicing": str(w.requires_slicing)}
        return None

    # ------------------------------------------------------------------ exposure
    def _signed_notional(
        self, ctx: RiskContext, spec: InstrumentSpec, price: Decimal, qty: Decimal
    ) -> Decimal:
        local = spec.notional(price, qty)
        return local.amount * self._fx_to_base(ctx, local.currency)

    def _book_exposure(
        self, w: _Work, account: str | None = None
    ) -> dict[str, tuple[Decimal, InstrumentSpec, str | None, bool]]:
        """key -> (signed base notional, spec, sector, leveraged): book + pending entries over every
        account, or just ``account``."""
        ctx = w.context
        out: dict[str, tuple[Decimal, InstrumentSpec, str | None, bool]] = {}

        def add(
            key: str, amount: Decimal, spec: InstrumentSpec, sector: str | None, lev: bool
        ) -> None:
            prev = out.get(key)
            total = (prev[0] if prev else ZERO) + amount
            out[key] = (
                total,
                spec,
                sector or (prev[2] if prev else None),
                lev or (prev[3] if prev else False),
            )

        for item in ctx.book:
            if account is not None and item.adapter != account:
                continue
            lev = _is_leveraged(
                item.position.product,
                item.spec.instrument.asset_class,
                short=item.position.quantity < 0,
            )
            add(
                item.key,
                self._signed_notional(ctx, item.spec, item.mark_price, item.position.quantity),
                item.spec,
                item.sector,
                lev,
            )
        for pend in ctx.pending:
            if account is not None and pend.adapter != account:
                continue
            req = pend.order.request
            if req.reduce_only:
                continue
            price = req.limit_price or req.stop_price
            if price is None:
                if pend.spec.key == ctx.spec.key and w.entry_price is not None:
                    price = w.entry_price
                else:
                    raise _Reject(
                        f"working order {req.client_order_id} has no price to value it", fault=True
                    )
            qty = pend.order.remaining_quantity * req.side.sign
            lev = _is_leveraged(
                req.product, pend.spec.instrument.asset_class, short=req.side is Side.SELL
            )
            add(
                pend.spec.key,
                self._signed_notional(ctx, pend.spec, price, qty),
                pend.spec,
                pend.sector,
                lev,
            )
        return out

    def _c_exposure(self, w: _Work) -> str | None:
        """Every exposure limit holds for the order's own account (positions over its equity) and,
        with several accounts, again for the portfolio (all accounts over total equity), so buying
        one stock at three brokers cannot slip past a cap."""
        assert w.equity is not None and w.account_equity is not None
        ctx = w.context
        several = len({s.adapter for s in ctx.accounts}) > 1
        self._exposure_pass(
            w, self._book_exposure(w, ctx.adapter if several else None), w.account_equity
        )
        if several:
            try:
                self._exposure_pass(w, self._book_exposure(w), w.equity)
            except _Reject as exc:
                raise _Reject(
                    f"{exc.reason} [all accounts together]", fault=exc.fault, details=exc.details
                ) from exc
        return None

    def _exposure_pass(
        self,
        w: _Work,
        book: dict[str, tuple[Decimal, InstrumentSpec, str | None, bool]],
        total_equity: Money,
    ) -> None:
        ctx, limits, signal = w.context, w.limits, w.signal
        assert w.notional_base is not None and signal is not None
        equity = total_equity.amount
        spec = ctx.spec
        new_signed = w.notional_base.amount * signal.side.sign
        new_lev = _is_leveraged(
            ctx.product, spec.instrument.asset_class, short=signal.side is Side.SELL
        )
        prev = book.get(spec.key)
        book[spec.key] = (
            (prev[0] if prev else ZERO) + new_signed,
            spec,
            ctx.sector or (prev[2] if prev else None),
            new_lev or (prev[3] if prev else False),
        )

        def pct(amount: Decimal) -> Decimal:
            return abs(amount) / equity * _HUNDRED

        instrument_pct = pct(book[spec.key][0])
        if instrument_pct > limits.max_per_instrument_pct:
            raise _Reject(
                f"{spec.key} exposure would be {instrument_pct:.2f}% of equity "
                f"(limit {limits.max_per_instrument_pct}%)"
            )
        gross = sum((abs(v[0]) for v in book.values()), ZERO)
        if gross > limits.max_gross_exposure * equity:
            raise _Reject(
                f"gross exposure would be {gross / equity:.2f}x equity "
                f"(limit {limits.max_gross_exposure}x)"
            )
        net = abs(sum((v[0] for v in book.values()), ZERO))
        if net > limits.net_exposure_cap * equity:
            raise _Reject(
                f"net exposure would be {net / equity:.2f}x equity "
                f"(limit {limits.net_exposure_cap}x)"
            )
        sector = book[spec.key][2]
        if sector is not None:
            sector_total = sum((abs(v[0]) for v in book.values() if v[2] == sector), ZERO)
            if pct(sector_total) > limits.max_per_cluster_pct:
                raise _Reject(
                    f"sector {sector} exposure would be {pct(sector_total):.2f}% "
                    f"(limit {limits.max_per_cluster_pct}%)"
                )
        by_currency: dict[str, Decimal] = {}
        for amount, item_spec, _, _ in book.values():
            ccy = item_spec.instrument.currency
            if ccy != self.base_currency:
                by_currency[ccy] = by_currency.get(ccy, ZERO) + abs(amount)
        for ccy, amount in sorted(by_currency.items()):
            if pct(amount) > limits.currency_cap_pct(ccy):
                raise _Reject(
                    f"{ccy} exposure would be {pct(amount):.2f}% of equity "
                    f"(limit {limits.currency_cap_pct(ccy)}%)"
                )
        open_count = sum(1 for v in book.values() if v[0] != 0)
        if open_count > limits.max_open_positions:
            raise _Reject(f"would hold {open_count} positions (limit {limits.max_open_positions})")
        leveraged = sum((abs(v[0]) for v in book.values() if v[3]), ZERO)
        if leveraged > limits.max_leverage * equity:
            raise _Reject(
                f"leverage would be {leveraged / equity:.2f}x (limit {limits.max_leverage}x)"
            )
        w.details = {
            "instrument_pct": f"{instrument_pct:.4f}",
            "gross_x": f"{gross / equity:.4f}",
            "net_x": f"{net / equity:.4f}",
            "open_positions": str(open_count),
            "leverage_x": f"{leveraged / equity:.4f}",
        }

    def _c_margin(self, w: _Work) -> str | None:
        ctx, limits, request = w.context, w.limits, w.request
        assert request is not None
        if not _is_leveraged(
            ctx.product, ctx.spec.instrument.asset_class, short=request.side is Side.SELL
        ):
            return "skipped"
        account = ctx.account()
        assert account is not None
        if ctx.margin_estimator is None:
            raise _Reject("no margin estimate available for a margin product", fault=True)
        estimate = ctx.margin_estimator(request)
        if estimate is None:
            raise _Reject("broker returned no margin estimate", fault=True)
        try:
            required = ctx.fx.convert(estimate, account.summary.currency)
        except Exception as exc:
            raise _Reject(f"cannot convert margin estimate: {exc}", fault=True) from exc
        available = account.summary.margin_available.amount * limits.margin_safety_factor
        if required.amount > available:
            raise _Reject(
                f"required margin {required} exceeds {limits.margin_safety_factor} x available "
                f"({account.summary.margin_available})"
            )
        w.details = {"required_margin": str(required.amount), "usable_margin": str(available)}
        return None

    def _c_cash(self, w: _Work) -> str | None:
        ctx, request = w.context, w.request
        assert request is not None and w.entry_price is not None and w.pack is not None
        if request.side is not Side.BUY or _is_leveraged(
            ctx.product, ctx.spec.instrument.asset_class
        ):
            return "skipped"
        account = ctx.account()
        assert account is not None
        acct_ccy = account.summary.currency
        spec = ctx.spec
        notional_local = spec.notional(w.entry_price, request.quantity)
        try:
            fees_local = self._fee_estimate(w, request).amount
        except (LookupError, FeeRulesMissingError):
            fees_local = notional_local.amount * _FEE_BUFFER  # no fee data: conservative buffer
        try:
            to_acct = ctx.fx.rate(notional_local.currency, acct_ccy)
        except Exception as exc:
            raise _Reject(f"FX rate unavailable for the cash check: {exc}", fault=True) from exc
        required = (notional_local.amount + fees_local) * to_acct
        reserved = ZERO
        for pend in ctx.pending:
            preq = pend.order.request
            if pend.adapter != ctx.adapter or preq.side is not Side.BUY or preq.reduce_only:
                continue
            if _is_leveraged(preq.product, pend.spec.instrument.asset_class, short=False):
                continue
            price = preq.limit_price or preq.stop_price or w.entry_price
            local = pend.spec.notional(price, pend.order.remaining_quantity)
            reserved += local.amount * ctx.fx.rate(local.currency, acct_ccy)
        if ctx.cash_ledger is not None:
            if ctx.cash_ledger.currency != acct_ccy:
                raise _Reject("cash ledger currency differs from the account currency", fault=True)
            available = ctx.cash_ledger.available_to_buy(ctx.trading_day).amount - reserved
        else:
            unsettled = (
                account.summary.unsettled_cash.amount if account.summary.unsettled_cash else ZERO
            )
            available = account.summary.cash.amount - unsettled - reserved
        if account.summary.buying_power is not None:
            available = min(available, account.summary.buying_power.amount - reserved)
        if required > available:
            raise _Reject(
                f"not enough settled cash: need {required:.2f} {acct_ccy}, "
                f"available {available:.2f} {acct_ccy}"
            )
        w.details = {"required_cash": f"{required:.2f}", "available_cash": f"{available:.2f}"}
        return None

    def _fee_estimate(self, w: _Work, request: OrderRequest) -> Money:
        """Estimated fees in the instrument's currency (raises if the market has no fee data)."""
        assert w.pack is not None and w.entry_price is not None
        return w.pack.estimate_fees(
            w.context.spec,
            request.side,
            request.quantity,
            w.entry_price,
            w.context.trading_day,
            product=request.product,
            brokerage_profile=w.context.brokerage_profile,
        ).total

    def _c_fat_finger(self, w: _Work) -> str | None:
        ctx, limits, request = w.context, w.limits, w.request
        assert request is not None and w.notional_base is not None and w.account_equity is not None
        ref = ctx.quote.reference_price if ctx.quote else None
        if ref is None or ref == 0:
            raise _Reject("no reference price for the fat-finger check", fault=True)
        self._price_deviation(request, ref, limits)
        notional_pct = w.notional_base.amount / w.account_equity.amount * _HUNDRED
        if notional_pct > limits.max_order_notional_pct:
            raise _Reject(
                f"order notional is {notional_pct:.2f}% of equity "
                f"(limit {limits.max_order_notional_pct}%)"
            )
        if ctx.adv is None:
            raise _Reject("average daily volume unknown for the fat-finger check", fault=True)
        cap = ctx.adv * limits.max_adv_pct / _HUNDRED
        if request.quantity > cap:
            raise _Reject(
                f"quantity {request.quantity} exceeds {limits.max_adv_pct}% of average daily "
                f"volume ({cap})"
            )
        return None

    @staticmethod
    def _price_deviation(request: OrderRequest, ref: Decimal, limits: RiskLimits) -> None:
        if (
            request.order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT)
            and request.limit_price is not None
        ):
            deviation = abs(request.limit_price - ref) / abs(ref) * _HUNDRED
            if deviation > limits.max_price_deviation_pct:
                raise _Reject(
                    f"limit price {request.limit_price} is {deviation:.2f}% from the market "
                    f"{ref} (limit {limits.max_price_deviation_pct}%)"
                )

    def _account_of(self, w: _Work) -> str:
        context = w.ctx if w.ctx is not None else w.fctx
        return context.adapter if context is not None else ""

    def _rate_for(self, w: _Work) -> OrderRateLimiter:
        return self._rates.setdefault(self._account_of(w), OrderRateLimiter())

    def _c_rate(self, w: _Work, orders: int = 1) -> str | None:
        limits = w.limits
        reason = self._rate_for(w).check(
            self._now_of(w), limits.orders_per_second_cap, limits.max_orders_per_minute, orders
        )
        if reason:
            raise _Reject(reason)
        return None

    def _duplicate_key(self, w: _Work) -> tuple[str, str, Decimal, str] | None:
        if w.kind is ApprovalKind.SPREAD_LEG and w.spread is not None and w.leg_requests:
            s = w.spread
            return (
                f"{self._account_of(w)}|{s.long_leg.spec.key}|{s.short_leg.spec.key}",
                "SPREAD",
                w.leg_requests[0].quantity,
                s.strategy_id,
            )
        if w.request is None:
            return None
        r = w.request
        return (
            f"{self._account_of(w)}|{r.instrument.key}",
            r.side.value,
            r.quantity,
            r.strategy_id,
        )

    def _c_duplicate(self, w: _Work) -> str | None:
        key = self._duplicate_key(w)
        if key is None:
            raise _Reject("nothing to check for duplicates", fault=True)
        reason = self._dupes.check(
            *key, now=self._now_of(w), window=timedelta(seconds=w.limits.duplicate_window_seconds)
        )
        if reason:
            raise _Reject(reason)
        return None

    def _c_event_blackout(self, w: _Work) -> str | None:
        ctx, limits = w.context, w.limits
        if ctx.events is None:
            raise _Reject("event calendar is not configured", fault=True)
        until = getattr(ctx.events, "valid_until", None)
        if until is not None and ctx.now.date() > until:
            raise _Reject(
                f"the event calendar ends {until.isoformat()}: update it before new entries "
                "(DECISIONS 94)",
                fault=True,
            )
        event = active_blackout(
            ctx.events,
            ctx.now,
            before=timedelta(minutes=limits.event_blackout_before_minutes),
            after=timedelta(minutes=limits.event_blackout_after_minutes),
            exchange=ctx.spec.instrument.exchange,
            instrument_key=ctx.spec.key,
        )
        if event is not None:
            raise _Reject(f"event blackout: {event.name} at {event.ts.isoformat()}")
        return None

    def _c_correlation(self, w: _Work) -> str | None:
        """The correlated-cluster cap holds per account and, with several, for the portfolio."""
        assert w.equity is not None and w.account_equity is not None
        ctx = w.context
        several = len({s.adapter for s in ctx.accounts}) > 1
        self._correlation_pass(
            w, self._book_exposure(w, ctx.adapter if several else None), w.account_equity
        )
        if several:
            try:
                self._correlation_pass(w, self._book_exposure(w), w.equity)
            except _Reject as exc:
                raise _Reject(f"{exc.reason} [all accounts together]", fault=exc.fault) from exc
        return None

    def _correlation_pass(
        self,
        w: _Work,
        book: dict[str, tuple[Decimal, InstrumentSpec, str | None, bool]],
        total_equity: Money,
    ) -> None:
        ctx, limits = w.context, w.limits
        assert w.notional_base is not None
        key = ctx.spec.key
        others = {k: v for k, v in book.items() if k != key and v[0] != 0}
        if not others:
            return
        cluster = abs(
            (book[key][0] if key in book else ZERO)
            + w.notional_base.amount * (w.signal.side.sign if w.signal else 1)
        )
        members: list[str] = []
        for other, value in sorted(others.items()):
            corr = ctx.correlations.correlation(key, other) if ctx.correlations else None
            if corr is None:
                if not limits.assume_correlated_when_unknown:
                    continue
                corr = _ONE
            if abs(corr) >= limits.correlation_threshold:
                cluster += abs(value[0])
                members.append(other)
        cluster_pct = cluster / total_equity.amount * _HUNDRED
        if cluster_pct > limits.max_per_cluster_pct:
            raise _Reject(
                f"correlated cluster ({', '.join(members)}) would be {cluster_pct:.2f}% of equity "
                f"(limit {limits.max_per_cluster_pct}%)"
            )
        w.details = {"cluster_pct": f"{cluster_pct:.4f}", "members": ",".join(members)}
        return

    def _c_options(self, w: _Work) -> str | None:
        ctx, limits, signal = w.context, w.limits, w.signal
        assert signal is not None
        if ctx.spec.instrument.asset_class is not AssetClass.OPTION:
            return "skipped"
        if limits.options_policy is OptionsPolicy.OFF:
            raise _Reject("options are switched off for this risk profile")
        if not ctx.options_opt_in:
            raise _Reject("the strategy has not opted into options")
        if signal.side is Side.SELL:
            raise _Reject("naked short options are never allowed; use a defined-risk spread")
        return None

    # ------------------------------------------------------------------ exits and flatten
    def _c_exit_state(self, w: _Work) -> str | None:
        ctx = w.context
        self._load_limits(w)
        if ctx.mode is not self.mode:
            raise _Reject(
                f"context is {ctx.mode.value} but the engine is {self.mode.value}", fault=True
            )
        state = self._kill.state
        if not state.allows_new_orders:
            raise _Reject(
                f"kill switch is {state.value}: only kill-switch flatten orders are accepted"
            )
        held = self._kill.account_state(ctx.adapter)
        if not held.allows_new_orders:
            raise _Reject(
                f"account {ctx.adapter} is {held.value} by the kill switch: "
                "only kill-switch flatten orders are accepted"
            )
        self._check_clock(ctx.now)
        beats = self._heartbeats.status(ctx.now, ctx.adapter, for_exit=True)
        if beats.missing:
            raise _Reject(f"missing heartbeat: {', '.join(beats.missing)}", fault=True)
        flag = self._recon.reason(ctx.adapter)
        if flag is not None and self._recon.blocks_exits(ctx.adapter):
            raise _Reject(
                f"adapter {ctx.adapter} halted by reconciliation mismatch: {flag}", fault=True
            )
        w.pack = self._pack_for(ctx.spec)
        return None

    def _c_flatten_state(self, w: _Work) -> str | None:
        fctx = w.fctx
        assert fctx is not None
        if fctx.mode is not self.mode:
            raise _Reject(
                f"context is {fctx.mode.value} but the engine is {self.mode.value}", fault=True
            )
        if (
            self._kill.state is not KillSwitchState.FLATTENING
            and self._kill.account_state(fctx.adapter) is not KillSwitchState.FLATTENING
        ):
            raise _Reject("flatten orders are only accepted while the kill switch is flattening")
        w.pack = self._pack_for(fctx.spec)
        return None

    def _c_exit_integrity(self, w: _Work) -> str | None:
        request = w.request
        assert request is not None
        if not request.reduce_only:
            raise _Reject("exit orders must be reduce-only")
        if w.fctx is not None:
            spec, position, pending_exits = w.fctx.spec, w.fctx.position_quantity, ZERO
        else:
            ctx = w.context
            spec = ctx.spec
            position = ctx.position_quantity(spec.key, ctx.adapter)
            pending_exits = sum(
                (
                    p.order.remaining_quantity
                    for p in ctx.pending
                    if p.adapter == ctx.adapter
                    and p.spec.key == spec.key
                    and p.order.request.reduce_only
                    and p.order.request.side is request.side
                ),
                ZERO,
            )
        if request.instrument.key != spec.key:
            raise _Reject(
                f"exit is for {request.instrument.key} but the spec is for {spec.key}", fault=True
            )
        if position == 0:
            raise _Reject("no open position to exit")
        closing_side = Side.SELL if position > 0 else Side.BUY
        if request.side is not closing_side:
            raise _Reject(f"a {request.side.value} would increase the position, not reduce it")
        available = abs(position) - pending_exits
        if request.quantity > available:
            raise _Reject(
                f"exit quantity {request.quantity} exceeds the open quantity not already being "
                f"exited ({available}); it would reverse the position"
            )
        return None

    def _c_market_rules_final(self, w: _Work) -> str | None:
        request = w.request
        assert request is not None and w.pack is not None
        spec = w.fctx.spec if w.fctx else w.context.spec
        market = w.fctx.market if w.fctx else w.context.market
        violations = w.pack.validate(request, spec, market)
        blocking = self._blocking(violations, allow_freeze=True)
        if blocking:
            raise _Reject(
                "market rules: " + "; ".join(str(v) for v in blocking),
                details={"codes": ",".join(v.code.value for v in blocking)},
            )
        if any(v.code is ViolationCode.FREEZE_QUANTITY for v in violations):
            w.requires_slicing, w.freeze_quantity = True, spec.freeze_quantity
        return None

    def _c_fat_finger_exit(self, w: _Work) -> str | None:
        ctx, request, limits = w.context, w.request, w.limits
        assert request is not None
        if request.order_type not in (OrderType.LIMIT, OrderType.STOP_LIMIT):
            return None  # market/stop exits carry no price to sanity-check
        fresh = ctx.freshness
        ref = ctx.quote.reference_price if ctx.quote else None
        if ref is None or fresh is None or not fresh.tradeable:
            raise _Reject(
                "no fresh reference price for a limit exit; use a market exit", fault=True
            )
        self._price_deviation(request, ref, limits)
        return None

    # ------------------------------------------------------------------ spreads
    def _c_spread_structure(self, w: _Work) -> str | None:
        spread = w.spread
        assert spread is not None and w.short_ctx is not None
        if (
            w.context.spec.key != spread.long_leg.spec.key
            or w.short_ctx.spec.key != spread.short_leg.spec.key
        ):
            raise _Reject("spread contexts do not match the legs", fault=True)
        try:
            max_loss = vertical_max_loss_per_share(spread)
        except SpreadError as exc:
            raise _Reject(f"not a supported defined-risk spread: {exc}") from exc
        w.details = {"max_loss_per_share": str(max_loss)}
        return None

    def _c_spread_instruments(self, w: _Work) -> str | None:
        spread = w.spread
        assert spread is not None and w.short_ctx is not None
        limits = w.limits
        self._instrument_checks(w.context, spread.long_leg.spec.key, Side.BUY, limits, w)
        self._instrument_checks(w.short_ctx, spread.short_leg.spec.key, Side.SELL, limits, w)
        return None

    def _c_spread_options(self, w: _Work) -> str | None:
        if w.limits.options_policy is OptionsPolicy.OFF:
            raise _Reject("options are switched off for this risk profile")
        if not w.context.options_opt_in:
            raise _Reject("the strategy has not opted into options")
        return None

    def _c_spread_sizing(self, w: _Work) -> str | None:
        spread, ctx, limits = w.spread, w.context, w.limits
        assert spread is not None and w.short_ctx is not None and w.account_equity is not None
        spec = spread.long_leg.spec
        max_loss = vertical_max_loss_per_share(spread)
        fx = self._fx_to_base(ctx, spec.instrument.currency)
        ramp, vol, alloc, note = self._multipliers(w)
        step = max(spec.quantity_step, spread.short_leg.spec.quantity_step)
        try:
            sizing = size_position(
                SizingInputs(
                    equity=w.account_equity,
                    risk_pct=limits.risk_per_trade_pct,
                    entry=max_loss,
                    stop=ZERO,
                    multiplier=spec.multiplier,
                    price_divisor=spec.price_divisor,
                    fx_to_base=fx,
                    quantity_step=step,
                    ramp_multiplier=ramp,
                    volatility_multiplier=vol,
                    allocator_weight=alloc,
                )
            )
        except SizingError as exc:
            raise _Reject(f"sizing failed: {exc}", fault=True) from exc
        w.sizing = sizing
        if not sizing.ok:
            raise _Reject("spread too small for the risk budget (rounds down to zero)")
        requests: list[OrderRequest] = []
        for leg, leg_ctx in ((spread.long_leg, ctx), (spread.short_leg, w.short_ctx)):
            req = OrderRequest(
                client_order_id=self._new_cid(ctx.mode),
                mode=ctx.mode,
                instrument=leg.spec.instrument,
                side=leg.side,
                order_type=OrderType.LIMIT,
                quantity=sizing.quantity,
                limit_price=leg.limit_price,
                product=ctx.product,
                strategy_id=spread.strategy_id,
                strategy_version=spread.strategy_version,
                signal_id=spread.signal_id,
                account_id=ctx.adapter,
                created_at=ctx.now,
                # the short leg is allowed only as part of this defined-risk pair
            )
            pack = self._pack_for(leg.spec)
            blocking = self._blocking(
                pack.validate(req, leg.spec, leg_ctx.market), allow_freeze=False
            )
            if blocking:
                raise _Reject(
                    f"market rules ({leg.spec.key}): " + "; ".join(str(v) for v in blocking)
                )
            requests.append(req)
        w.leg_requests = requests
        w.details = {**sizing.breakdown, "note": note}
        return None

    def _c_spread_fat_finger(self, w: _Work) -> str | None:
        limits = w.limits
        assert w.short_ctx is not None
        for req, leg_ctx in zip(w.leg_requests, (w.context, w.short_ctx), strict=True):
            ref = leg_ctx.quote.reference_price if leg_ctx.quote else None
            if ref is None or ref == 0:
                raise _Reject(f"no reference price for {req.instrument.key}", fault=True)
            self._price_deviation(req, ref, limits)
        return None

    def _c_spread_rate(self, w: _Work) -> str | None:
        return self._c_rate(w, orders=len(w.leg_requests))

    # ================================================================== journal payload
    def _strategy_version(self, w: _Work) -> tuple[str, str]:
        if w.signal is not None:
            return w.signal.strategy_id, w.signal.strategy_version
        if w.spread is not None:
            return w.spread.strategy_id, w.spread.strategy_version
        if w.request is not None:
            return w.request.strategy_id, w.request.strategy_version
        return "unknown", "unknown"

    def _strategy_of(self, w: _Work) -> str | None:
        return self._strategy_version(w)[0]

    def _payload(self, w: _Work, decision: Decision) -> dict[str, Any]:
        def safe(model: object) -> object:
            try:
                if isinstance(model, BaseModel):
                    return model.model_dump(mode="json")
            except Exception:  # noqa: S110 - a broken input must not stop the decision being logged
                pass
            return repr(model)

        ctx = w.ctx or None
        inputs: dict[str, Any] = {
            "signal": safe(w.signal) if w.signal else None,
            "request": safe(w.request) if w.request else None,
            "spread": repr(w.spread) if w.spread else None,
        }
        if ctx is not None:
            inputs["context"] = {
                "now": ctx.now.isoformat(),
                "trading_day": ctx.trading_day.isoformat(),
                "mode": ctx.mode.value,
                "adapter": ctx.adapter,
                "instrument": ctx.spec.key,
                "product": ctx.product.value,
                "quote": safe(ctx.quote) if ctx.quote else None,
                "freshness": ctx.freshness.status.value if ctx.freshness else None,
                "halted": ctx.market.halted,
                "circuit_lock": ctx.market.circuit_lock.value,
                "positions": {b.key: format(b.position.quantity, "f") for b in ctx.book},
                "pending_orders": [p.order.client_order_id for p in ctx.pending],
                "atr": str(ctx.atr) if ctx.atr is not None else None,
                "adv": str(ctx.adv) if ctx.adv is not None else None,
                "volatility_percentile": str(ctx.volatility_percentile)
                if ctx.volatility_percentile is not None
                else None,
                "allocator_weight": str(ctx.allocator_weight),
                "equity_base": str(w.equity.amount) if w.equity else None,
            }
        elif w.fctx is not None:
            inputs["flatten_context"] = {
                "now": w.fctx.now.isoformat(),
                "instrument": w.fctx.spec.key,
                "position": format(w.fctx.position_quantity, "f"),
            }
        return {
            "decision": {
                "approved": decision.approved,
                "kind": decision.kind.value,
                "reason": decision.reason,
                "rejected_by": decision.rejected_by,
                "fault": decision.fault,
                "shadow_would_approve": decision.shadow_would_approve,
                "orders": [
                    {
                        "client_order_id": a.request.client_order_id,
                        "quantity": format(a.request.quantity, "f"),
                        "token_expires": a.expires_at.isoformat(),
                        "requires_slicing": a.requires_slicing,
                    }
                    for a in decision.approved_orders
                ],
            },
            "checks": [
                {
                    "name": c.name,
                    "outcome": c.outcome.value,
                    "reason": c.reason,
                    "fault": c.fault,
                    "details": c.details,
                }
                for c in decision.checks
            ],
            "sizing": dict(w.sizing.breakdown) if w.sizing else None,
            "limits_sha256": decision.limits_sha256,
            "limits_profile": w.snapshot.effective.profile.value if w.snapshot else None,
            "inputs": inputs,
        }

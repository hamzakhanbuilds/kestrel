"""The order manager: the single entry point to brokers (SPEC §9).

Public surface
--------------
``submit(approved, adapter=...)``  verify the approval token, then send (sliced if needed)
``exit_position(...)``             ask the exit gateway (Risk Engine) to approve a reduce-only exit
``on_fill(adapter, fill)``         ingest an execution (idempotent); keeps positions and stops right
``cancel(client_order_id)``        cancel one order (a sliced parent cancels its children)
``start()``                        crash recovery: resolve intents, reconcile, rebuild stops
``resolve_unknown_orders()``       ask the broker about every UNKNOWN order

Invariants this module enforces (each has a test)
-------------------------------------------------
* Every transition is persisted before the side effect it describes (write-ahead intent).
* After an ambiguous send the broker is *asked* (``order_status``) before anything is resent; a
  resend happens only after the broker has confirmed twice that it never received the order.
* No order reaches an adapter except through this module (``AdapterHandle.call``).
* Protective and exit orders are reduce-only, on the closing side, and never larger than the
  current position (a stop that already closed the position cannot be followed by an exit that
  opens the opposite one).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

from bot.brokers.backoff import backoff_delays
from bot.brokers.base import (
    AdapterError,
    AmbiguousError,
    AuthError,
    BrokerAdapter,
    BrokerOrder,
    NotSupportedError,
    OrderRejectedError,
    RateLimitError,
    TransientError,
)
from bot.core.clock import Clock
from bot.core.decimals import ZERO
from bot.core.enums import OrderStatus, OrderType, ProductType, Side, TimeInForce
from bot.core.ids import new_client_order_id
from bot.core.instruments import InstrumentSpec
from bot.core.journal import Journal
from bot.core.journal.events import EventType, NewEvent
from bot.core.journal.records import TradeRecord
from bot.core.journal.writeahead import Intent, WriteAhead
from bot.core.market import Quote
from bot.core.money import Money
from bot.core.orders import Fill, Order, OrderAck, OrderRequest
from bot.markets.pack import DataDrivenRulePack
from bot.markets.registry import RulePackRegistry
from bot.oms.config import OmsConfig
from bot.oms.errors import (
    AdapterBlockedError,
    ApprovalRejectedError,
    IllegalTransitionError,
    NotAcceptingError,
    PolicyViolationError,
)
from bot.oms.faults import FaultInjector
from bot.oms.handle import AdapterHandle
from bot.oms.locks import InstrumentLocks
from bot.oms.settlement import SettlementTracker
from bot.oms.states import check_transition
from bot.oms.store import OmsStore, OrderMeta, TradeTotals
from bot.risk.alerts import Alert, AlertLevel
from bot.risk.errors import ApprovalError
from bot.risk.switch_state import KillSwitchState
from bot.risk.system import RiskSystem
from bot.risk.tokens import ApprovalKind, ApprovedOrder

__all__ = ["ComplianceHook", "ExitGateway", "OrderManager", "Repricer"]

S = OrderStatus
_WORKING = (S.ACKNOWLEDGED, S.PARTIALLY_FILLED)


class ExitGateway(Protocol):
    """Supplied by the strategy runner: builds the Risk Engine context and returns an approval for a
    reduce-only exit (``RiskEngine.evaluate_exit``).  The OMS cannot approve its own exits."""

    async def approve_exit(self, request: OrderRequest, adapter: str) -> ApprovedOrder | None: ...


class ComplianceHook(Protocol):
    """Jurisdiction rules (``bot.compliance.gate.ComplianceGate``); they refuse entries only."""

    def review(self, request: OrderRequest, adapter: str, *, entry: bool) -> Any: ...

    def on_reject(self, request: OrderRequest, reason: str) -> None: ...


class Repricer(Protocol):
    """Supplied by the strategy runner: a freshly approved replacement for a stale working order."""

    async def reprice(self, order: Order, adapter: str) -> ApprovedOrder | None: ...


@dataclass(frozen=True)
class _Placed:
    ack: OrderAck


@dataclass(frozen=True)
class _Found:
    broker_order: BrokerOrder


@dataclass(frozen=True)
class _Rejected:
    reason: str
    code: str


@dataclass(frozen=True)
class _Unknown:
    reason: str


_PlaceResult = _Placed | _Found | _Rejected | _Unknown


class OrderManager:
    def __init__(
        self,
        *,
        risk: RiskSystem,
        journal: Journal,
        adapters: Sequence[BrokerAdapter],
        clock: Clock,
        config: OmsConfig | None = None,
        specs: Mapping[str, InstrumentSpec] | None = None,
        exit_gateway: ExitGateway | None = None,
        repricer: Repricer | None = None,
        faults: FaultInjector | None = None,
        sleep: Callable[..., Awaitable[None]] = asyncio.sleep,
        base_currency: str | None = None,
        fx: Any = None,
        entry_gate: Callable[[], str | None] | None = None,
        adv: Callable[[str], Decimal | None] | None = None,
        registry: RulePackRegistry | None = None,
        regime: Callable[[str, datetime], str | None] | None = None,
        compliance: ComplianceHook | None = None,
        fill_notify: Callable[[str, Fill, Order, OrderMeta], Awaitable[None]] | None = None,
    ) -> None:
        self.risk, self.journal, self.clock = risk, journal, clock
        self.compliance = compliance
        self._compliance_tags: dict[
            str, dict[str, str]
        ] = {}  # order id -> tags (Algo-ID ...) for the audit trail
        self.regime = regime  # (exchange, time) -> regime label at that time, stored on every trade
        self.fill_notify = fill_notify  # G-18: async (adapter, fill, order, meta) -> None
        self._notify_tasks: set[asyncio.Task[None]] = set()
        self.entry_gate = entry_gate  # e.g. the license: a reason string freezes NEW entries only
        self.adv = adv  # instrument key -> average daily volume (units); enables ADV slicing
        self.registry = registry  # rule packs (ticks, settlement dates); optional
        self.settlement = (
            SettlementTracker(registry, lambda code, msg: self.alert(AlertLevel.WARNING, code, msg))
            if registry is not None
            else None
        )  # feeds RiskContext.cash_ledger (bug #18)
        self.config = config or OmsConfig()
        self.specs: dict[str, InstrumentSpec] = dict(specs or {})
        self.exit_gateway, self.repricer = exit_gateway, repricer
        self.faults = faults or FaultInjector.NONE  # type: ignore[attr-defined]
        self._sleep = sleep
        self.base_currency = base_currency or risk.base_currency
        self.fx = fx
        self.alerts = risk.alerts
        self.store = OmsStore(journal)
        self.wa = WriteAhead(journal)
        self.locks = InstrumentLocks()
        self.handles: dict[str, AdapterHandle] = {
            a.name: AdapterHandle(a, self.config, clock, self.alerts, risk.heartbeats, sleep=sleep)
            for a in adapters
        }
        if "oms" not in risk.heartbeats.components:
            risk.heartbeats.register("oms", max_silence=self.config.reconcile_interval * 3)
        self.ready = False
        self._boid_index: dict[tuple[str, str], str] = {}  # (adapter, broker order id) -> cid
        self._ref_index: dict[tuple[str, str], str] = {}  # (adapter, broker-side reference) -> cid
        self._chase_attempts: dict[str, int] = {}
        self.quotes: dict[
            str, Quote
        ] = {}  # last quote per instrument (kill-switch limit fallbacks)
        from bot.oms.margin import MarginMonitor  # noqa: PLC0415 - mutual dependency
        from bot.oms.protection import ProtectionManager  # noqa: PLC0415 - mutual dependency

        self.protection = ProtectionManager(self)
        self.margin = MarginMonitor(self)  # SPEC §8.3: critical margin -> reduce largest risk first
        from bot.oms.spreads import SpreadManager  # noqa: PLC0415 - mutual dependency

        self.spreads = SpreadManager(self)  # defined-risk option spreads (legged, guarded)
        # high/low since each position opened (MAE/MFE) and the instruments known to be flat
        self._extremes: dict[tuple[str, str], tuple[Decimal | None, Decimal | None]] = {}
        self._flat: set[tuple[str, str]] = set()

    # ------------------------------------------------------------------ small helpers
    def alert(self, level: AlertLevel, code: str, message: str, **details: Any) -> None:
        self.alerts.emit(Alert(level, code, message, self.clock.now(), dict(details)))

    def beat(self) -> None:
        self.risk.heartbeats.beat("oms", self.clock.now())

    def handle(self, adapter: str) -> AdapterHandle:
        try:
            return self.handles[adapter]
        except KeyError:
            raise AdapterBlockedError(f"unknown adapter {adapter!r}") from None

    def get_order(self, client_order_id: str) -> Order | None:
        with self.journal.transaction() as tx:
            return tx.get_order(client_order_id)

    def spec_for(self, instrument_key: str) -> InstrumentSpec | None:
        return self.specs.get(instrument_key)

    def _index(self, adapter: str, order: Order) -> None:
        cid = order.client_order_id
        self._ref_index[(adapter, self.handle(adapter).adapter.client_ref(cid))] = cid
        if order.broker_order_id:
            self._boid_index[(adapter, order.broker_order_id)] = cid

    def resolve_cid(self, adapter: str, fill: Fill) -> str | None:
        for ref in (fill.client_order_id,):
            if ref and self.get_order(ref) is not None:
                return ref
            if ref and (adapter, ref) in self._ref_index:
                return self._ref_index[(adapter, ref)]
        if fill.broker_order_id and (adapter, fill.broker_order_id) in self._boid_index:
            return self._boid_index[(adapter, fill.broker_order_id)]
        return None

    # ------------------------------------------------------------------ gate
    def _gate(self, approved: ApprovedOrder, adapter: str) -> None:
        kind = approved.kind
        state = self.risk.kill_holder.state
        if state is not KillSwitchState.ARMED and kind is not ApprovalKind.FLATTEN:
            raise NotAcceptingError(
                f"kill switch is {state.value}: only flatten orders are accepted"
            )
        held = self.risk.kill_holder.account_state(adapter)
        if held is not KillSwitchState.ARMED and kind is not ApprovalKind.FLATTEN:
            raise NotAcceptingError(
                f"account {adapter} is {held.value} by the kill switch: "
                "only flatten orders are accepted"
            )
        if kind in (ApprovalKind.ENTRY, ApprovalKind.SPREAD_LEG) and self.entry_gate is not None:
            reason = self.entry_gate()
            if reason:
                raise NotAcceptingError(f"new entries are frozen: {reason}")
        if not self.ready and kind in (ApprovalKind.ENTRY, ApprovalKind.SPREAD_LEG):
            raise NotAcceptingError("start-up recovery has not finished: not accepting new signals")
        handle = self.handle(adapter)
        if handle.entries_blocked and kind in (ApprovalKind.ENTRY, ApprovalKind.SPREAD_LEG):
            raise AdapterBlockedError(f"{adapter}: new orders blocked: {handle.entries_blocked}")
        protective_exit = kind is ApprovalKind.EXIT and handle.blocked_reason is None
        if not handle.usable and kind is not ApprovalKind.FLATTEN and not protective_exit:
            # an exit passes the circuit's cool-off (DECISIONS 93); an auth block stops it too
            raise AdapterBlockedError(
                f"{adapter} is not usable: {handle.blocked_reason or 'circuit open'}"
            )
        req = approved.request
        if (
            kind in (ApprovalKind.ENTRY, ApprovalKind.SPREAD_LEG)
            and req.order_type is OrderType.MARKET
            and self.config.market_entries == "reject"
        ):
            raise PolicyViolationError(
                "market orders are only for exits and the kill switch: entries must be limit orders"
            )
        if kind in (
            ApprovalKind.ENTRY,
            ApprovalKind.SPREAD_LEG,
        ) and self.risk.reconciliation.reason(adapter):
            raise AdapterBlockedError(f"{adapter} is halted by a reconciliation mismatch")
        self._compliance_review(req, adapter, kind in (ApprovalKind.ENTRY, ApprovalKind.SPREAD_LEG))

    def _compliance_review(self, req: OrderRequest, adapter: str, entry: bool) -> None:
        """Entries that break a rule (or whose check fails) are refused; exits never are."""
        if self.compliance is None:
            return
        try:
            verdict = self.compliance.review(req, adapter, entry=entry)
        except Exception as exc:
            if entry:
                raise PolicyViolationError(
                    f"compliance check failed ({type(exc).__name__}): entry refused"
                ) from exc
            self.alert(
                AlertLevel.WARNING,
                "oms.compliance_error",
                f"{req.instrument.key}: {type(exc).__name__} (exit sent anyway)",
            )
            return
        if entry and verdict.violations:
            raise PolicyViolationError("compliance: " + "; ".join(verdict.violations))
        self._compliance_tags[req.client_order_id] = dict(verdict.tags)
        while len(self._compliance_tags) > 2000:
            self._compliance_tags.pop(next(iter(self._compliance_tags)))

    # ------------------------------------------------------------ submit (single entry point)
    async def submit(
        self,
        approved: ApprovedOrder,
        *,
        adapter: str,
        attribution: Mapping[str, str] | None = None,
    ) -> Order:
        """``attribution`` (entries): what the trade journal needs about the decision, e.g.
        ``signal_ts``, ``parameters_hash``, ``ai_verdict``, ``ai_thesis`` (SPEC §7.1)."""
        now = self.clock.now()
        try:
            verified = self.risk.require_approval(approved, now)
        except ApprovalError as exc:
            self.alert(
                AlertLevel.CRITICAL,
                "oms.approval_rejected",
                f"order refused: {exc}",
                client_order_id=getattr(
                    getattr(approved, "request", None), "client_order_id", None
                ),
            )
            raise ApprovalRejectedError(str(exc)) from exc
        if (
            verified.request.account_id != adapter
        ):  # one order, one account: a token is never usable on another account
            self.alert(
                AlertLevel.CRITICAL,
                "oms.account_mismatch",
                f"order refused: approved for account {verified.request.account_id!r}, "
                f"submitted to {adapter!r}",
                client_order_id=verified.request.client_order_id,
            )
            raise ApprovalRejectedError(
                f"the approval is for account {verified.request.account_id!r}, not {adapter!r}"
            )
        self._gate(verified, adapter)
        req = verified.request
        self.beat()
        async with self.locks.hold(adapter, req.instrument.key):
            existing = self.get_order(req.client_order_id)
            if existing is not None:  # idempotent: the same approval is never sent twice
                return existing
            kind = {
                ApprovalKind.ENTRY: "entry",
                ApprovalKind.SPREAD_LEG: "entry",
                ApprovalKind.EXIT: "exit",
                ApprovalKind.FLATTEN: "flatten",
            }[verified.kind]
            if kind in ("exit", "flatten"):
                self._check_reduce_only(adapter, req)
            meta = OrderMeta(
                req.client_order_id,
                adapter,
                kind,
                req.instrument.key,
                req.strategy_id,
                expected_price=self._expected_price(req) if kind == "entry" else None,
                decision_id=verified.decision_id,
                stop_price=verified.stop_price,
                target_price=verified.target_price,
                risk_amount=verified.risk_amount.amount if verified.risk_amount else None,
                freeze_quantity=verified.freeze_quantity,
                group_id=verified.group_id,
                attribution=dict(attribution) if attribution and kind == "entry" else None,
            )
            chunks = self._slice_plan(verified)
            if len(chunks) > 1:
                return await self._submit_sliced(verified, adapter, meta, chunks)
            return await self._send(req, adapter, meta)

    def _presend_problem(self, request: OrderRequest) -> str | None:
        """Structural market rules (order type, lot, freeze, tick grid) for the order as it will be
        sent: slices, reprices and protective orders are built here, after the Risk Engine's check.
        Without a rule registry (unit tests of the order system alone) nothing is checked.

        A rule that is *broken* refuses the order.  A rule that *cannot be checked* (the instrument
        left the daily files, the pack is missing, the check raised) refuses an entry (fail closed)
        but never a reduce-only order: a position must stay closable (BUG-047, DECISIONS 93)."""
        if self.registry is None:
            return None
        spec = self.spec_for(request.instrument.key)
        pack = self.registry.pack_for_exchange(request.instrument.exchange)
        unchecked: str | None = None
        violations: list[Any] = []
        if spec is None or pack is None:
            unchecked = f"no market rules or instrument data for {request.instrument.key}"
        else:
            try:
                violations = list(pack.validate_presend(request, spec))
            except Exception as exc:  # a broken check
                unchecked = f"market-rule check failed ({type(exc).__name__}: {exc})"
        if unchecked is not None:
            if not request.reduce_only:
                return unchecked
            self.alert(
                AlertLevel.CRITICAL,
                "oms.presend_unchecked",
                f"reduce-only {request.instrument.key} sent unchecked: {unchecked}",
                client_order_id=request.client_order_id,
            )
            return None
        return "; ".join(v.message for v in violations) if violations else None

    def _expected_price(self, req: OrderRequest) -> Decimal | None:
        """The price an entry expects as it goes out: the touch (ask for a buy, bid for a sell).

        Slippage is measured against this, so it holds no half-spread.  ``None`` without a quote.
        """
        quote = self.quotes.get(req.instrument.key)
        if quote is None:
            return None
        return quote.ask if req.side is Side.BUY else quote.bid

    def _check_reduce_only(self, adapter: str, req: OrderRequest) -> None:
        pos = self.store.position(adapter, req.instrument.key)
        held = pos.quantity if pos else ZERO
        closing = Side.SELL if held > 0 else Side.BUY
        if held == 0 or req.side is not closing or req.quantity > abs(held):
            raise PolicyViolationError(
                "a reduce-only order must close the position: "
                f"held {held}, order {req.side.value} {req.quantity}"
            )

    # ------------------------------------------------------------------ slicing (bug class #8)
    def _slice_plan(self, approved: ApprovedOrder) -> list[Decimal]:
        """Child quantities: never above the exchange freeze quantity, and for entries never above
        ``max_adv_fraction`` of average daily volume when ADV is known (bug class #8)."""
        req = approved.request
        spec = self.spec_for(req.instrument.key)
        step = spec.quantity_step if spec else Decimal(1)
        caps: list[Decimal] = []
        if approved.requires_slicing and approved.freeze_quantity is not None:
            caps.append(approved.freeze_quantity)
        fraction = self.config.max_adv_fraction
        if fraction is not None and self.adv is not None and not req.reduce_only:
            adv = self.adv(req.instrument.key)
            if adv is not None and adv > 0:
                caps.append(max(adv * fraction, step))  # at least one lot per slice
        if not caps:
            return [req.quantity]
        limit = min(caps)
        if limit % step:
            limit = (limit // step) * step  # a slice must be a whole number of lots
        if limit <= 0 or req.quantity <= limit:
            return [req.quantity]
        chunks: list[Decimal] = []
        remaining = req.quantity
        while remaining > 0:
            q = min(limit, remaining)
            chunks.append(q)
            remaining -= q
        if len(chunks) > self.config.max_slices:
            raise PolicyViolationError(
                f"{req.client_order_id}: {len(chunks)} slices exceed the "
                f"{self.config.max_slices}-slice cap"
            )
        return chunks

    async def _submit_sliced(
        self, approved: ApprovedOrder, adapter: str, meta: OrderMeta, chunks: list[Decimal]
    ) -> Order:
        req, now = approved.request, self.clock.now()
        parent_meta = OrderMeta(**{**meta.__dict__, "kind": "parent"})
        parent = Order(request=req, status=S.APPROVED, created_at=now, updated_at=now)
        self.store.save_order(parent, parent_meta)
        parent = parent.with_update(status=S.SUBMITTING)
        self.store.save_order(parent)
        self.alert(
            AlertLevel.INFO,
            "oms.sliced",
            f"{req.client_order_id}: {len(chunks)} child orders",
            quantity=str(req.quantity),
            slices=[str(c) for c in chunks],
        )
        for i, qty in enumerate(chunks):
            child_req = req.model_copy(
                update={
                    "client_order_id": new_client_order_id(req.mode),
                    "quantity": qty,
                    "parent_client_order_id": req.client_order_id,
                }
            )
            child_meta = OrderMeta(
                **{
                    **meta.__dict__,
                    "client_order_id": child_req.client_order_id,
                    "kind": "child",
                    "parent_id": req.client_order_id,
                }
            )
            child = await self._send(child_req, adapter, child_meta)
            if child.status in (S.REJECTED, S.UNKNOWN):
                self.alert(
                    AlertLevel.WARNING,
                    "oms.slice_halted",
                    f"slice {i + 1}/{len(chunks)} of {req.client_order_id} ended "
                    f"{child.status.value}: remaining slices not sent",
                )
                break
            if i < len(chunks) - 1 and self.config.slice_delay > timedelta(0):
                await self._sleep(self.config.slice_delay.total_seconds())
        return self.derive_parent(req.client_order_id)

    def derive_parent(self, parent_id: str) -> Order:
        """The parent's state is *derived* from its children, never set independently."""
        parent = self.get_order(parent_id)
        assert parent is not None
        kids = self.store.children(parent_id)
        if not kids:
            return parent
        filled = sum((k.filled_quantity for k in kids), ZERO)
        notional = sum(
            (k.filled_quantity * k.avg_fill_price for k in kids if k.avg_fill_price), ZERO
        )
        avg = notional / filled if filled else None
        total = parent.request.quantity
        statuses = {k.status for k in kids}
        sent = sum((k.request.quantity for k in kids), ZERO)
        halted = bool(statuses & {S.REJECTED, S.CANCELLED, S.EXPIRED})
        if filled >= total:
            status = S.FILLED
        elif (sent < total and not halted) or (
            statuses & set(_WORKING)
            or S.SUBMITTING in statuses
            or S.UNKNOWN in statuses
            or S.APPROVED in statuses
        ):  # more slices are still to be sent
            status = S.PARTIALLY_FILLED if filled > 0 else S.ACKNOWLEDGED
        elif statuses == {S.REJECTED}:
            status = S.REJECTED
        elif statuses <= {S.CANCELLED, S.EXPIRED, S.REJECTED, S.FILLED}:
            status = S.CANCELLED if S.CANCELLED in statuses or filled > 0 else S.EXPIRED
        else:
            status = parent.status
        if status is S.PARTIALLY_FILLED and not 0 < filled < total:
            status = S.ACKNOWLEDGED if filled == 0 else parent.status
        if status is not parent.status:
            with contextlib.suppress(IllegalTransitionError):
                check_transition(parent_id, parent.status, status)
        updated = parent.with_update(
            status=status,
            filled_quantity=min(filled, total),
            avg_fill_price=avg if filled else None,
            updated_at=self.clock.now(),
        )
        if updated != parent:
            self.store.save_order(updated)
        return updated

    # ------------------------------------------------------------------ the send path
    async def _send(self, request: OrderRequest, adapter: str, meta: OrderMeta) -> Order:
        handle = self.handle(adapter)
        now = self.clock.now()
        approved_row = Order(request=request, status=S.APPROVED, created_at=now, updated_at=now)
        self.store.save_order(approved_row, meta)  # 1. persisted before anything else
        self.faults.hit("after_approved")
        problem = self._presend_problem(request)
        if problem is not None:  # the market rules again, just before sending (SPEC §4.2)
            check_transition(request.client_order_id, S.APPROVED, S.REJECTED)
            refused = approved_row.with_update(
                status=S.REJECTED, reject_reason=f"RULES: {problem}", updated_at=self.clock.now()
            )
            self.store.save_order(refused)
            self.alert(
                AlertLevel.WARNING if meta.kind in ("stop", "target") else AlertLevel.CRITICAL,
                "oms.presend_rejected",
                f"{meta.kind} {request.instrument.key} not sent: {problem}",
                client_order_id=request.client_order_id,
            )
            if meta.parent_id:
                self.derive_parent(meta.parent_id)
            return refused
        order = approved_row.with_update(status=S.SUBMITTING)
        check_transition(request.client_order_id, S.APPROVED, S.SUBMITTING)
        intent = self.wa.begin(  # 2. SUBMITTING + the write-ahead intent, atomically
            EventType.ORDER_SUBMIT,
            {
                "client_order_id": request.client_order_id,
                "adapter": adapter,
                "kind": meta.kind,
                "instrument": request.instrument.key,
                "side": request.side.value,
                "quantity": str(request.quantity),
                "order_type": request.order_type.value,
                "compliance": self._compliance_tags.get(
                    meta.parent_id or request.client_order_id, {}
                ),
            },
            entity_type="order",
            entity_id=request.client_order_id,
            strategy_id=request.strategy_id,
            order=order,
        )
        self.faults.hit("after_intent")
        result = await self._place(handle, request)  # 3. the side effect
        self.faults.hit("after_send")
        final = self._finish(intent, order, result, handle)  # 4. the outcome
        self.faults.hit("after_outcome")
        self._index(adapter, final)
        if final.status in (S.ACKNOWLEDGED, S.PARTIALLY_FILLED, S.FILLED):
            await self.catch_up_fills(
                adapter,
                since=order.created_at - self.config.fill_recovery_overlap,
                held_key=request.instrument.key,  # this call holds that instrument's lock
            )
            final = self.get_order(request.client_order_id) or final
        if meta.parent_id:
            self.derive_parent(meta.parent_id)
        return final

    async def _place(self, handle: AdapterHandle, request: OrderRequest) -> _PlaceResult:
        cid = request.client_order_id
        delays = backoff_delays(self.config.backoff_base, self.config.backoff_cap)
        for _ in range(self.config.max_send_attempts):
            try:
                ack = await handle.call(
                    lambda: handle.adapter.place_order(request),
                    op="place_order",
                    protective=request.reduce_only,
                )
                return _Placed(ack)
            except RateLimitError as exc:  # throttled: nothing was processed
                wait = exc.retry_after.total_seconds() if exc.retry_after else 1
                await self._sleep(wait)
            except AmbiguousError:
                outcome = await self._query_until_known(handle, cid)
                if isinstance(outcome, _Found):
                    return outcome
                if isinstance(outcome, _Unknown):
                    return outcome
                # confirmed absent twice: the broker never received it, so one more attempt is safe
            except TransientError:  # nothing was sent
                await self._sleep(next(delays).total_seconds())
                await handle.reconnect(attempts=1)
            except OrderRejectedError as exc:
                if exc.code == "DUPLICATE":
                    outcome = await self._query_until_known(handle, cid)
                    if isinstance(outcome, _Found):
                        return outcome
                return _Rejected(str(exc), exc.code or "REJECTED")
            except AuthError as exc:
                return _Rejected(f"authentication failed: {exc}", "AUTH")
            except AdapterBlockedError as exc:
                return _Rejected(str(exc), "BLOCKED")
            except NotSupportedError as exc:
                return _Rejected(str(exc), "NOT_SUPPORTED")
            except AdapterError as exc:  # neither "sent" nor "not sent" is known
                return _Unknown(f"unclassified adapter failure: {exc}")
            except Exception as exc:
                # not an adapter error (a bug, or an unwrapped library error): the request may have
                # reached the broker, so this is the ambiguous case. Ask; never resend blind.
                outcome = await self._query_until_known(handle, cid)
                if isinstance(outcome, _Found):
                    return outcome
                return _Unknown(
                    f"unexpected {type(exc).__name__} from the adapter ({exc}); not resent"
                )
        return _Rejected(
            f"could not reach the broker after {self.config.max_send_attempts} attempts "
            "(nothing was sent)",
            "UNREACHABLE",
        )

    async def _query_until_known(
        self, handle: AdapterHandle, cid: str
    ) -> _Found | _Unknown | _Rejected:
        """Ask the broker if it has the order; ``_Rejected('ABSENT')`` means confirmed absent."""
        delays = backoff_delays(self.config.backoff_base, self.config.backoff_cap)
        absent = 0
        for _ in range(self.config.status_query_attempts):
            try:
                found = await handle.call(
                    lambda: handle.adapter.order_status(cid), op="order_status"
                )
            except (TransientError, AmbiguousError, AdapterBlockedError, RateLimitError):
                await self._sleep(next(delays).total_seconds())
                continue
            except AdapterError as exc:
                return _Unknown(f"status query failed: {exc}")
            except Exception as exc:
                return _Unknown(f"status query failed unexpectedly ({type(exc).__name__}): {exc}")
            if found is not None:
                return _Found(found)
            absent += 1
            if absent >= self.config.absent_confirmations:
                return _Rejected("confirmed absent", "ABSENT")
            await self._sleep(next(delays).total_seconds())
        return _Unknown("the broker could not say whether it has the order")

    def _finish(
        self, intent: Intent, order: Order, result: _PlaceResult, handle: AdapterHandle
    ) -> Order:
        now = self.clock.now()
        cid = order.client_order_id
        if isinstance(result, _Placed):
            status = self._map(result.ack.status)
            updated = order.with_update(
                status=status,
                broker_order_id=result.ack.broker_order_id,
                updated_at=now,
                reject_reason=result.ack.message if status is S.REJECTED else None,
            )
        elif isinstance(result, _Found):
            bo = result.broker_order
            status = self._map(bo.status)
            filled_known = ZERO  # fills are applied by on_fill, never copied from a status
            updated = order.with_update(
                status=status,
                broker_order_id=bo.broker_order_id,
                updated_at=now,
                filled_quantity=filled_known,
            )
        elif isinstance(result, _Rejected):
            check_transition(cid, order.status, S.REJECTED)
            updated = order.with_update(
                status=S.REJECTED,
                reject_reason=f"{result.code}: {result.reason}"[:300],
                updated_at=now,
            )
            self.wa.fail(intent, result.reason, order=updated)
            if self.compliance is not None:
                try:
                    self.compliance.on_reject(order.request, result.reason)
                except Exception as exc:  # learning from a reject must never break order handling
                    self.alert(
                        AlertLevel.WARNING,
                        "oms.compliance_error",
                        f"on_reject: {type(exc).__name__}",
                    )
            if result.code in ("REJECTED", "UNREACHABLE", "BLOCKED", "AUTH", "NOT_SUPPORTED"):
                self.alert(
                    AlertLevel.WARNING,
                    "oms.order_rejected",
                    f"{cid}: {result.reason}",
                    reject_code=result.code,
                )
            return updated
        else:
            check_transition(cid, order.status, S.UNKNOWN)
            updated = order.with_update(status=S.UNKNOWN, updated_at=now)
            self.wa.mark_unknown(intent, result.reason, order=updated)  # intent stays unresolved
            self.alert(
                AlertLevel.CRITICAL,
                "oms.order_unknown",
                f"{cid}: outcome unknown, will query the broker",
                reason=result.reason,
            )
            return updated
        check_transition(cid, order.status, updated.status)
        self.wa.complete(
            intent,
            {"status": updated.status.value, "broker_order_id": updated.broker_order_id},
            order=updated,
        )
        return updated

    @staticmethod
    def _map(status: OrderStatus) -> OrderStatus:
        """Broker-reported status -> ours.  FILLED/PARTIAL become ACKNOWLEDGED until the fills
        themselves arrive: a status never creates quantity."""
        if status in (S.FILLED, S.PARTIALLY_FILLED, S.SUBMITTING, S.ACKNOWLEDGED):
            return S.ACKNOWLEDGED
        return status

    # ------------------------------------------------------------------ resolving unknown outcomes
    async def resolve_unknown_orders(self) -> int:
        """Resolve every UNKNOWN order by asking the broker.  Returns how many were resolved."""
        resolved = 0
        with self.journal.transaction() as tx:
            unknown = tx.orders_with_status([S.UNKNOWN])
        for order in unknown:
            meta = self.store.meta(order.client_order_id)
            if meta is None:
                continue
            async with self.locks.hold(meta.adapter, order.instrument.key):
                if await self._resolve_one(meta.adapter, order):
                    resolved += 1
        return resolved

    async def _resolve_one(self, adapter: str, order: Order) -> bool:
        handle = self.handle(adapter)
        outcome = await self._query_until_known(handle, order.client_order_id)
        intent = self._open_intent(order.client_order_id)
        now = self.clock.now()
        if isinstance(outcome, _Found):
            status = self._map(outcome.broker_order.status)
            updated = order.with_update(
                status=status, broker_order_id=outcome.broker_order.broker_order_id, updated_at=now
            )
            check_transition(order.client_order_id, order.status, status)
            if intent:
                self.wa.complete(
                    intent, {"resolved": "found", "status": status.value}, order=updated
                )
            else:
                self.store.save_order(updated)
            self._index(adapter, updated)
            await self.catch_up_fills(
                adapter,
                since=order.created_at - self.config.fill_recovery_overlap,
                held_key=order.instrument.key,
            )
            return True
        if isinstance(outcome, _Rejected) and outcome.code == "ABSENT":
            # It never reached the broker.  Do not resend after a crash: the approval is stale.
            updated = order.with_update(
                status=S.REJECTED,
                reject_reason="never reached the broker (confirmed absent); not resent",
                updated_at=now,
            )
            if intent:
                self.wa.fail(intent, "confirmed absent at the broker", order=updated)
            else:
                self.store.save_order(updated)
            return True
        return False  # still unknown: try again next cycle

    def _open_intent(self, cid: str) -> Intent | None:
        for ev in self.wa.unresolved(EventType.ORDER_SUBMIT):
            if ev.entity_id == cid and ev.intent_id:
                return Intent(ev.intent_id, ev)
        return None

    # ------------------------------------------------------------------ fills
    async def catch_up_fills(
        self, adapter: str, *, since: datetime, held_key: str | None = None
    ) -> int:
        """Recover executions from the broker's history (also used after a reconnect)."""
        fn = getattr(self.handle(adapter).adapter, "executions_since", None)
        if fn is None:
            return 0
        try:
            fills = await self.handle(adapter).call(lambda: fn(since), op="executions_since")
        except (AdapterError, AdapterBlockedError):
            return 0
        applied = 0
        for fill in sorted(fills, key=lambda f: f.exchange_ts):
            if fill.instrument_key == held_key:  # the caller already holds this instrument's lock
                done = await self._on_fill_core(adapter, fill)
            else:
                done = await self.on_fill(adapter, fill)
            if done:
                applied += 1
        return applied

    async def on_fill(self, adapter: str, fill: Fill) -> bool:
        """Ingest one execution.  Idempotent: a fill id seen before changes nothing."""
        async with self.locks.hold(adapter, fill.instrument_key):
            return await self._on_fill_core(adapter, fill)

    async def _on_fill_core(self, adapter: str, fill: Fill) -> bool:
        """``on_fill`` for a caller that already holds the instrument's lock."""
        if self.store.has_fill(fill.broker, fill.fill_id):
            return False  # seen before: nothing changes (checked first so it never raises an alert)
        cid = self.resolve_cid(adapter, fill)
        if cid is None:
            self.journal.append(
                NewEvent(
                    event_type=EventType.RECONCILIATION,
                    entity_type="fill",
                    entity_id=fill.fill_id,
                    payload={"unattributed_fill": fill.model_dump(mode="json"), "adapter": adapter},
                )
            )
            return False
        meta = self.store.meta(cid)
        if meta is None:
            return False
        key = fill.instrument_key
        order = self.get_order(cid)
        if order is None:
            return False
        qty = order.request.quantity
        new_filled = order.filled_quantity + fill.quantity
        if new_filled > qty:
            self.alert(
                AlertLevel.CRITICAL,
                "oms.overfill",
                f"{cid} filled {new_filled} of {qty}: possible duplicate fill",
                fill_id=fill.fill_id,
            )
            self.risk.reconciliation.flag(adapter, f"overfill on {cid}")
        prior_notional = order.filled_quantity * (order.avg_fill_price or ZERO)
        new_filled_capped = min(new_filled, qty)
        avg = (prior_notional + fill.quantity * fill.price) / new_filled
        if order.status.is_terminal:
            status = (
                order.status
            )  # a late fill on a cancelled order: truth for the position, status stays
        else:
            status = S.FILLED if new_filled_capped >= qty else S.PARTIALLY_FILLED
            check_transition(cid, order.status, status)
        updated = order.with_update(
            status=status,
            filled_quantity=new_filled_capped,
            avg_fill_price=avg,
            updated_at=self.clock.now(),
        )
        spec = self.spec_for(key)
        product = order.request.product.value
        outcome = self.store.record_fill(
            adapter,
            fill,
            updated,
            strategy_id=meta.strategy_id,
            product=product,
            multiplier=spec.multiplier if spec else Decimal(1),
            now=self.clock.now(),
            expected_price=meta.expected_price,
            price_divisor=spec.price_divisor if spec else Decimal(1),
            fee=self._fee_in_instrument_currency(fill, spec),
            entry_cid=meta.parent_id or cid,
        )
        if not outcome.applied:
            return False
        self._extremes.pop((adapter, key), None)  # the fill moved them; reload on the next quote
        self._flat.discard((adapter, key))
        if self.settlement is not None and spec is not None:
            self.settlement.on_fill(adapter, fill, order.request, spec)
        self._index(adapter, updated)
        self.faults.hit("after_fill_recorded")
        if meta.parent_id:
            self.derive_parent(meta.parent_id)
        await self.protection.on_position_change(adapter, key, meta, outcome)
        if outcome.trade is not None:  # flat again (or flipped): the whole round trip
            self._record_trade(adapter, meta, fill, outcome.trade)
        if self.fill_notify is not None:  # G-18: non-blocking push notification
            self._fire_fill_notify(adapter, fill, updated, meta)
        self.beat()
        return True

    def _fire_fill_notify(self, adapter: str, fill: Fill, order: Order, meta: OrderMeta) -> None:
        """Schedule a fill-notification delivery without blocking the order path."""
        hook = self.fill_notify
        if hook is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._deliver_fill_notify(hook, adapter, fill, order, meta))
        self._notify_tasks.add(
            task
        )  # a strong reference: an unreferenced task can be collected mid-flight
        task.add_done_callback(self._notify_tasks.discard)

    async def _deliver_fill_notify(
        self,
        hook: Callable[..., Awaitable[None]],
        adapter: str,
        fill: Fill,
        order: Order,
        meta: OrderMeta,
    ) -> None:
        try:
            await hook(adapter, fill, order, meta)
        except Exception as exc:  # the notification path must never crash the order path
            self.alert(AlertLevel.WARNING, "oms.fill_notify_failed", f"{fill.fill_id}: {exc!r}")

    async def drain_notifications(self) -> None:
        """Wait for scheduled fill notifications (shutdown and tests)."""
        while self._notify_tasks:
            await asyncio.gather(*list(self._notify_tasks), return_exceptions=True)

    def _fee_in_instrument_currency(self, fill: Fill, spec: InstrumentSpec | None) -> Decimal:
        """The fill's commission in the instrument's currency (converted when the broker charged in
        another one; unconvertible fees are left out with an alert rather than guessed)."""
        if fill.fees is None or spec is None:
            return ZERO
        ccy = spec.instrument.currency
        if fill.fees.currency == ccy:
            return fill.fees.amount
        try:
            if self.fx is not None:
                return Decimal(self.fx.convert(fill.fees, ccy).amount)
        except Exception as exc:
            self.alert(AlertLevel.WARNING, "oms.fee_unconverted", f"{fill.fill_id}: {exc}")
            return ZERO
        self.alert(
            AlertLevel.WARNING,
            "oms.fee_unconverted",
            f"{fill.fill_id}: fee in {fill.fees.currency}, no FX to {ccy}",
        )
        return ZERO

    def _record_trade(self, adapter: str, meta: OrderMeta, fill: Fill, trade: TradeTotals) -> None:
        """A completed round trip for the learning loop and the breakers (SPEC §7.1, §8.3).

        Every partial exit is part of it; costs are every commission paid for it; the signal and
        order times, parameters hash and AI verdict come from the order that opened it.  Skipped
        (with an alert) if the P&L cannot be expressed in the base currency."""
        spec = self.spec_for(fill.instrument_key)
        if spec is None:
            return
        ccy = spec.instrument.currency
        try:
            net = Money(amount=trade.gross_pnl - trade.fees, currency=ccy)
            base = (
                net
                if ccy == self.base_currency
                else (self.fx.convert(net, self.base_currency) if self.fx else None)
            )
            if base is None:
                self.alert(
                    AlertLevel.WARNING,
                    "oms.trade_not_recorded",
                    f"no FX to express the P&L of {fill.instrument_key} in {self.base_currency}",
                )
                return

            def to_base(m: Money) -> Money:
                return m if ccy == self.base_currency else self.fx.convert(m, self.base_currency)

            costs_base = to_base(Money(amount=trade.fees, currency=ccy))
            entry_meta = self.store.meta(trade.entry_cid) if trade.entry_cid else None
            entry_order = self.get_order(trade.entry_cid) if trade.entry_cid else None
            info = dict(entry_meta.attribution or {}) if entry_meta else {}
            now = self.clock.now()
            opened = trade.opened_at
            order_ts = min(entry_order.request.created_at, opened) if entry_order else opened
            signal_ts = _parse_ts(info.get("signal_ts"), default=order_ts)
            signal_ts = min(signal_ts, order_ts)
            long_ = fill.side is Side.SELL  # the closing fill sells a long
            per_unit = spec.multiplier / spec.price_divisor
            slippage = None
            if trade.expected_entry_price is not None:
                adverse = (trade.entry_price - trade.expected_entry_price) * (1 if long_ else -1)
                slippage = to_base(Money(amount=adverse * trade.quantity * per_unit, currency=ccy))
            mae = (
                (trade.entry_price - trade.min_price)
                if long_
                else (trade.max_price - trade.entry_price)
            )
            mfe = (
                (trade.max_price - trade.entry_price)
                if long_
                else (trade.entry_price - trade.min_price)
            )
            record = TradeRecord(
                account_id=meta.adapter,
                basket_id=entry_order.request.basket_id if entry_order else None,
                strategy_id=meta.strategy_id if not entry_meta else entry_meta.strategy_id,
                strategy_version=(
                    entry_order.request.strategy_version if entry_order else "unknown"
                ),
                parameters_hash=info.get("parameters_hash"),
                instrument_key=fill.instrument_key,
                market=spec.instrument.exchange,
                regime_label=self._regime_label(spec.instrument.exchange, opened),
                side=Side.BUY if long_ else Side.SELL,
                quantity=trade.quantity,
                signal_ts=signal_ts,
                order_ts=order_ts,
                entry_fill_ts=opened,
                closed_at=max(now, opened),
                expected_entry_price=trade.expected_entry_price,
                actual_entry_price=trade.entry_price,
                exit_price=trade.exit_price,
                slippage=slippage,
                costs=costs_base,
                mae=max(mae, ZERO),
                mfe=max(mfe, ZERO),
                holding_seconds=max(0, int((now - opened).total_seconds())),
                ai_verdict=info.get("ai_verdict"),
                ai_thesis=info.get("ai_thesis"),
                exit_reason=meta.kind,
                pnl_instrument=net,
                pnl_base=base,
            )
            self.journal.record_trade(record)
        except Exception as exc:  # recording a trade must never break fill handling
            self.alert(
                AlertLevel.WARNING, "oms.trade_not_recorded", f"{fill.instrument_key}: {exc}"
            )
            return
        self._feed_breakers(record, spec)

    def _feed_breakers(self, record: TradeRecord, spec: InstrumentSpec) -> None:
        """Consecutive losses pause a strategy for the day (SPEC §8.3): the Risk Engine counts every
        closed round trip.  A failure to count is an alert, never a lost fill."""
        try:
            exchange = spec.instrument.exchange
            pack = self.registry.pack_for_exchange(exchange) if self.registry else None
            day = (
                pack.local_date(exchange, record.closed_at)
                if isinstance(pack, DataDrivenRulePack)
                else record.closed_at.date()
            )
            if self.risk.engine.record_trade_closed(
                record.strategy_id, record.pnl_base, record.closed_at, day
            ):
                self.alert(
                    AlertLevel.WARNING,
                    "oms.strategy_paused",
                    f"{record.strategy_id} paused for the day after consecutive losses",
                )
        except Exception as exc:
            self.alert(
                AlertLevel.CRITICAL,
                "oms.breaker_not_fed",
                f"{record.strategy_id}: the consecutive-loss breaker missed a trade ({exc})",
            )

    def _regime_label(self, exchange: str, when: datetime) -> str | None:
        if self.regime is None:
            return None
        try:
            return self.regime(exchange, when)
        except Exception:  # a missing label never blocks recording a trade
            return None

    # ------------------------------------------------------------------ cancel / exit
    async def cancel(self, client_order_id: str) -> Order:
        meta = self.store.meta(client_order_id)
        if meta is None:
            raise OrderRejectedError(f"unknown order {client_order_id}", "NOT_FOUND")
        async with self.locks.hold(meta.adapter, meta.instrument_key):
            return await self._cancel_locked(client_order_id)

    async def _cancel_locked(self, client_order_id: str) -> Order:
        """``cancel`` for a caller that already holds the instrument's lock."""
        order = self.get_order(client_order_id)
        meta = self.store.meta(client_order_id)
        if order is None or meta is None:
            raise OrderRejectedError(f"unknown order {client_order_id}", "NOT_FOUND")
        if meta.kind == "parent":
            for kid in self.store.children(client_order_id):
                if kid.status in (*_WORKING, S.SUBMITTING, S.UNKNOWN):
                    await self._cancel_locked(kid.client_order_id)
            return self.derive_parent(client_order_id)
        if order.status.is_terminal:
            return order
        handle = self.handle(meta.adapter)
        if not order.broker_order_id:
            await self._resolve_one(meta.adapter, order)
            order = self.get_order(client_order_id) or order
        if order.broker_order_id and not order.status.is_terminal:
            try:
                await handle.call(
                    lambda: handle.adapter.cancel_order(order.broker_order_id or ""),
                    op="cancel_order",
                )
            except OrderRejectedError:
                pass  # already gone: the status check below settles it
            except (TransientError, AmbiguousError, AdapterBlockedError):
                raise
        bo = await self._status_of(handle, client_order_id)
        current = self.get_order(client_order_id) or order
        if (
            bo is not None
            and bo.status.is_terminal
            and not current.status.is_terminal
            and bo.status is not S.FILLED
        ):
            check_transition(client_order_id, current.status, bo.status)
            current = current.with_update(status=bo.status, updated_at=self.clock.now())
            self.store.save_order(current)
        if meta.parent_id:
            self.derive_parent(meta.parent_id)
        return current

    async def _status_of(self, handle: AdapterHandle, cid: str) -> BrokerOrder | None:
        try:
            return await handle.call(lambda: handle.adapter.order_status(cid), op="order_status")
        except (AdapterError, AdapterBlockedError):
            return None

    async def exit_position(
        self,
        adapter: str,
        instrument_key: str,
        *,
        reason: str,
        fraction: Decimal = Decimal(1),
        order_type: OrderType = OrderType.MARKET,
        limit_price: Decimal | None = None,
    ) -> Order | None:
        """Close (part of) a position through the Risk Engine's exit approval."""
        if self.exit_gateway is None:
            self.alert(
                AlertLevel.CRITICAL,
                "oms.no_exit_gateway",
                f"cannot exit {instrument_key}: no exit gateway configured",
            )
            return None
        pos = self.store.position(adapter, instrument_key)
        spec = self.spec_for(instrument_key)
        if pos is None or pos.quantity == 0 or spec is None:
            return None
        qty = abs(pos.quantity) * fraction
        step = spec.quantity_step
        qty = (qty // step) * step
        if qty <= 0:
            return None
        request = OrderRequest(
            client_order_id=new_client_order_id(self.journal.mode),
            mode=self.journal.mode,
            instrument=spec.instrument,
            side=Side.SELL if pos.quantity > 0 else Side.BUY,
            order_type=order_type,
            quantity=qty,
            limit_price=limit_price,
            time_in_force=TimeInForce.DAY,
            product=ProductType(pos.product),
            reduce_only=True,
            strategy_id=pos.strategy_id,
            strategy_version="exit",
            account_id=adapter,
            created_at=self.clock.now(),
        )
        approved = await self.exit_gateway.approve_exit(request, adapter)
        if approved is None:
            self.alert(
                AlertLevel.CRITICAL,
                "oms.exit_refused",
                f"the Risk Engine refused the exit of {instrument_key} ({reason})",
            )
            return None
        self.journal.append(
            NewEvent(
                event_type=EventType.SYSTEM,
                entity_type="exit",
                entity_id=request.client_order_id,
                payload={"reason": reason, "instrument": instrument_key, "quantity": str(qty)},
            )
        )
        return await self.submit(approved, adapter=adapter)

    async def on_quote(self, adapter: str, quote: Quote) -> None:
        self.quotes[quote.instrument_key] = quote
        self._note_extremes(adapter, quote)
        await self.protection.on_quote(adapter, quote)

    def forget_extremes(self) -> None:
        self._extremes.clear()
        self._flat.clear()

    def _note_extremes(self, adapter: str, quote: Quote) -> None:
        """Track the high and low since a position opened (MAE/MFE, SPEC §7.1); the journal is
        written only when a quote goes beyond them."""
        price = quote.reference_price
        if price is None:
            return
        key = (adapter, quote.instrument_key)
        if key in self._flat:
            return
        known = self._extremes.get(key)
        if known is None:
            pos = self.store.position(adapter, quote.instrument_key)
            if pos is None or pos.quantity == 0:
                self._flat.add(key)
                return
            known = self.store.extremes(adapter, quote.instrument_key)
        high, low = known
        if high is not None and low is not None and low <= price <= high:
            self._extremes[key] = known
            return
        try:
            self.store.note_price(adapter, quote.instrument_key, price)
        except Exception as exc:  # statistics only: never in the way of protection
            self.alert(
                AlertLevel.WARNING, "oms.extremes_not_saved", f"{quote.instrument_key}: {exc}"
            )
            return
        self._extremes[key] = (
            price if high is None else max(high, price),
            price if low is None else min(low, price),
        )

    # ------------------------------------------------------------ chase (limit-first execution)
    async def chase_working_orders(self) -> int:
        """Re-price stale working entry limits via a fresh approval (never by editing the price)."""
        if self.repricer is None or self.config.chase_max_attempts == 0:
            return 0
        now, moved = self.clock.now(), 0
        for kind in ("entry", "child"):
            for meta, order in self.store.orders_of_kind(kind):
                if order.status not in _WORKING or order.request.order_type is not OrderType.LIMIT:
                    continue
                if now - order.updated_at < self.config.chase_after:
                    continue
                n = self._chase_attempts.get(order.client_order_id, 0)
                if n >= self.config.chase_max_attempts:
                    continue
                self._chase_attempts[order.client_order_id] = n + 1
                replacement = await self.repricer.reprice(order, meta.adapter)
                if replacement is None:
                    continue
                await self.cancel(order.client_order_id)
                self._chase_attempts[replacement.request.client_order_id] = n + 1
                await self.submit(replacement, adapter=meta.adapter)
                moved += 1
        return moved

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> Any:
        from bot.oms.recovery import startup_recovery  # noqa: PLC0415

        return await startup_recovery(self)

    def positions(self, adapter: str | None = None) -> list[Any]:
        return self.store.positions(adapter)


def _parse_ts(value: str | None, *, default: datetime) -> datetime:
    if not value:
        return default
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return default
    return parsed if parsed.tzinfo is not None else default

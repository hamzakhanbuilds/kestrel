"""Kill switch (SPEC §8.4).

* **Freeze**: cancel every open order on every adapter and block new orders.
* **Flatten**: freeze, then close every position at market - respecting market rules (a market
  order that the session does not accept falls back to a marketable limit at the band edge) and
  freeze-quantity slicing (done by the OMS from ``ApprovedOrder.requires_slicing``).

Properties: idempotent (triggering twice is safe); the new state is persisted *before* any side
effect, so a crash mid-way still leaves trading blocked after restart; adapters are handled
concurrently inside a time budget (5 s); re-arming requires 2FA.  Dashboard, CLI, Telegram and the
local hotkey (Task 4) all call :meth:`KillSwitchController.freeze` / :meth:`flatten`.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Any, Protocol

from bot.core.clock import Clock
from bot.core.enums import Mode, OrderType, ProductType, Side
from bot.core.ids import new_client_order_id
from bot.core.instruments import InstrumentSpec
from bot.core.market import Quote
from bot.core.orders import OrderRequest
from bot.markets.types import MarketState
from bot.risk.alerts import Alert, AlertLevel, AlertSink
from bot.risk.context import FlattenContext
from bot.risk.decision import Decision
from bot.risk.state import StateStore
from bot.risk.switch_state import KillSwitchState
from bot.risk.tokens import ApprovedOrder
from bot.risk.twofactor import ReArmAuthorizer

__all__ = [
    "AccountOutcome",
    "FlattenEvaluator",
    "FlattenTarget",
    "KillSwitchController",
    "KillSwitchOMS",
    "KillSwitchReport",
    "KillSwitchStateHolder",
    "ScopeReport",
]


@dataclass(frozen=True)
class FlattenTarget:
    adapter: str
    spec: InstrumentSpec
    position_quantity: Decimal  # signed
    product: ProductType
    market: MarketState
    quote: Quote | None = None


class KillSwitchOMS(Protocol):
    """What the kill switch needs from the OMS/adapters (implemented in Task 3)."""

    def adapters(self) -> Sequence[str]: ...

    async def cancel_all_orders(self, adapter: str) -> int: ...

    async def flatten_targets(self, adapter: str) -> list[FlattenTarget]: ...

    async def submit(self, approved: ApprovedOrder, adapter: str) -> None: ...


class FlattenEvaluator(Protocol):
    def evaluate_flatten(self, request: OrderRequest, context: FlattenContext) -> Decision: ...

    def marketable_limit(
        self, spec: InstrumentSpec, market: MarketState, side: Side, quote: Quote | None
    ) -> Decimal | None: ...


class KillSwitchStateHolder:
    """Persisted kill-switch state, shared by the controller (writer) and the engine (reader)."""

    _KEY = "kill_switch"

    def __init__(self, store: StateStore) -> None:
        self._store = store
        loaded = store.load(self._KEY) or {}
        if (
            loaded and "state" not in loaded
        ):  # a stored record that lost its state is corruption: never read it as "armed"
            raise ValueError(
                "the stored kill-switch record has no state; refusing to assume it is armed"
            )
        self._state = KillSwitchState(loaded.get("state", KillSwitchState.ARMED.value))
        self._history: list[dict[str, Any]] = list(loaded.get("history", []))[-50:]
        # one hold per account frozen or flattened on its own (or with its broker): account -> state
        self._holds: dict[str, KillSwitchState] = {
            account: KillSwitchState(value) for account, value in loaded.get("accounts", {}).items()
        }

    def _persist(
        self,
        state: KillSwitchState,
        history: list[dict[str, Any]],
        holds: dict[str, KillSwitchState],
    ) -> None:
        self._store.save(
            self._KEY,
            {
                "state": state.value,
                "history": history,
                "accounts": {a: s.value for a, s in sorted(holds.items())},
            },
        )

    @property
    def state(self) -> KillSwitchState:
        return self._state

    def account_state(self, account: str) -> KillSwitchState:
        return self._holds.get(account, KillSwitchState.ARMED)

    @property
    def holds(self) -> dict[str, KillSwitchState]:
        return dict(self._holds)

    def set(self, state: KillSwitchState, *, reason: str, source: str, at: str) -> None:
        """Persist first; only then does the new state take effect."""
        history = [
            *self._history,
            {"state": state.value, "reason": reason, "source": source, "at": at},
        ][-50:]
        self._persist(state, history, self._holds)
        self._state, self._history = state, history

    def set_account(
        self, account: str, state: KillSwitchState, *, reason: str, source: str, at: str
    ) -> None:
        """Persist first; only then does the account's new state take effect."""
        holds = dict(self._holds)
        if state is KillSwitchState.ARMED:
            holds.pop(account, None)
        else:
            holds[account] = state
        entry = {
            "state": state.value,
            "account": account,
            "reason": reason,
            "source": source,
            "at": at,
        }
        history = [*self._history, entry][-50:]
        self._persist(self._state, history, holds)
        self._holds, self._history = holds, history

    @property
    def history(self) -> list[dict[str, Any]]:
        return list(self._history)


@dataclass
class KillSwitchReport:
    action: str
    state: KillSwitchState
    elapsed_ms: int
    cancelled: dict[str, int] = field(default_factory=dict)
    submitted: list[str] = field(default_factory=list)  # client order ids of flatten orders
    pending: list[str] = field(default_factory=list)  # positions not closable right now
    errors: dict[str, str] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return not self.pending and not self.errors


@dataclass
class AccountOutcome:
    """What one account's freeze or flatten came to, in the words the dashboard shows."""

    account: str
    status: str = "done"  # done | partial | failed
    cancelled: int = 0
    submitted: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    elapsed_ms: int = 0


@dataclass
class ScopeReport:
    """A freeze or flatten of one account, one broker or everything: one row per account."""

    action: str  # freeze | flatten
    scope: str  # "account:main", "broker:zerodha" or "all"
    accounts: dict[str, AccountOutcome] = field(default_factory=dict)
    elapsed_ms: int = 0

    @property
    def complete(self) -> bool:
        return all(o.status == "done" for o in self.accounts.values())

    def within(self, budget: timedelta) -> bool:
        return self.elapsed_ms <= budget.total_seconds() * 1000


def _rejected_for_order_type(decision: Decision) -> bool:
    """True if a flatten order failed only because the session does not accept its type."""
    rules = decision.check("market_rules")
    return rules is not None and "ORDER_TYPE_NOT_ALLOWED_IN_SESSION" in rules.details.get(
        "codes", ""
    )


class KillSwitchController:
    def __init__(
        self,
        *,
        holder: KillSwitchStateHolder,
        evaluator: FlattenEvaluator,
        oms: KillSwitchOMS,
        alerts: AlertSink,
        mode: Mode,
        clock: Clock,
        budget: timedelta = timedelta(seconds=5),
        client_order_id_factory: Callable[[Mode], str] = new_client_order_id,
        broker_of: Callable[[str], str] | None = None,
    ) -> None:
        self._broker_of = broker_of or (lambda account: account)
        self._account_locks: dict[str, asyncio.Lock] = {}
        self._holder = holder
        self._evaluator = evaluator
        self._oms = oms
        self._alerts = alerts
        self._mode = mode
        self._clock = clock
        self._budget = budget
        self._new_cid = client_order_id_factory
        self._lock = asyncio.Lock()
        # asyncio timeouts are seconds; a time budget is not money, so this is outside bug #1.
        self._timeout_s = budget.total_seconds()

    @property
    def state(self) -> KillSwitchState:
        return self._holder.state

    def _set(self, state: KillSwitchState, reason: str, source: str) -> None:
        self._holder.set(state, reason=reason, source=source, at=self._clock.now().isoformat())

    def _alert(self, level: AlertLevel, code: str, message: str, **details: Any) -> None:
        self._alerts.emit(Alert(level, code, message, self._clock.now(), details))

    # ------------------------------------------------------------------ freeze
    async def freeze(self, reason: str, source: str) -> KillSwitchReport:
        async with self._lock:
            started = time.monotonic_ns()
            if self.state is KillSwitchState.ARMED:
                self._set(KillSwitchState.FREEZING, reason, source)
            report = KillSwitchReport("freeze", self.state, 0)
            await self._cancel_everywhere(report)
            if self.state in (KillSwitchState.ARMED, KillSwitchState.FREEZING):
                self._set(KillSwitchState.FROZEN, reason, source)
            report.state = self.state
            report.elapsed_ms = (time.monotonic_ns() - started) // 1_000_000
            self._alert(
                AlertLevel.CRITICAL,
                "kill_switch.freeze",
                f"kill switch FREEZE by {source}: {reason}",
                errors=report.errors,
            )
            return report

    async def _cancel_everywhere(self, report: KillSwitchReport) -> None:
        """Cancel on every account at once.  Each account has its own time budget, so a broker that
        does not answer is reported by name and never stops the others."""
        adapters = list(self._oms.adapters())

        async def cancel(adapter: str) -> None:
            try:
                report.cancelled[adapter] = await asyncio.wait_for(
                    self._oms.cancel_all_orders(adapter), timeout=self._timeout_s
                )
            except TimeoutError:
                late = f"cancellation exceeded the {self._budget} budget"
                report.errors[f"cancel:{adapter}"] = late
                report.errors.setdefault(
                    "cancel", late
                )  # the overall report says the budget was missed
            except Exception as exc:
                report.errors[f"cancel:{adapter}"] = f"{type(exc).__name__}: {exc}"

        await asyncio.gather(*(cancel(a) for a in adapters))

    # ------------------------------------------------------------------ flatten
    async def flatten(self, reason: str, source: str) -> KillSwitchReport:
        async with self._lock:
            started = time.monotonic_ns()
            self._set(KillSwitchState.FLATTENING, reason, source)
            report = KillSwitchReport("flatten", self.state, 0)
            try:
                await asyncio.wait_for(self._flatten_all(report), timeout=self._timeout_s)
            except TimeoutError:
                report.errors["flatten"] = f"flatten exceeded the {self._budget} budget"
            final = (
                KillSwitchState.FLATTENED if report.complete else KillSwitchState.FLATTEN_INCOMPLETE
            )
            self._set(final, reason, source)
            report.state = final
            report.elapsed_ms = (time.monotonic_ns() - started) // 1_000_000
            level = AlertLevel.CRITICAL
            self._alert(
                level,
                "kill_switch.flatten",
                f"kill switch FLATTEN by {source}: {final.value}",
                pending=report.pending,
                errors=report.errors,
            )
            return report

    async def _flatten_all(self, report: KillSwitchReport) -> None:
        await self._cancel_everywhere(report)

        async def flatten_adapter(adapter: str) -> None:
            async with self._account_lock(adapter):  # waits only for a flatten of this same account
                try:
                    targets = await self._oms.flatten_targets(adapter)
                except Exception as exc:
                    report.errors[f"positions:{adapter}"] = f"{type(exc).__name__}: {exc}"
                    return
                for target in targets:
                    if target.position_quantity == 0:
                        continue
                    await self._flatten_one(target, report)

        async def guarded(adapter: str) -> None:
            try:
                await asyncio.wait_for(flatten_adapter(adapter), timeout=self._timeout_s)
            except TimeoutError:
                report.errors[f"flatten:{adapter}"] = f"flatten exceeded the {self._budget} budget"

        await asyncio.gather(*(guarded(a) for a in self._oms.adapters()))

    def _flatten_request(
        self, target: FlattenTarget, order_type: OrderType, limit: Decimal | None
    ) -> OrderRequest:
        side = Side.SELL if target.position_quantity > 0 else Side.BUY
        return OrderRequest(
            client_order_id=self._new_cid(self._mode),
            mode=self._mode,
            instrument=target.spec.instrument,
            side=side,
            order_type=order_type,
            quantity=abs(target.position_quantity),
            account_id=target.adapter,
            limit_price=limit,
            product=target.product,
            reduce_only=True,
            strategy_id="kill_switch",
            strategy_version="1",
            created_at=self._clock.now(),
        )

    async def _flatten_one(self, target: FlattenTarget, report: KillSwitchReport) -> None:
        context = FlattenContext(
            now=self._clock.now(),
            mode=self._mode,
            adapter=target.adapter,
            spec=target.spec,
            market=target.market,
            position_quantity=target.position_quantity,
            quote=target.quote,
        )
        label = f"{target.adapter}:{target.spec.key}"
        try:
            decision = self._evaluator.evaluate_flatten(
                self._flatten_request(target, OrderType.MARKET, None), context
            )
            if not decision.approved and _rejected_for_order_type(decision):
                side = Side.SELL if target.position_quantity > 0 else Side.BUY
                limit = self._evaluator.marketable_limit(
                    target.spec, target.market, side, target.quote
                )
                if limit is not None:
                    decision = self._evaluator.evaluate_flatten(
                        self._flatten_request(target, OrderType.LIMIT, limit), context
                    )
            approved = decision.approved_order
            if not decision.approved or approved is None:
                report.pending.append(f"{label} ({decision.reason})")
                return
            await self._oms.submit(approved, target.adapter)
            report.submitted.append(approved.request.client_order_id)
        except Exception as exc:
            report.errors[label] = f"{type(exc).__name__}: {exc}"

    # ------------------------------------------------------- account, broker and global scopes
    def _account_lock(self, account: str) -> asyncio.Lock:
        return self._account_locks.setdefault(account, asyncio.Lock())

    def resolve_scope(self, kind: str, target: str | None = None) -> list[str]:
        """The accounts a scope covers: ``account``, ``broker`` (all accounts at one) or ``all``."""
        accounts = list(self._oms.adapters())
        if kind == "all":
            return accounts
        if kind == "account":
            if target not in accounts:
                raise ValueError(f"unknown account {target!r}")
            return [str(target)]
        if kind == "broker":
            found = [a for a in accounts if self._broker_of(a) == target]
            if not found:
                raise ValueError(f"no account is connected at {target!r}")
            return found
        raise ValueError(f"unknown scope {kind!r}")

    @staticmethod
    def _label(kind: str, target: str | None) -> str:
        return "all" if kind == "all" else f"{kind}:{target}"

    def _hold(self, account: str, state: KillSwitchState, reason: str, source: str) -> None:
        self._holder.set_account(
            account, state, reason=reason, source=source, at=self._clock.now().isoformat()
        )

    async def freeze_scope(
        self, kind: str, target: str | None, reason: str, source: str
    ) -> ScopeReport:
        """Freeze one account, every account at one broker, or everything.  Each account runs on its
        own, in parallel, inside its own time budget, so a slow broker never delays another."""
        accounts = self.resolve_scope(kind, target)
        started = time.monotonic_ns()
        report = ScopeReport("freeze", self._label(kind, target))
        if kind == "all":
            whole = await self.freeze(reason, source)
            for account in accounts:
                outcome = AccountOutcome(account, cancelled=whole.cancelled.get(account, 0))
                problem = whole.errors.get(f"cancel:{account}")
                if problem:
                    outcome.status, outcome.reasons = "failed", [problem]
                report.accounts[account] = outcome
        else:
            for account in accounts:  # every hold is written before any order is touched
                self._hold(account, KillSwitchState.FROZEN, reason, source)
            await asyncio.gather(*(self._freeze_account(a, report) for a in accounts))
        report.elapsed_ms = (time.monotonic_ns() - started) // 1_000_000
        self._alert(
            AlertLevel.CRITICAL,
            "kill_switch.freeze_scope",
            f"FREEZE {report.scope} by {source}: " + self._summary(report),
            scope=report.scope,
        )
        return report

    async def _freeze_account(self, account: str, report: ScopeReport) -> None:
        began = time.monotonic_ns()
        outcome = AccountOutcome(account)
        report.accounts[account] = outcome
        try:
            outcome.cancelled = await asyncio.wait_for(
                self._oms.cancel_all_orders(account), timeout=self._timeout_s
            )
        except TimeoutError:
            outcome.status = "failed"
            outcome.reasons = [f"cancelling exceeded the {self._budget} budget"]
        except Exception as exc:
            outcome.status, outcome.reasons = "failed", [f"{type(exc).__name__}: {exc}"]
        outcome.elapsed_ms = (time.monotonic_ns() - began) // 1_000_000

    async def flatten_scope(
        self, kind: str, target: str | None, reason: str, source: str
    ) -> ScopeReport:
        """Close every position at one account, one broker or everywhere (as ``freeze_scope``)."""
        accounts = self.resolve_scope(kind, target)
        started = time.monotonic_ns()
        report = ScopeReport("flatten", self._label(kind, target))
        if kind == "all":
            whole = await self.flatten(reason, source)
            for account in accounts:
                outcome = AccountOutcome(account, submitted=list(whole.submitted))
                outcome.pending = [p for p in whole.pending if p.startswith(f"{account}:")]
                outcome.reasons = [
                    v
                    for k, v in whole.errors.items()
                    if k.endswith(f":{account}") or k.startswith(f"{account}:")
                ]
                if "flatten" in whole.errors:
                    outcome.reasons.append(whole.errors["flatten"])
                outcome.status = "partial" if (outcome.pending or outcome.reasons) else "done"
                report.accounts[account] = outcome
        else:
            for account in accounts:
                self._hold(account, KillSwitchState.FLATTENING, reason, source)
            await asyncio.gather(
                *(self._flatten_account(a, reason, source, report) for a in accounts)
            )
        report.elapsed_ms = (time.monotonic_ns() - started) // 1_000_000
        self._alert(
            AlertLevel.CRITICAL,
            "kill_switch.flatten_scope",
            f"FLATTEN {report.scope} by {source}: " + self._summary(report),
            scope=report.scope,
        )
        return report

    async def _flatten_account(
        self, account: str, reason: str, source: str, report: ScopeReport
    ) -> None:
        began = time.monotonic_ns()
        outcome = AccountOutcome(account)
        report.accounts[account] = outcome
        inner = KillSwitchReport("flatten", self.state, 0)

        async def work() -> None:
            async with self._account_lock(account):
                try:
                    outcome.cancelled = await self._oms.cancel_all_orders(account)
                except Exception as exc:
                    inner.errors[f"cancel:{account}"] = f"{type(exc).__name__}: {exc}"
                try:
                    targets = await self._oms.flatten_targets(account)
                except Exception as exc:
                    inner.errors[f"positions:{account}"] = f"{type(exc).__name__}: {exc}"
                    return
                for target in targets:
                    if target.position_quantity != 0:
                        await self._flatten_one(target, inner)

        try:
            await asyncio.wait_for(work(), timeout=self._timeout_s)
        except TimeoutError:
            inner.errors["flatten"] = f"flatten exceeded the {self._budget} budget"
        outcome.submitted, outcome.pending = inner.submitted, inner.pending
        outcome.reasons = [*inner.errors.values(), *inner.pending]
        outcome.status = "done" if inner.complete else ("partial" if inner.submitted else "failed")
        final = KillSwitchState.FLATTENED if inner.complete else KillSwitchState.FLATTEN_INCOMPLETE
        self._hold(account, final, reason, source)
        outcome.elapsed_ms = (time.monotonic_ns() - began) // 1_000_000

    @staticmethod
    def _summary(report: ScopeReport) -> str:
        parts = []
        for account, o in sorted(report.accounts.items()):
            detail = f" ({'; '.join(o.reasons)})" if o.reasons else ""
            parts.append(f"{account}: {o.status}{detail}")
        return ", ".join(parts)

    def rearm_scope(
        self, kind: str, target: str | None, user: str, code: str, authorizer: ReArmAuthorizer
    ) -> bool:
        """Lift the hold on an account or broker after 2FA; never lifts the global switch."""
        if kind == "all":
            return self.rearm(user, code, authorizer)
        accounts = self.resolve_scope(kind, target)
        if all(self._holder.account_state(a) is KillSwitchState.ARMED for a in accounts):
            return True
        if not authorizer.verify(user, code, self._clock.now()):
            self._alert(
                AlertLevel.CRITICAL,
                "kill_switch.rearm_denied",
                f"re-arm of {self._label(kind, target)} by {user} failed 2FA",
            )
            return False
        for account in accounts:
            self._hold(account, KillSwitchState.ARMED, "re-armed", f"user:{user}")
        self._alert(
            AlertLevel.WARNING,
            "kill_switch.rearmed_scope",
            f"{self._label(kind, target)} re-armed by {user}",
        )
        return True

    # ------------------------------------------------------------------ re-arm
    def rearm(self, user: str, code: str, authorizer: ReArmAuthorizer) -> bool:
        """Back to normal trading after 2FA (the dashboard login happens in Task 4)."""
        if self.state is KillSwitchState.ARMED:
            return True
        if not authorizer.verify(user, code, self._clock.now()):
            self._alert(
                AlertLevel.CRITICAL, "kill_switch.rearm_denied", f"re-arm by {user} failed 2FA"
            )
            return False
        self._set(KillSwitchState.ARMED, "re-armed", f"user:{user}")
        self._alert(AlertLevel.WARNING, "kill_switch.rearmed", f"kill switch re-armed by {user}")
        return True

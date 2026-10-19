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
    "FlattenEvaluator",
    "FlattenTarget",
    "KillSwitchController",
    "KillSwitchOMS",
    "KillSwitchReport",
    "KillSwitchStateHolder",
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

    @property
    def state(self) -> KillSwitchState:
        return self._state

    def set(self, state: KillSwitchState, *, reason: str, source: str, at: str) -> None:
        """Persist first; only then does the new state take effect."""
        history = [
            *self._history,
            {"state": state.value, "reason": reason, "source": source, "at": at},
        ]
        self._store.save(self._KEY, {"state": state.value, "history": history[-50:]})
        self._state = state
        self._history = history[-50:]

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
    ) -> None:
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
        adapters = list(self._oms.adapters())

        async def cancel(adapter: str) -> None:
            try:
                report.cancelled[adapter] = await self._oms.cancel_all_orders(adapter)
            except Exception as exc:
                report.errors[f"cancel:{adapter}"] = f"{type(exc).__name__}: {exc}"

        try:
            await asyncio.wait_for(
                asyncio.gather(*(cancel(a) for a in adapters)),
                timeout=self._timeout_s,
            )
        except TimeoutError:
            report.errors["cancel"] = f"cancellation exceeded the {self._budget} budget"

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
            try:
                targets = await self._oms.flatten_targets(adapter)
            except Exception as exc:
                report.errors[f"positions:{adapter}"] = f"{type(exc).__name__}: {exc}"
                return
            for target in targets:
                if target.position_quantity == 0:
                    continue
                await self._flatten_one(target, report)

        await asyncio.gather(*(flatten_adapter(a) for a in self._oms.adapters()))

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

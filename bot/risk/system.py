"""Assembly of the Risk Engine and its collaborators - the single wiring point for Task 3/4.

system = RiskSystem.create(mode=Mode.LIVE, base_currency="INR", limits_path=..., ceilings=...,
                           limits_keys=..., token_keys=..., registry=..., journal=journal)
decision = system.engine.evaluate(signal, context)
system.require_approval(approved_order, now)          # the OMS gate (consumes the token)
controller = system.kill_switch(oms, clock)            # freeze / flatten / rearm
view = system.read_only_view()                         # dashboard, AI, learning loop
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from bot.core.clock import Clock
from bot.core.enums import Mode
from bot.core.ids import new_client_order_id, new_ulid
from bot.core.journal import Journal
from bot.markets.registry import RulePackRegistry
from bot.risk.alerts import AlertSink, MemoryAlertSink
from bot.risk.breakers import BreakerBoard, BreakerState
from bot.risk.ceilings import SellerCeilings
from bot.risk.decision import Decision
from bot.risk.engine import DecisionJournal, LimitsProvider, RiskEngine
from bot.risk.heartbeat import HeartbeatRegistry, ReconciliationFlags
from bot.risk.keys import KeyProvider
from bot.risk.killswitch import KillSwitchController, KillSwitchOMS, KillSwitchStateHolder
from bot.risk.limits import RiskLimits
from bot.risk.rampup import RampStatus, RampUpTracker
from bot.risk.reporting import RiskReadOnlyView
from bot.risk.signing import SignedLimitsSource
from bot.risk.state import JournalStateStore, StateStore
from bot.risk.switch_state import KillSwitchState
from bot.risk.tokens import (
    ApprovalIssuer,
    ApprovalVerification,
    ApprovedOrder,
    JournalNonceStore,
    NonceStore,
    require_valid_approval,
    verify_approval,
)

__all__ = ["RiskSystem"]


@dataclass
class RiskSystem:
    mode: Mode
    base_currency: str
    engine: RiskEngine
    limits_source: LimitsProvider
    breakers: BreakerBoard
    ramp: RampUpTracker
    heartbeats: HeartbeatRegistry
    reconciliation: ReconciliationFlags
    kill_holder: KillSwitchStateHolder
    alerts: AlertSink
    token_keys: KeyProvider
    nonce_store: NonceStore

    @classmethod
    def create(
        cls,
        *,
        mode: Mode,
        base_currency: str,
        limits_path: Path,
        ceilings: SellerCeilings,
        limits_keys: KeyProvider,
        token_keys: KeyProvider,
        registry: RulePackRegistry,
        journal: Journal,
        state_store: StateStore | None = None,
        nonce_store: NonceStore | None = None,
        decision_journal: DecisionJournal | None = None,
        alerts: AlertSink | None = None,
        heartbeats: HeartbeatRegistry | None = None,
        limits_source: LimitsProvider | None = None,
        client_order_id_factory: Callable[[Mode], str] = new_client_order_id,
        decision_id_factory: Callable[[], str] = new_ulid,
    ) -> RiskSystem:
        store = state_store or JournalStateStore(journal)
        sink = alerts or MemoryAlertSink()
        holder = KillSwitchStateHolder(store)
        breakers = BreakerBoard(store, sink)

        def account_board(account: str) -> BreakerBoard:
            return BreakerBoard(store, sink, key=f"breakers.{account}", label=account)

        ramp = RampUpTracker(store)
        beats = heartbeats or HeartbeatRegistry()
        recon = ReconciliationFlags(store)
        source = limits_source or SignedLimitsSource(limits_path, limits_keys, ceilings)
        engine = RiskEngine(
            mode=mode,
            base_currency=base_currency,
            limits=source,
            registry=registry,
            issuer=ApprovalIssuer(token_keys),
            journal=decision_journal or journal,
            breakers=breakers,
            account_breakers=account_board,
            ramp=ramp,
            heartbeats=beats,
            reconciliation=recon,
            kill_switch=holder,
            alerts=sink,
            client_order_id_factory=client_order_id_factory,
            decision_id_factory=decision_id_factory,
        )
        return cls(
            mode=mode,
            base_currency=base_currency,
            engine=engine,
            limits_source=source,
            breakers=breakers,
            ramp=ramp,
            heartbeats=beats,
            reconciliation=recon,
            kill_holder=holder,
            alerts=sink,
            token_keys=token_keys,
            nonce_store=nonce_store or JournalNonceStore(journal),
        )

    # ------------------------------------------------------------------ the OMS gate
    def verify_approval(
        self, approved: ApprovedOrder | None, now: datetime
    ) -> ApprovalVerification:
        return verify_approval(
            approved, key_provider=self.token_keys, now=now, nonce_store=self.nonce_store
        )

    def require_approval(self, approved: ApprovedOrder | None, now: datetime) -> ApprovedOrder:
        return require_valid_approval(
            approved, key_provider=self.token_keys, now=now, nonce_store=self.nonce_store
        )

    # ------------------------------------------------------------------ kill switch
    def kill_switch(
        self,
        oms: KillSwitchOMS,
        clock: Clock,
        budget: timedelta = timedelta(seconds=5),
        broker_of: Callable[[str], str] | None = None,
    ) -> KillSwitchController:
        return KillSwitchController(
            holder=self.kill_holder,
            evaluator=self.engine,
            oms=oms,
            alerts=self.alerts,
            mode=self.mode,
            clock=clock,
            budget=budget,
            broker_of=broker_of,
        )

    # ------------------------------------------------------------------ reporting source
    def effective_limits(self) -> RiskLimits:
        return self.limits_source.current().effective

    def breaker_state(self, trading_day: date) -> BreakerState:
        return self.breakers.state(trading_day)

    def account_breaker_state(self, account: str, trading_day: date) -> BreakerState:
        return self.engine.account_breakers(account).state(trading_day)

    def kill_switch_state(self) -> KillSwitchState:
        return self.kill_holder.state

    def ramp_status(self, mode: Mode, strategy_id: str, version: str, day: date) -> RampStatus:
        return self.ramp.status(self.effective_limits(), mode, strategy_id, version, day)

    def recent_decisions(self, n: int) -> list[Decision]:
        return self.engine.recent_decisions(n)

    def read_only_view(self) -> RiskReadOnlyView:
        return RiskReadOnlyView(self)

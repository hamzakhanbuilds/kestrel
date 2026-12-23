"""The running bot's parts and settings (the fields of ``TradingApp``).

Split out of ``bot.runtime.app``.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from bot.accounts import AccountRegistry
from bot.ai.service import AiService
from bot.brokers.base import BrokerAdapter
from bot.core.clock import Clock, check_clock
from bot.core.config import AppConfig
from bot.core.enums import Mode, Timeframe
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.journal import Journal
from bot.core.market import Bar
from bot.core.secrets import Secret
from bot.data.events import EventCalendar
from bot.data.freshness import FreshnessGuard
from bot.data.instrument_master import InstrumentMaster
from bot.interfaces.auth import (
    AuthService,
)
from bot.interfaces.control_socket import ControlServer
from bot.interfaces.modes import (
    ModeStore,
    StartupGate,
)
from bot.interfaces.notify import (
    Notifier,
    NotifierSink,
)
from bot.interfaces.preflight import PreflightReport
from bot.interfaces.service import ControlPlane
from bot.interfaces.telegram import TelegramBot
from bot.learning.loop import LearningLoop
from bot.licensing.manager import LicenseManager
from bot.markets.registry import RulePackRegistry
from bot.markets.types import SessionState
from bot.oms import OrderManager
from bot.oms.baskets import BasketManager
from bot.risk.system import RiskSystem
from bot.runtime.runner import StrategyRunner
from bot.runtime.state import AccountBook, BarStore, ClockState, QuoteBook
from bot.runtime.supervisor import Supervisor

FEED_HEARTBEAT_SECONDS = 60
OUTAGE_CHECK_SECONDS = 15.0
EVENT_CALENDAR_WARN_DAYS = 14
CORPORATE_ACTION_CHECK_SECONDS = 60.0
LEARNING_HISTORY_BARS = 1500
REFLECTION_SECONDS = 300.0
MASTER_CHECK_SECONDS = 1800.0  # the day's files are loaded within half an hour of the date change
ACCOUNT_REFRESH_SECONDS = 30.0


class BuildError(RuntimeError):
    """The configuration cannot be turned into a running bot.  The message says what to change."""


@dataclass
class StartResult:
    trading: bool
    mode: Mode
    preflight: PreflightReport | None = None
    blocked: str | None = None
    recovery_ready: bool = False
    notes: list[str] = field(default_factory=list)


class AdapterInstrumentSource:
    """``InstrumentSource`` over a broker adapter's instrument master."""

    def __init__(self, adapter: BrokerAdapter) -> None:
        self.adapter, self.name = adapter, adapter.name

    async def fetch(self) -> list[InstrumentSpec]:
        return await self.adapter.instrument_master()


@dataclass
class AppState:
    """The running bot's parts and settings (the fields of ``TradingApp``)."""

    config: AppConfig
    mode_store: ModeStore
    clock: Clock
    journal: Journal
    system: RiskSystem
    oms: OrderManager
    runner: StrategyRunner
    plane: ControlPlane
    supervisor: Supervisor
    adapters: dict[str, BrokerAdapter]
    registry: RulePackRegistry
    guard: FreshnessGuard
    bars: BarStore
    quotes: QuoteBook
    accounts: AccountBook
    clock_state: ClockState
    master: InstrumentMaster
    gate: StartupGate
    notifier: Notifier
    sink: NotifierSink
    instruments: dict[str, list[Instrument]]  # adapter -> traded instruments
    timeframes: dict[str, set[Timeframe]]
    licenses: LicenseManager | None = None
    account_registry: AccountRegistry | None = None
    baskets: BasketManager | None = None
    control: ControlServer | None = None
    dashboard: Any = None  # the FastAPI app
    dashboard_auth: AuthService | None = None
    telegram: TelegramBot | None = None
    learning: LearningLoop | None = None
    ai: AiService | None = None
    events: EventCalendar | None = None
    learning_history: dict[str, list[Bar]] = field(default_factory=dict)
    master_block: str | None = None  # set while the instrument data is out of date (no new entries)
    _calendar_checked: date | None = None
    _summary_day: date | None = None
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    trading: bool = False
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    rng: random.Random | None = None
    ntp: Callable[..., Any] = check_clock
    bar_poll_seconds: float = 30.0
    warmup_seconds: float = 20.0
    history_bars: int = 300
    backup_passphrase: Secret | None = None
    _backup_day: date | None = None

    @property
    def mode(self) -> Mode:
        return self.mode_store.load().mode

    def markets_open(self) -> bool:
        """Whether any traded instrument's market is in session now (unknown counts as open)."""
        now = self.clock.now()
        for instruments in self.instruments.values():
            for inst in instruments:
                pack = self.registry.pack_for_exchange(inst.exchange)
                if pack is None:
                    return True
                state, _ = pack.session_state(inst.exchange, inst.asset_class, now)
                if state is SessionState.UNKNOWN or state.accepts_orders:
                    return True
        return False

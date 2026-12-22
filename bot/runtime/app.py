"""The composition root: builds every component from the configuration and runs them under supervision.

``build_app`` wires, in order: the mode (LIVE unless the customer chose PAPER), the journal of that mode, the Risk Engine with the
signed limits and the license ceilings, the adapters, the OMS, the strategy runner (which is also the OMS's exit gateway and
repricer), the control plane, and - when enabled - the learning loop, the AI assistant, Telegram, the dashboard, the local control
socket and the notifiers.  Every collaborator can be injected, which is how the tests run the whole system on the paper simulator.

``TradingApp.start`` follows a fixed, safe order:

1. connect the brokers, load today's instrument master, run the OMS crash recovery (orders, positions, stops rebuilt before any
   signal is accepted);
2. start the control surfaces *first* so the kill switch works even if the rest does not come up;
3. start the feeds (accounts, clock check, fills, quotes) and the OMS maintenance loops;
4. in LIVE, run the **Live Preflight** and refuse to trade on any failure (the customer is told what to fix, by Telegram and on
   the dashboard); PAPER needs no preflight;
5. seed history, start the bar loops: only now can a strategy produce a signal.

``stop`` never closes positions: protective stops stay at the broker.  Closing is the kill switch's job.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import random
import shutil
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any, cast

import httpx

from bot.accounts import AccountRegistry
from bot.accounts.models import ACCOUNT_COLORS
from bot.ai.budget import MemoryUsageStore, TokenBudget
from bot.ai.claude_cli import ClaudeCliClient
from bot.ai.client import LlmClient
from bot.ai.config import DEFAULT_MODELS, DEFAULT_PRICES, AiConfig, ModelPrice, Role
from bot.ai.gateway import AiGateway
from bot.ai.gemini import GeminiClient
from bot.ai.lessons import LessonStore
from bot.ai.proposer import MAX_BARS, ProposalInput, TradeProposer
from bot.ai.safety import Scrubber
from bot.ai.service import AiService, build_ai_service
from bot.backtest.engine import BacktestConfig
from bot.brokers.base import AdapterError, BrokerAdapter
from bot.brokers.paper import PaperBroker
from bot.brokers.registry import AdapterRegistry, default_registry
from bot.compliance.exporter import ComplianceExporterImpl
from bot.compliance.gate import ComplianceGate, ComplianceState
from bot.compliance.jurisdiction import apply_jurisdiction_defaults
from bot.compliance.retention import check_retention
from bot.core.backup import BackupError, create_backup
from bot.core.clock import Clock, SystemClock, check_clock
from bot.core.config import DEFAULT_CONFIG_FILE, AppConfig, BrokerSettings, HeartbeatSettings
from bot.core.enums import Mode, Timeframe
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.journal import Journal
from bot.core.logging import configure_logging
from bot.core.market import Bar
from bot.core.secrets import ChainSecrets, EnvSecrets, KeyringSecrets, Secret, SecretsProvider
from bot.data.events import EventCalendar, LayeredEventCalendar
from bot.data.freshness import FreshnessGuard, seconds_to_timedelta
from bot.data.fx import FXService
from bot.data.instrument_master import InstrumentMaster
from bot.interfaces.auth import (
    AuthConfig,
    AuthService,
    CredentialStore,
    TotpSecrets,
    UserTotp,
)
from bot.interfaces.connect import BrokerConnector
from bot.interfaces.control_socket import ControlServer, socket_path
from bot.interfaces.dashboard import (
    DashboardConfig,
    create_dashboard,
)
from bot.interfaces.hamza import BRAINS, STRATEGY_ID, HamzaDesk, desk_rules, training_cutoffs
from bot.interfaces.hamza_agent import Brain, MeteredClient, RequestMeter
from bot.interfaces.hamza_gate import GateStore, run_gate
from bot.interfaces.modes import (
    ModeController,
    ModeStore,
    OpenPositionInfo,
    StartupBlockedError,
    StartupGate,
)
from bot.interfaces.notify import (
    Channel,
    EmailChannel,
    Notifier,
    NotifierSink,
    SmsChannel,
    TelegramChannel,
)
from bot.interfaces.preferences import PreferencesStore
from bot.interfaces.preflight import PreflightInputs, PreflightReport
from bot.interfaces.service import ControlCommandExecutor, ControlPlane, StrategySwitchboard
from bot.interfaces.telegram import HttpTelegramApi, TelegramApi, TelegramBot
from bot.interfaces.tickets import TradeTickets
from bot.interfaces.tls import ensure_self_signed_certificate
from bot.learning.distill import Distiller
from bot.learning.loop import AllocationBook, LearningLoop
from bot.learning.optimizer import BacktestEvaluator
from bot.learning.promotion import PromotionPipeline
from bot.learning.regime import RegimeService
from bot.learning.store import LearningStore
from bot.learning.versions import VersionRegistry
from bot.licensing.manager import LicenseManager
from bot.markets.fees import FeeRulesMissingError
from bot.markets.pack import DataDrivenRulePack
from bot.markets.registry import RulePackRegistry, build_registry
from bot.markets.types import SessionState
from bot.oms import OmsConfig, OmsKillSwitch, OrderManager, SessionWatcher
from bot.oms.baskets import BasketManager
from bot.oms.protection import STOP_HEARTBEAT
from bot.oms.recovery import run_cycle
from bot.risk.alerts import AlertLevel
from bot.risk.ceilings import SellerCeilings
from bot.risk.heartbeat import HeartbeatRegistry
from bot.risk.keys import KeyProvider
from bot.risk.limits import profile_limits
from bot.risk.reporting import LimitUtilization
from bot.risk.signing import write_signed_limits
from bot.risk.system import RiskSystem
from bot.runtime import feeds
from bot.runtime.context import ContextBuilder
from bot.runtime.corporate import CorporateActionFile, CorporateActionRunner
from bot.runtime.correlation import BarCorrelations
from bot.runtime.credentials import build_adapter_kwargs, credential_specs, secret_name
from bot.runtime.outage import OutageMonitor
from bot.runtime.runner import StrategyBinding, StrategyRunner
from bot.runtime.shadow import ShadowRunner
from bot.runtime.state import AccountBook, BarStore, ClockState, QuoteBook
from bot.runtime.stores import stores_for
from bot.runtime.supervisor import Supervisor
from bot.strategies.registry import create, info

__all__ = ["AdapterInstrumentSource", "BuildError", "StartResult", "TradingApp", "build_app"]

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
class TradingApp:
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

    # ------------------------------------------------------------------ preflight inputs
    def preflight_inputs(self) -> PreflightInputs:
        cfg = self.config
        licenses = self.licenses
        expected = {b.name: b.account_id for b in cfg.brokers if b.account_id}
        static = {b.name: b.static_ip for b in cfg.brokers if b.static_ip}

        async def dashboard_up() -> bool:
            status = self.supervisor.status().get("dashboard")
            return bool(
                self.dashboard is not None
                and status is not None
                and status.state in ("running", "backoff")
            )

        async def telegram_up() -> bool:
            return self.telegram is not None and await self.telegram.reachable()

        async def public_ip() -> str | None:
            return await _public_ip()

        return PreflightInputs(
            clock=self.clock,
            journal=self.journal,
            data_dir=Path(cfg.data_dir),
            adapters=self.adapters,
            expected_accounts=expected,
            instruments=self.instruments,
            last_quote=self.quotes.get,
            freshness=self.guard,
            clock_check=lambda: self.clock_state.check or _unchecked(),
            reconciliation=lambda: self.system.reconciliation.flagged,
            load_limits=self.system.limits_source.current,
            public_ip=public_ip,
            static_ips=static,
            master_status=lambda: self.master.status(list(self.adapters)),
            registry=self.registry,
            kill_switch_channels={"dashboard": dashboard_up, "telegram": telegram_up},
            license_gate=(lambda: licenses.entry_gate(Mode.LIVE, self.clock.now()))
            if licenses
            else None,
            min_free_mb=cfg.retention.min_free_disk_mb,
            min_free_percent=cfg.retention.min_free_disk_percent,
            event_calendar=self.events,
        )

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> StartResult:
        result = StartResult(False, self.mode)
        self.sink.bind()  # alerts raised in worker threads (the nightly learning run) must still reach the customer
        for name, adapter in self.adapters.items():
            try:
                await adapter.connect()
            except AdapterError as exc:
                self.oms.alert(AlertLevel.CRITICAL, "runtime.connect_failed", f"{name}: {exc}")
                result.notes.append(f"{name} did not connect: {exc}")
        retention = check_retention(self.config, self.journal, self.clock.now())
        for problem in retention.problems:
            self.oms.alert(AlertLevel.CRITICAL, "runtime.retention", problem)
            result.notes.append(problem)
        await self._load_specs(result)
        startup = await self.oms.start()
        result.recovery_ready = bool(getattr(startup, "ready", False))
        if self.baskets is not None:
            self.baskets.recover()  # open multi-account trades are followed again; an unsent leg is never sent now
        await self._start_surfaces()
        self._start_feeds()
        await self._warm_up()
        try:
            mode, report = await self.gate.authorize_start()
        except StartupBlockedError as exc:
            result.preflight, result.blocked = exc.report, exc.report.as_text()
            self.oms.alert(
                AlertLevel.CRITICAL,
                "runtime.preflight_failed",
                "live trading is blocked:\n" + exc.report.as_text(),
            )
            if self.telegram is not None:
                await self.telegram.push(
                    "LIVE START BLOCKED by the preflight:\n" + exc.report.as_text()
                )
            return result
        result.mode, result.preflight = mode, report
        if not result.recovery_ready:
            result.blocked = (
                "start-up recovery did not finish cleanly: resolve the reconciliation alerts first"
            )
            self.oms.alert(AlertLevel.CRITICAL, "runtime.recovery_incomplete", result.blocked)
            return result
        await self._seed_history()
        self._start_trading_loops()
        self.trading = True
        result.trading = True
        return result

    async def _load_specs(self, result: StartResult) -> None:
        today = self.clock.now().date()
        wanted = {key for keys in (b.instruments for b in self.config.brokers) for key in keys}
        for name, adapter in self.adapters.items():
            refreshed = await self.master.refresh(AdapterInstrumentSource(adapter), today=today)
            if not refreshed.ok:
                result.notes.append(f"{name}: instrument master: {refreshed.detail}")
        for key in sorted(wanted | {k for b in self.config.strategies for k in b.instruments}):
            spec = self.master.get(key)
            if spec is None:
                result.notes.append(
                    f"instrument {key} is not in the instrument master and will not trade"
                )
                continue
            self.oms.specs[key] = spec
            self.runner.specs[key] = spec
        for name in self.adapters:
            self.instruments[name] = [
                self.oms.specs[k].instrument for k in self._keys_for(name) if k in self.oms.specs
            ]

    def _keys_for(self, adapter: str) -> list[str]:
        keys = [k for b in self.config.brokers if b.name == adapter for k in b.instruments]
        keys += [
            k
            for s in self.config.strategies
            if (s.broker or adapter) == adapter
            for k in s.instruments
        ]
        return list(dict.fromkeys(keys))

    async def _start_surfaces(self) -> None:
        cfg = self.config
        if self.control is not None:
            await self.control.start()
        if self.dashboard is not None:
            self.supervisor.spawn("dashboard", self._serve_dashboard)
        if self.telegram is not None:
            self.supervisor.spawn("telegram", partial(self.telegram.poll_forever, self.stop_event))
            if cfg.telegram.daily_report_hour_utc is not None:
                self.supervisor.spawn("reports", self._report_loop)
        self.supervisor.spawn("alert-rules", self._alert_rule_loop)
        self.supervisor.spawn("outages", self._outage_loop)
        if cfg.backup.enabled:
            if self.backup_passphrase is None:
                self.oms.alert(
                    AlertLevel.WARNING,
                    "runtime.backup_unconfigured",
                    "backups are enabled but the secret backup_passphrase is not set: no backup will be made",
                )
            else:
                self.supervisor.spawn("backups", self._backup_loop)
        if self.ai is not None:
            self.supervisor.spawn("reflection", self._reflection_loop)
        if cfg.telemetry.enabled:  # opt-in only: nothing is spawned, stored or sent otherwise
            self.supervisor.spawn("telemetry", self._telemetry_loop)

    async def _serve_dashboard(self) -> None:
        import uvicorn  # noqa: PLC0415

        d = self.config.dashboard
        kwargs: dict[str, Any] = {"host": d.host, "port": d.port, "log_level": "warning"}
        if d.tls_cert and d.tls_key:
            kwargs.update(ssl_certfile=str(d.tls_cert), ssl_keyfile=str(d.tls_key))
        elif d.allow_insecure_loopback and d.host in ("127.0.0.1", "::1", "localhost"):
            pass
        else:
            cert, key = ensure_self_signed_certificate(Path(self.config.data_dir) / "tls")
            kwargs.update(ssl_certfile=str(cert), ssl_keyfile=str(key))

        class _Server(uvicorn.Server):
            def install_signal_handlers(
                self,
            ) -> None:  # the app owns signals; uvicorn must not take them over
                return None

        await _Server(uvicorn.Config(self.dashboard, **kwargs)).serve()

    def _start_feeds(self) -> None:
        s, cfg = self.supervisor, self.config
        s.spawn(
            "accounts",
            partial(
                feeds.refresh_accounts,
                self.oms,
                self.accounts,
                self.clock,
                interval=ACCOUNT_REFRESH_SECONDS,
                sleep=self.sleep,
                stop=self.stop_event,
            ),
        )
        s.spawn(
            "clock",
            partial(
                feeds.watch_clock,
                self.clock_state,
                self.oms,
                self.clock,
                cfg.clock.ntp_servers,
                cfg.clock.max_drift_ms,
                check=self.ntp,
                sleep=self.sleep,
                stop=self.stop_event,
            ),
        )
        for name in self.adapters:
            s.spawn(
                f"fills:{name}",
                partial(
                    feeds.pump_fills,
                    self.oms,
                    name,
                    self.clock,
                    rng=self.rng,
                    sleep=self.sleep,
                    stop=self.stop_event,
                ),
            )
            s.spawn(
                f"quotes:{name}",
                partial(
                    feeds.pump_quotes,
                    self.oms,
                    name,
                    self.instruments.get(name, []),
                    self.guard,
                    self.quotes,
                    self.clock,
                    rng=self.rng,
                    sleep=self.sleep,
                    stop=self.stop_event,
                ),
            )
        s.spawn("oms-cycle", self._oms_loop)
        s.spawn("stop-watchdog", self._stop_watchdog_loop)
        s.spawn("corporate-actions", self._corporate_action_loop)
        s.spawn("instrument-master", self._master_loop)
        s.spawn("sessions", self._session_loop)

    def _start_trading_loops(self) -> None:
        for name in self.adapters:
            for tf in sorted(self.timeframes.get(name, {Timeframe.D1}), key=lambda t: t.value):
                self.supervisor.spawn(
                    f"bars:{name}:{tf.value}",
                    partial(
                        feeds.poll_bars,
                        self.oms,
                        name,
                        self.instruments.get(name, []),
                        tf,
                        self.runner,
                        self.clock,
                        interval=self.bar_poll_seconds,
                        sleep=self.sleep,
                        stop=self.stop_event,
                    ),
                )
        if self.learning is not None:
            self.supervisor.spawn("learning", self._learning_loop)
        if self.plane.hamza is not None:
            self.supervisor.spawn("hamza", self._hamza_loop)

    async def _hamza_loop(self) -> None:
        """Run the Hamza desk: it trades only while a person has it switched on."""
        assert self.plane.hamza is not None
        while not self.stop_event.is_set():
            await self.plane.hamza.tick()
            await self.sleep(5)

    async def _warm_up(self) -> None:
        """Give the feeds a moment to deliver a first quote and account snapshot before the preflight looks for them."""
        waited = 0.0
        while waited < self.warmup_seconds:
            have_accounts = set(self.accounts.adapters()) >= set(self.adapters)
            have_quotes = all(
                self.quotes.get(i.key) is not None for v in self.instruments.values() for i in v
            )
            if have_accounts and have_quotes:
                return
            await self.sleep(0.5)
            waited += 0.5

    async def _seed_history(self) -> None:
        now = self.clock.now()
        for name, handle in self.oms.handles.items():
            for tf in self.timeframes.get(name, {Timeframe.D1}):
                for inst in self.instruments.get(name, []):
                    try:
                        bars = await handle.call(
                            partial(
                                handle.adapter.history,
                                inst,
                                tf,
                                now - tf.duration * self.history_bars * 2,
                                now,
                            ),
                            op="history",
                        )
                    except Exception as exc:
                        self.oms.alert(
                            AlertLevel.WARNING,
                            "runtime.history_failed",
                            f"{inst.symbol}: {type(exc).__name__}",
                        )
                        continue
                    self.bars.seed(
                        inst.key, [b for b in bars if b.end_ts <= now][-self.history_bars :]
                    )

    # ------------------------------------------------------------------ maintenance loops
    async def _oms_loop(self) -> None:
        while not self.stop_event.is_set():
            await run_cycle(self.oms)
            if self.baskets is not None:
                try:
                    await self.baskets.refresh()
                except Exception as exc:  # following a basket must never stop the OMS cycle
                    self.oms.alert(AlertLevel.WARNING, "runtime.basket_refresh_failed", repr(exc))
            await self.sleep(self.oms.config.reconcile_interval.total_seconds())

    async def _stop_watchdog_loop(self) -> None:
        """The stop watchdog runs well inside its own heartbeat limit, not once per OMS cycle (BUG-051).

        ``oms.stops`` goes silent after ``stop_heartbeat_max_silence`` (10 s) while the OMS cycle runs every
        ``reconcile_interval`` (45 s); the Risk Engine refuses entries *and exits* while a heartbeat is missing,
        so a watchdog that ticked once per cycle left the bot unable to act most of the time.  The tick is the
        real audit (stops against positions), not a bare beat, so a stuck watchdog still shows as silence."""
        interval = self.oms.config.stop_heartbeat_max_silence.total_seconds() / 4
        while not self.stop_event.is_set():
            try:
                await self.oms.protection.tick()
            except Exception as exc:  # one failed pass is reported; the next one is soon
                self.oms.alert(AlertLevel.WARNING, "runtime.stop_watchdog_failed", repr(exc))
            await self.sleep(interval)

    async def _session_loop(self) -> None:
        watcher = SessionWatcher(self.oms, self.registry)
        while not self.stop_event.is_set():
            await watcher.tick()
            await self.sleep(30)

    def _watch_event_calendar(self) -> None:
        """Once a day: warn while the event calendar nears its end, and say so when it has ended
        (the Risk Engine then refuses new entries; DECISIONS 94)."""
        cal, today = self.events, self.clock.now().date()
        if self._calendar_checked == today:
            return
        self._calendar_checked = today
        self._watch_fee_rules(today)
        if cal is None:
            return
        until = cal.valid_until
        problem = getattr(cal, "problem", None)
        if problem:
            self.oms.alert(AlertLevel.WARNING, "runtime.events_file_ignored", problem)
        if until is None:
            return
        if today > until:
            self.oms.alert(
                AlertLevel.CRITICAL,
                "runtime.event_calendar_ended",
                f"the event calendar ended on {until.isoformat()}: new entries are refused until "
                "it is updated (install the current release or extend data/events.yaml)",
            )
        elif (until - today).days < EVENT_CALENDAR_WARN_DAYS:
            self.oms.alert(
                AlertLevel.WARNING,
                "runtime.event_calendar_ending",
                f"the event calendar ends on {until.isoformat()}; install the next release before "
                "then or new entries will stop",
            )

    def _watch_fee_rules(self, today: date) -> None:
        """Once a day: fee data that ends soon (orders stop when no rates apply)."""
        seen: set[str] = set()
        for instruments in self.instruments.values():
            for inst in instruments:
                pack = self.registry.pack_for_exchange(inst.exchange)
                if not isinstance(pack, DataDrivenRulePack) or pack.pack_id in seen:
                    continue
                seen.add(pack.pack_id)
                try:
                    until = pack.fees_covered_until(today)
                except FeeRulesMissingError as exc:
                    self.oms.alert(AlertLevel.CRITICAL, "runtime.fee_rules_ended", str(exc))
                    continue
                except LookupError:
                    continue
                if until is not None and (until - today).days < EVENT_CALENDAR_WARN_DAYS:
                    self.oms.alert(
                        AlertLevel.WARNING,
                        "runtime.fee_rules_ending",
                        f"{pack.pack_id} fee rules end on {until.isoformat()}; orders there stop "
                        "then: install the next release",
                    )

    async def _alert_rule_loop(self) -> None:
        while not self.stop_event.is_set():
            self._watch_event_calendar()
            await self.sleep(60)
            try:
                pnl = await self.plane.pnl()
                state = self.system.breaker_state(self.clock.now().date())
                drawdown: Decimal | None = None
                daily: Decimal | None = None
                if pnl.equity is not None and state.high_water_mark:
                    drawdown = max(
                        Decimal(0),
                        (state.high_water_mark - pnl.equity) / state.high_water_mark * 100,
                    )
                if pnl.equity is not None and state.day_start_equity:
                    daily = max(
                        Decimal(0),
                        (state.day_start_equity - pnl.equity) / state.day_start_equity * 100,
                    )
                for rule in self.plane.evaluate_alert_rules(
                    drawdown_pct=drawdown, daily_loss_pct=daily
                ):
                    await self.notifier.send(
                        AlertLevel.WARNING,
                        f"Alert: {rule.kind}",
                        f"{rule.kind} reached {rule.threshold}",
                        code=f"rule.{rule.rule_id}",
                    )
            except Exception as exc:
                self.oms.alert(AlertLevel.WARNING, "runtime.alert_rules_failed", type(exc).__name__)

    async def refresh_master(self) -> list[str]:
        """Load today's instrument files when the day changes (SPEC §4.3, bug class #6) and apply what
        changed; while any required file is out of date, new entries stop.  Returns the keys changed."""
        today = self.clock.now().date()
        for name, adapter in self.adapters.items():
            try:
                outcome = await self.master.refresh(AdapterInstrumentSource(adapter), today=today)
            except Exception as exc:  # a broken download is a stale master, not a crash
                self.oms.alert(
                    AlertLevel.WARNING, "runtime.instrument_master_failed", f"{name}: {exc!r}"
                )
                continue
            if not outcome.ok:
                self.oms.alert(
                    AlertLevel.WARNING,
                    "runtime.instrument_master_failed",
                    f"{name}: {outcome.detail}",
                )
        status = self.master.status(list(self.adapters), today=today)
        block = None if status.ok else "instrument data out of date: " + "; ".join(status.details)
        if block != self.master_block:
            self.oms.alert(
                AlertLevel.CRITICAL if block else AlertLevel.INFO,
                "runtime.instrument_master_stale" if block else "runtime.instrument_master_fresh",
                block or "today's instrument data is loaded: new entries allowed again",
            )
        self.master_block = block
        changed: list[str] = []
        for key, old in list(self.runner.specs.items()):
            new = self.master.get(key)
            if new is None:
                self.runner.specs.pop(key, None)  # expired or delisted: no new entries
                self.oms.alert(
                    AlertLevel.WARNING,
                    "runtime.instrument_gone",
                    f"{key} is no longer in today's instrument files: no new entries "
                    "(an open position keeps its stop and can still be closed)",
                )
                changed.append(key)
                continue
            if new != old:
                diffs = [
                    f"{f}: {getattr(old, f)} -> {getattr(new, f)}"
                    for f in (
                        "lot_size",
                        "tick_table",
                        "freeze_quantity",
                        "multiplier",
                        "instrument",
                    )
                    if getattr(old, f, None) != getattr(new, f, None)
                ]
                self.oms.specs[key] = new
                self.runner.specs[key] = new
                self.oms.alert(
                    AlertLevel.WARNING if diffs else AlertLevel.INFO,
                    "runtime.instrument_changed",
                    f"{key} changed in today's instrument files"
                    + (f": {', '.join(diffs)}" if diffs else ""),
                )
                changed.append(key)
        return changed

    async def _master_loop(self) -> None:
        while not self.stop_event.is_set():
            await self.sleep(MASTER_CHECK_SECONDS)
            try:
                await self.refresh_master()
            except Exception as exc:
                self.oms.alert(
                    AlertLevel.WARNING, "runtime.instrument_master_failed", type(exc).__name__
                )

    async def _corporate_action_loop(self) -> None:
        sources: list[Any] = [
            CorporateActionFile(Path(self.config.data_dir) / "corporate_actions.yaml")
        ]
        sources += [
            fn
            for adapter in self.adapters.values()
            if (fn := getattr(adapter, "corporate_actions", None)) is not None
        ]
        runner = CorporateActionRunner(self.oms, self.bars, sources)
        while not self.stop_event.is_set():
            await runner.tick()
            await self.sleep(CORPORATE_ACTION_CHECK_SECONDS)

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

    async def _outage_loop(self) -> None:
        async def flatten(reason: str) -> Any:
            return await self.plane.flatten(by="outage-monitor", source="system", reason=reason)

        monitor = OutageMonitor(
            self.system.heartbeats,
            self.system.alerts,
            self.clock,
            markets_open=self.markets_open,
            flatten=flatten,
        )
        while not self.stop_event.is_set():
            await monitor.tick()
            await self.sleep(OUTAGE_CHECK_SECONDS)

    async def _telemetry_loop(self) -> None:
        from bot.runtime.update_cmd import post_https  # noqa: PLC0415
        from bot.telemetry import TelemetryReporter  # noqa: PLC0415

        cfg = self.config.telemetry
        reporter = TelemetryReporter(
            enabled=cfg.enabled,
            endpoint=cfg.endpoint,
            interval=timedelta(hours=cfg.interval_hours),
            state_file=Path(self.config.data_dir) / "telemetry_state.json",
            clock=self.clock,
            version=_version,
            adapters=lambda: [b.adapter for b in self.config.brokers],
            alert_codes=lambda: [a.code for a in getattr(self.system.alerts, "alerts", [])],
            post=post_https,
        )
        while not self.stop_event.is_set():
            await asyncio.to_thread(reporter.send_if_due)
            await self.sleep(3600)

    def backup_directory(self) -> Path:
        return Path(self.config.backup.directory or Path(self.config.data_dir) / "backups")

    async def backup_once(self) -> Path | None:
        """One encrypted backup of every database (G-02).  Failures alert; they never touch trading."""
        if self.backup_passphrase is None:
            return None
        try:
            made = await asyncio.to_thread(
                create_backup,
                Path(self.config.data_dir),
                self.backup_directory(),
                self.backup_passphrase.reveal(),
                now=self.clock.now(),
                keep=self.config.backup.keep,
            )
        except (BackupError, OSError) as exc:
            self.oms.alert(AlertLevel.CRITICAL, "runtime.backup_failed", str(exc))
            return None
        self.oms.alert(
            AlertLevel.INFO, "runtime.backup_made", f"{made.name} ({made.stat().st_size} bytes)"
        )
        return made

    async def _backup_loop(self) -> None:
        while not self.stop_event.is_set():
            now = self.clock.now()
            if now.hour >= self.config.backup.hour_utc and self._backup_day != now.date():
                self._backup_day = (
                    now.date()
                )  # one attempt a day; a failure alerts and waits for tomorrow
                await self.backup_once()
            await self.sleep(300)

    async def _report_loop(self) -> None:
        sent: date | None = None
        hour = self.config.telegram.daily_report_hour_utc
        while not self.stop_event.is_set():
            now = self.clock.now()
            if (
                hour is not None
                and now.hour == hour
                and sent != now.date()
                and self.telegram is not None
            ):
                sent = now.date()
                await self.telegram.daily_report()
                if now.weekday() == 4:
                    await self.telegram.weekly_report()
                if (now + timedelta(days=1)).month != now.month:  # the last day of the month
                    await self.telegram.monthly_report()
            await self.sleep(300)

    async def reflect_once(self) -> int:
        """SPEC §12.2: a lesson for every trade closed since the last pass, and the day's summary
        once a day (sent to the customer).  Returns the lessons written.  Never affects trading."""
        ai = self.ai
        if ai is None:
            return 0
        marker = self.journal.get_state("runtime.reflected_until")
        since = datetime.fromisoformat(marker[0]["at"]) if marker else self.clock.now()
        written, newest = 0, since
        for trade in self.journal.trades(since=since):
            if trade.closed_at <= since:
                continue
            if trade.strategy_id == STRATEGY_ID:  # the desk writes and counts its own
                newest = max(newest, trade.closed_at)
                continue
            if await ai.reflection.reflect_trade(trade) is not None:
                written += 1
            newest = max(newest, trade.closed_at)
        self.journal.put_state("runtime.reflected_until", {"at": newest.isoformat()})
        now = self.clock.now()
        hour = int(self.config.ai.get("daily_summary_hour_utc", 21))
        if now.hour >= hour and self._summary_day != now.date():
            self._summary_day = now.date()
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            todays = list(self.journal.trades(since=start))
            stats = {
                "date": now.date().isoformat(),
                "closed_trades": len(todays),
                "net_pnl_base": format(sum((t.pnl_base.amount for t in todays), Decimal(0)), "f"),
                "winners": sum(1 for t in todays if t.pnl_base.amount > 0),
                "open_positions": len(self.oms.positions()),
            }
            text = await ai.reflection.daily_summary(stats)
            if text:
                await self.notifier.send(
                    AlertLevel.INFO, "Daily summary", text, code="ai.daily_summary"
                )
        return written

    async def _reflection_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                await self.reflect_once()
            except Exception as exc:  # lessons are optional; trading is not
                self.oms.alert(AlertLevel.WARNING, "runtime.reflection_failed", type(exc).__name__)
            await self.sleep(REFLECTION_SECONDS)

    async def _act_on_nightly(self, report: Any) -> None:
        """Tell the customer what the nightly analysis decided, and pause a strategy that was
        demoted with no earlier version to fall back to (BUG-042)."""
        for strategy, why in getattr(report, "flags", {}).items():
            self.oms.alert(AlertLevel.WARNING, "learning.negative_expectancy", f"{strategy}: {why}")
        for demotion in getattr(report, "demotions", []):
            if not demotion.needs_pause:
                continue
            try:
                self.plane.pause(
                    demotion.strategy_id,
                    by="learning-loop",
                    source="system",
                    reason=f"auto-demotion with no earlier good version: {demotion.reason}",
                )
            except Exception as exc:
                self.oms.alert(
                    AlertLevel.CRITICAL,
                    "learning.pause_failed",
                    f"{demotion.strategy_id} should be paused ({demotion.reason}) but: {exc}",
                )

    async def load_learning_history(self) -> int:
        """Fetch the history the weekly re-optimisation backtests on: up to ``LEARNING_HISTORY_BARS``
        bars of each strategy's timeframe per instrument, from its broker.  Returns the bars loaded."""
        loaded = 0
        now = self.clock.now()
        for s in self.config.strategies:
            if not s.enabled:
                continue
            try:
                tf = Timeframe(s.timeframe)
            except ValueError:
                continue
            adapter = s.broker or next(iter(self.adapters), None)
            handle = self.oms.handles.get(adapter or "")
            if handle is None:
                continue
            for key in s.instruments:
                spec = self.oms.spec_for(key)
                if spec is None:
                    continue
                try:
                    bars = await handle.call(
                        partial(
                            handle.adapter.history,
                            spec.instrument,
                            tf,
                            now - tf.duration * LEARNING_HISTORY_BARS * 2,
                            now,
                        ),
                        op="history",
                    )
                except Exception as exc:
                    self.oms.alert(
                        AlertLevel.WARNING,
                        "learning.history_failed",
                        f"{key}: {type(exc).__name__}",
                    )
                    continue
                self.learning_history[key] = list(bars)[-LEARNING_HISTORY_BARS:]
                loaded += len(self.learning_history[key])
        return loaded

    async def _learning_loop(self) -> None:
        loop = self.learning
        assert loop is not None
        cfg = self.config.learning
        hour = int(cfg.get("nightly_hour_utc", 22))
        done: dict[str, date] = {}
        while not self.stop_event.is_set():
            now = self.clock.now()
            if now.hour >= hour and done.get("nightly") != now.date():
                done["nightly"] = now.date()
                nightly = await asyncio.to_thread(loop.run_nightly, now)
                await self._act_on_nightly(nightly)
                if now.weekday() == 6 and done.get("weekly") != now.date():
                    done["weekly"] = now.date()
                    await self.load_learning_history()
                    await asyncio.to_thread(loop.run_weekly, now)
                if now.day == 1 and done.get("monthly") != now.date():
                    done["monthly"] = now.date()
                    await loop.run_monthly(now)
            await self.sleep(600)

    # ------------------------------------------------------------------ shutdown
    async def stop(self) -> None:
        """Stop trading and every loop.  Positions are left open with their protective stops at the broker."""
        self.trading = False
        self.stop_event.set()
        await self.supervisor.stop()
        if self.control is not None:
            await self.control.stop()
        for adapter in self.adapters.values():
            with contextlib.suppress(Exception):
                await adapter.disconnect()
        await self.sink.drain()

    async def run_until_stopped(self) -> StartResult:
        result = await self.start()
        await self.stop_event.wait()
        await self.stop()
        return result


def _unchecked():  # type: ignore[no-untyped-def]
    from bot.core.clock import ClockCheck  # noqa: PLC0415

    return ClockCheck(False, None, None, Decimal(500), "the clock has not been checked yet")


async def _public_ip(client: httpx.AsyncClient | None = None) -> str | None:
    own = client or httpx.AsyncClient()
    try:
        for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
            try:
                response = await own.get(url, timeout=5)
                text = response.text.strip()
                if response.status_code == 200 and 0 < len(text) < 46:
                    return text
            except httpx.HTTPError:
                continue
        return None
    finally:
        if client is None:
            await own.aclose()


# ====================================================================================== the builder
def _secrets(config: AppConfig) -> SecretsProvider:
    providers: list[SecretsProvider] = []
    for backend in config.secrets.backends:
        if backend == "env":
            providers.append(EnvSecrets())
        elif backend == "keyring":
            providers.append(KeyringSecrets(config.secrets.keyring_service))
    return ChainSecrets(providers)


def _configure_heartbeats(beats: HeartbeatRegistry, settings: HeartbeatSettings) -> None:
    """Apply ``heartbeats`` from the configuration to every registered component (SPEC §8.3 auto-flatten)."""
    prolonged = (
        seconds_to_timedelta(settings.prolonged_after_seconds)
        if settings.prolonged_after_seconds is not None
        else None
    )
    for name in beats.components:
        kind = (
            "broker" if name.startswith("broker:") else "stops" if name == STOP_HEARTBEAT else name
        )
        beats.configure(name, auto_flatten=kind in settings.auto_flatten, prolonged_after=prolonged)


def build_app(
    config: AppConfig,
    *,
    clock: Clock | None = None,
    secrets: SecretsProvider | None = None,
    registry: AdapterRegistry | None = None,
    adapters: Mapping[str, BrokerAdapter] | None = None,
    rule_registry: RulePackRegistry | None = None,
    fx: FXService | None = None,
    license_manager: LicenseManager | None = None,
    limits_keys: KeyProvider | None = None,
    token_keys: KeyProvider | None = None,
    totp_secrets: TotpSecrets | None = None,
    llm_client: LlmClient | None = None,
    telegram_api: TelegramApi | None = None,
    channels: Sequence[Channel] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ntp: Callable[..., Any] = check_clock,
    oms_config: OmsConfig | None = None,
) -> TradingApp:
    clock = clock or SystemClock()
    secrets = secrets or _secrets(config)
    data_dir = Path(config.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    mode_store = ModeStore(
        data_dir, config.mode if config.mode in (Mode.LIVE, Mode.PAPER) else Mode.LIVE
    )
    mode = mode_store.load().mode
    # structured JSON logs with secret redaction, rotation and retention; files live under the data folder
    # (the container's own file system is read-only)
    log_dir = (
        config.logging.log_dir
        if config.logging.log_dir.is_absolute()
        else data_dir / config.logging.log_dir
    )
    configure_logging(config.logging, mode, log_dir=log_dir)
    journal = Journal.open(config, mode)
    rules = rule_registry or build_registry(clock.now().date())

    # ---- limits, ceilings, keys
    if license_manager is not None:
        try:
            ceilings = license_manager.ceilings(clock.now())
        except Exception as exc:
            if mode is Mode.LIVE:
                raise BuildError(f"LIVE needs a valid license: {exc}") from exc
            ceilings = SellerCeilings.product_maximums()
    elif mode is Mode.LIVE:
        raise BuildError("LIVE needs a license manager (install the license file); PAPER does not")
    else:
        ceilings = SellerCeilings.product_maximums()
    stores = (
        stores_for(config)
        if (limits_keys is None or token_keys is None or totp_secrets is None)
        else None
    )
    lkeys = limits_keys or (stores.limits_keys if stores else None)
    tkeys = token_keys or (stores.token_keys if stores else None)
    assert lkeys is not None and tkeys is not None
    limits_path = data_dir / "risk_limits.yaml"
    if not limits_path.exists():
        if mode is Mode.LIVE:
            raise BuildError("no risk limits: run `bot setup` to choose a risk profile")
        first = apply_jurisdiction_defaults(
            profile_limits("balanced"),
            config.jurisdiction,
            config.compliance,
            adapters=tuple(b.adapter for b in config.brokers),
        )
        write_signed_limits(first, limits_path, lkeys, ceilings)

    # ---- notifications and alerts
    http = httpx.AsyncClient()
    totp = totp_secrets or (stores.totp if stores else None)
    assert totp is not None
    channel_list: list[Channel] = (
        list(channels) if channels is not None else _channels(config, secrets, http)
    )
    notifier = Notifier(
        channel_list, clock.now, mute=PreferencesStore(Path(config.data_dir)).is_muted
    )
    sink = NotifierSink(notifier)
    system = RiskSystem.create(
        mode=mode, base_currency=config.base_currency, limits_path=limits_path, ceilings=ceilings,
        limits_keys=lkeys, token_keys=tkeys, registry=rules, journal=journal, alerts=sink,
    )  # fmt: skip
    for name in ("feed",):
        system.heartbeats.register(  # market data gates entries; a market exit needs no price
            name,
            max_silence=timedelta(seconds=FEED_HEARTBEAT_SECONDS),
            at=clock.now(),
            gates_exits=False,
        )

    # ---- adapters
    reg = registry or default_registry()
    built: dict[str, BrokerAdapter] = dict(adapters or {})
    if not built:
        if config.brokers:
            for b in config.brokers:
                built[b.name] = _create_adapter(b, reg, secrets, mode)
        elif mode is not Mode.LIVE:
            built["paper"] = PaperBroker(name="paper", clock=clock, currency=config.base_currency)
        else:
            raise BuildError("no broker is configured: run `bot setup`")
    for name in built:
        system.heartbeats.register(
            f"broker:{name}",
            max_silence=timedelta(seconds=ACCOUNT_REFRESH_SECONDS * 4),
            adapter=name,
            at=clock.now(),
        )

    # ---- tier enforcement (G-20): checked in LIVE; PAPER is always free
    if license_manager is not None and mode is Mode.LIVE:
        _enforce_license_tier(license_manager, config, set(built), built, clock.now())

    # ---- learning (optional)
    learning_on = bool(config.learning.get("enabled"))
    store = LearningStore(journal) if learning_on else None
    versions = VersionRegistry(store) if store else None
    allocations = AllocationBook(store) if store else None
    regimes = RegimeService(store) if store else None

    fx_service = fx or FXService(config.base_currency, clock=clock)
    guard = FreshnessGuard.from_config(config.market_data)
    bars, quotes, accounts, clock_state = BarStore(), QuoteBook(), AccountBook(), ClockState()
    switchboard = StrategySwitchboard(journal)

    compliance = ComplianceGate(
        config.compliance, rules, clock, equity=accounts.equity, trades=lambda since: journal.trades(since=since),
        state=ComplianceState(journal), alert=lambda code, message: system.alerts.emit(_alert(clock, "warning", code, message)),
    )  # fmt: skip
    oms = OrderManager(
        risk=system, journal=journal, adapters=list(built.values()), clock=clock, config=oms_config or OmsConfig(),
        specs={}, base_currency=config.base_currency, fx=fx_service,
        entry_gate=(lambda: license_manager.entry_gate(mode, clock.now())) if license_manager else None,
        registry=rules, regime=regimes.label_at if regimes else None, compliance=compliance,
        fill_notify=_make_fill_notify(notifier),
    )  # fmt: skip

    _configure_heartbeats(system.heartbeats, config.heartbeats)

    events = LayeredEventCalendar(local=data_dir / "events.yaml")

    builder = ContextBuilder(
        mode=mode, system=system, oms=oms, registry=rules, fx=fx_service, guard=guard, clock=clock, bars=bars,
        quotes=quotes, accounts=accounts, clock_state=clock_state, events=events, allocations=allocations,
        sectors=dict(config.risk_data.sectors),
        correlations=BarCorrelations(
            bars, lookback=config.risk_data.correlation_lookback_bars,
            min_returns=min(config.risk_data.correlation_min_returns, config.risk_data.correlation_lookback_bars),
        ),
    )  # fmt: skip
    oms.adv = builder.adv  # ADV slicing of large entries (SPEC §9.3) from the same bars
    bindings, timeframes, instruments = _bindings(config, built, versions, clock)
    app_holder: dict[str, TradingApp] = {}

    def entries_blocked() -> str | None:
        """New entries stop for the license, or while the instrument data is out of date."""
        reason = license_manager.entry_gate(mode, clock.now()) if license_manager else None
        app = app_holder.get("app")
        return reason or (app.master_block if app is not None else None)

    runner = StrategyRunner(
        oms=oms, system=system, builder=builder, bars=bars, specs={}, bindings=bindings, switchboard=switchboard,
        entry_blocked=entries_blocked, live_version=_live_version_reader(versions),
    )  # fmt: skip
    oms.exit_gateway, oms.repricer = runner, runner

    def evaluate_leg(
        signal: Any, account: str, basket_id: str, weight: Decimal = Decimal(1)
    ) -> Any:
        """The Risk Engine's decision for one leg of a basket: that account's own context, its own sizing."""
        spec = oms.spec_for(signal.instrument.key)
        if spec is None:
            raise BuildError(f"unknown instrument {signal.instrument.key}")
        ctx = builder.risk_context(
            spec, account, strategy_id=signal.strategy_id, size_weight=weight
        )
        return system.engine.evaluate(signal, dataclasses.replace(ctx, basket_id=basket_id))

    baskets = BasketManager(
        oms, evaluate=evaluate_leg, mode_of=lambda _account: mode, now=clock.now
    )

    broker_types = {b.name: b.adapter for b in config.brokers}

    def ticket_context(signal: Any, account: str) -> Any:
        spec = oms.spec_for(signal.instrument.key)
        if spec is None:
            raise BuildError(f"unknown instrument {signal.instrument.key}")
        return builder.risk_context(spec, account, strategy_id=signal.strategy_id)

    def ticket_listing(key: str, account: str) -> str | None:
        """Why this account's broker can't trade the instrument (None when it can)."""
        spec = oms.specs.get(key)
        if spec is None:
            return "the bot hasn't loaded this instrument"
        if spec.tokens:
            return None if account in spec.tokens else "this broker doesn't list this instrument"
        held = app_holder.get("app")
        if held is not None and key not in held._keys_for(account):
            return "this account isn't set up to trade this instrument"
        return None

    def portfolio_equity() -> Decimal | None:
        total = Decimal(0)
        for name in oms.handles:
            money = accounts.equity(name)
            if money is None:
                return None
            if money.currency != config.base_currency:
                money = fx_service.convert(money, config.base_currency)
            total += money.amount
        return total or None

    def link_of(account: str) -> tuple[str, str]:
        views = (
            {v.name: v for v in app_holder["app"].plane.brokers()} if "app" in app_holder else {}
        )
        view = views.get(account)
        return (view.state, view.detail) if view else ("connected", "")

    kill = system.kill_switch(
        OmsKillSwitch(oms), clock, broker_of=lambda account: broker_types.get(account, account)
    )
    authorizer = UserTotp(totp)

    async def flatten_all() -> int:
        report = await kill.flatten("mode switch", "mode-controller")
        for _ in range(60):
            if not oms.positions():
                break
            await asyncio.sleep(0.5)
        return len(report.submitted)

    modes = ModeController(
        store=mode_store, authorizer=authorizer, clock=clock,
        trading_active=lambda: app_holder["app"].trading if "app" in app_holder else False,
        open_positions=lambda: [OpenPositionInfo(p.adapter, p.instrument_key, p.quantity) for p in oms.positions()],
        journal=journal, flatten=flatten_all,
    )  # fmt: skip

    def save_limits(limits: Any) -> None:
        defaults = apply_jurisdiction_defaults(
            limits,
            config.jurisdiction,
            config.compliance,
            adapters=tuple(b.adapter for b in config.brokers),
        )
        write_signed_limits(defaults, limits_path, lkeys, ceilings)

    pipeline = (
        PromotionPipeline(
            store, versions, param_space=lambda sid: info(sid).cls.parameters(), base_version=lambda sid: info(sid).cls.version,
            alert=lambda level, code, message: system.alerts.emit(_alert(clock, level, code, message)),
        )
        if store and versions
        else None
    )  # fmt: skip
    account_registry = _account_registry(config, mode, journal, clock, license_manager)
    plane = ControlPlane(
        clock=clock, journal=journal, system=system, oms=oms, kill=kill, modes=modes, authorizer=authorizer,
        switchboard=switchboard, strategies=lambda: [(b.strategy.id, b.strategy.version) for b in runner.bindings],
        pipeline=pipeline, allocations=allocations,
        license_status=(lambda: license_manager.evaluate(clock.now()).message) if license_manager else None,
        save_limits=save_limits, load_limits=lambda: system.limits_source.current().customer,
        trading_active_flag=lambda: app_holder["app"].trading if "app" in app_holder else False,
        trading_day=lambda: clock.now().date(), accounts=account_registry, baskets=baskets,
    )  # fmt: skip
    runner.baskets = baskets

    def route(signal: Any, bound: str) -> list[tuple[str, Decimal]]:
        """The accounts a strategy's signal goes to.  With one account only, an unassigned strategy keeps going where it is
        bound (an upgraded single-broker install behaves as before); with several, an unassigned strategy goes nowhere."""
        targets = account_registry.route(
            signal.strategy_id, signal.instrument.exchange, signal.instrument.asset_class.value
        )
        if targets or account_registry.accounts_for_strategy(signal.strategy_id):
            key = signal.instrument.key  # only accounts whose broker trades this instrument
            return [(a, w) for a, w in targets if ticket_listing(key, a) is None]
        enabled = account_registry.enabled()
        return [(bound, Decimal(1))] if [a.account_id for a in enabled] == [bound] else []

    runner.route = route
    plane.tickets = TradeTickets(
        oms=oms, system=system, registry=account_registry, baskets=baskets, clock=clock, risk_context=ticket_context,
        listing=ticket_listing, connection=link_of, portfolio_equity=portfolio_equity,
    )  # fmt: skip

    async def utilization() -> list[LimitUtilization]:
        for spec in runner.specs.values():
            adapter = next(iter(built))
            return system.read_only_view().utilization(builder.risk_context(spec, adapter))
        return []

    plane.utilization = utilization
    plane.reports_dir = Path(config.data_dir) / "reports"
    plane.exporter = ComplianceExporterImpl(
        journal, strategies=lambda: [(b.strategy.id, b.strategy.version, b.strategy.params) for b in runner.bindings],
        limits=system.effective_limits, algo_ids=lambda: config.compliance.india.algo_ids,
    )  # fmt: skip
    ai = _ai(config, secrets, plane, clock, llm_client)
    plane.ai = ai
    if ai is not None:
        runner.reviewer = ai.reviewer  # SPEC §12.1: rule-approved candidates of opted-in strategies
    desk_settings = dict(config.ai.get("hamza") or {})
    brains = (
        _desk_brains(config, secrets, ai, clock, llm_client)
        if config.ai.get("enabled") and desk_settings
        else {}
    )
    proposer = brains[desk_rules(desk_settings).brain].proposer if brains else None
    if proposer is not None:

        async def market(key: str, account: str) -> ProposalInput | None:
            spec, quote = oms.spec_for(key), quotes.get(key)
            if spec is None or quote is None:
                return None
            handle = oms.handle(account)
            tf = Timeframe(desk_settings.get("timeframe", "1h"))
            now = clock.now()
            history = await handle.call(
                partial(
                    handle.adapter.history,
                    spec.instrument,
                    tf,
                    now - tf.duration * MAX_BARS * 4,
                    now,
                ),
                op="history",
            )
            done = [b for b in history if b.end_ts <= now][-MAX_BARS:]
            if not done or quote.bid is None or quote.ask is None or quote.last is None:
                return None
            bars.seed(key, done)  # the Risk Engine's volume and correlation checks read these
            return ProposalInput(key, quote.bid, quote.ask, quote.last, done)

        desk_instruments = list(desk_settings.get("instruments", []))
        desk_account = str(desk_settings.get("account") or next(iter(built)))
        cutoffs = training_cutoffs(desk_settings)

        async def backtester(asker: TradeProposer, model: str) -> dict[str, Any]:
            cutoff = cutoffs.get(model)
            if cutoff is None:
                raise ValueError(
                    f"set ai.hamza.training_cutoffs for {model}: without the date its training "
                    "data ends, a backtest cannot be trusted"
                )
            tf = Timeframe(desk_settings.get("timeframe", "1h"))
            now = clock.now()
            start = max(
                datetime.combine(cutoff, datetime.min.time(), UTC),
                now - timedelta(days=int(desk_settings.get("backtest_days") or 120)),
            )
            handle = oms.handle(desk_account)
            specs, history = [], {}
            for key in desk_instruments:
                spec = oms.spec_for(key)
                if spec is None:
                    continue
                if spec.instrument.currency != config.base_currency:
                    raise ValueError(f"{key} is not priced in {config.base_currency}")
                specs.append(spec)
                history[key] = await handle.call(
                    partial(handle.adapter.history, spec.instrument, tf, start, now), op="history"
                )
            return await run_gate(
                ask=asker.propose,
                model=model,
                registry=rules,
                specs=specs,
                bars=history,
                cutoff=cutoff,
                timeframe=tf,
                config=BacktestConfig(
                    start_equity=_equity(accounts, config.base_currency) or Decimal(100_000),
                    base_currency=config.base_currency,
                    limits=system.effective_limits(),
                ),
                now=now,
                # Gemini's free tier also limits requests per minute
                pause=5.0 if model.startswith("gemini") else 0.0,
            )

        plane.hamza = HamzaDesk(
            plane=plane,
            proposer=proposer,
            market=market,
            instruments=desk_instruments,
            account=desk_account,
            gate=GateStore(Path(config.data_dir) / "hamza_gate.json"),
            backtester=backtester,
            lessons=ai.lessons if ai else LessonStore(Path(config.data_dir) / "ai_lessons.db"),
            rules=desk_rules(desk_settings),
            brains=brains,
        )

    learning = None
    learning_history: dict[str, list[Bar]] = {}  # filled by the running loop before each weekly job
    if store and pipeline and versions:
        live_versions = versions

        def instruments_of(strategy_id: str) -> tuple[str, ...]:
            return tuple(
                k for b in runner.bindings if b.strategy.id == strategy_id for k in b.instruments
            )

        def evaluator_for(strategy_id: str, cfg: BacktestConfig) -> BacktestEvaluator | None:
            keys = [
                k
                for k in instruments_of(strategy_id)
                if k in runner.specs and learning_history.get(k)
            ]
            if not keys:
                return None
            try:
                return BacktestEvaluator(
                    rules,
                    [runner.specs[k] for k in keys],
                    info(strategy_id).cls,
                    {k: learning_history[k] for k in keys},
                    config=cfg,
                )
            except ValueError:  # not enough bars for an in-sample and an out-of-sample window
                return None

        def risk_amount() -> Decimal | None:
            try:
                equity = _equity(accounts, config.base_currency)
                return (
                    equity * system.effective_limits().risk_per_trade_pct / 100
                    if equity > 0
                    else None
                )
            except Exception:
                return None

        distiller = (
            Distiller(
                ai.gateway,
                ai.lessons,
                param_space=lambda sid: info(sid).cls.parameters(),
                current_params=lambda sid: live.params if (live := live_versions.live(sid)) else {},
            )
            if ai is not None
            else None
        )
        learning = LearningLoop(
            journal=journal, store=store, pipeline=pipeline, clock=clock,
            strategies=lambda: [b.strategy.id for b in runner.bindings], start_equity=lambda: _equity(accounts, config.base_currency),
            regimes=regimes, reference_bars=lambda market: _reference_bars(bars, oms, market),
            evaluator_for=evaluator_for, distiller=distiller, contract_of=lambda key: _contract(oms, key),
            ramp_active=lambda sid, tag: system.ramp_status(Mode.LIVE, sid, tag, clock.now().date()).multiplier < 1,
        )  # fmt: skip
        runner.shadow = ShadowRunner(
            pipeline, instruments_of=instruments_of, params_of=lambda sid, tag: live_versions.get(sid, tag).params,
            risk_amount=risk_amount, alert=lambda code, message: oms.alert(AlertLevel.WARNING, code, message),
        )  # fmt: skip

    telegram = _telegram(config, secrets, plane, clock, http, telegram_api)
    dashboard, dashboard_auth = None, None
    if config.dashboard.enabled:
        dashboard_auth = AuthService(
            CredentialStore(data_dir), totp,
            config=AuthConfig(ip_allowlist=config.dashboard.ip_allowlist, trusted_proxies=config.dashboard.trusted_proxies),
        )  # fmt: skip
        claims = license_manager.evaluate(clock.now()).claims if license_manager else None
        _branding = claims.branding if claims else None  # no license (PAPER): the default name
        connector = BrokerConnector(
            reg, config_path=Path(DEFAULT_CONFIG_FILE), write_secret=stores_for(config).write_secret,
            specs_of=credential_specs, name_secret=secret_name, now=clock.now,
            journal=journal, public_ip=_public_ip,
            license_problem=(lambda name: license_manager.check_adapter(name, clock.now())) if license_manager else None,
            accounts=_AccountSink(account_registry, mode, system.ramp),
        )  # fmt: skip
        dashboard = create_dashboard(
            plane,
            dashboard_auth,
            connector=connector,
            config=DashboardConfig(
                require_https=not config.dashboard.allow_insecure_loopback,
                product_name=_branding.product_name if _branding else "Kestrel",
                metrics_token=(m.reveal() if (m := secrets.get("metrics_token")) else None),
            ),
        )

    master = InstrumentMaster(data_dir / "instrument_master", clock=clock)
    app = TradingApp(
        config=config, mode_store=mode_store, clock=clock, journal=journal, system=system, oms=oms, runner=runner, plane=plane,
        supervisor=Supervisor(sink, clock, sleep=sleep), adapters=built, registry=rules, guard=guard, bars=bars, quotes=quotes,
        accounts=accounts, clock_state=clock_state, master=master, gate=None, notifier=notifier, sink=sink,  # type: ignore[arg-type]
        instruments=instruments, timeframes=timeframes, licenses=license_manager, account_registry=account_registry, baskets=baskets,
        control=ControlServer(plane, socket_path(data_dir)), dashboard=dashboard, dashboard_auth=dashboard_auth,
        telegram=telegram, learning=learning, ai=ai, sleep=sleep, ntp=ntp, events=events,
        learning_history=learning_history,
        backup_passphrase=secrets.get("backup_passphrase"),
    )  # fmt: skip
    app.gate = StartupGate(mode_store, app.preflight_inputs, clock)
    app_holder["app"] = app
    return app


# ------------------------------------------------------------------------------------ builder helpers
def _alert(clock: Clock, level: str, code: str, message: str) -> Any:
    from bot.risk.alerts import Alert  # noqa: PLC0415

    return Alert(AlertLevel(level), code, message, clock.now())


def _create_adapter(
    setting: BrokerSettings, reg: AdapterRegistry, secrets: SecretsProvider, mode: Mode
) -> BrokerAdapter:
    kwargs = build_adapter_kwargs(setting, reg, secrets)
    if setting.paper is not None:
        kwargs["paper"] = setting.paper
    return reg.create_for_mode(setting.adapter, mode, **kwargs)


class _AccountSink:
    """Records a freshly connected broker as one of the customer's accounts, after the licence agrees."""

    def __init__(self, registry: AccountRegistry, mode: Mode, ramp: Any = None) -> None:
        self._registry, self._mode, self._ramp = registry, mode, ramp

    def check(self, label: str, adapter: str, live: bool) -> str | None:
        if label in self._registry:
            return None  # replacing the details of an account that exists
        return self._registry.license_refusal([*self._registry.entries(), (label, adapter)])

    def add(self, label: str, adapter: str, live: bool, user: str, at: datetime) -> None:
        if label in self._registry:
            return
        from bot.accounts import Account, Attestation  # noqa: PLC0415

        attestation = Attestation(who=user, at=at) if self._mode is Mode.LIVE else None
        if self._ramp is not None:
            self._ramp.register_account(label)  # a new account starts its own live ramp-up
        self._registry.add(
            Account(
                account_id=label,
                broker=adapter,
                display_name=label,
                color=ACCOUNT_COLORS[len(self._registry) % len(ACCOUNT_COLORS)],  # type: ignore[arg-type]
                mode=self._mode,
                owner_attestation=attestation,
                created_at=at,
            )
        )


def _account_registry(
    config: AppConfig, mode: Mode, journal: Journal, clock: Clock, lm: LicenseManager | None
) -> AccountRegistry:
    """The accounts of this installation.  Every configured broker is an account; the licence decides how many may exist."""
    from bot.risk.state import JournalStateStore  # noqa: PLC0415

    def check(entries: Sequence[tuple[str, str]]) -> str | None:
        if lm is None:
            return None if mode is not Mode.LIVE else "LIVE needs a valid license"
        return lm.check_broker_count({broker for _, broker in entries}) or lm.check_accounts(
            entries
        )

    registry = AccountRegistry(
        JournalStateStore(journal, prefix="accounts."),
        mode=mode,
        license_check=check,
        now=clock.now,
    )
    registry.adopt_configured(config.brokers, base_currency=config.base_currency)
    only = config.brokers[0].name if len(config.brokers) == 1 else None
    pairs = [(s.id, s.broker or only) for s in config.strategies if s.enabled]
    registry.adopt_strategies((sid, account) for sid, account in pairs if account is not None)
    return registry


def _live_version_reader(
    versions: VersionRegistry | None,
) -> Callable[[str], tuple[str, Mapping[str, Decimal]] | None] | None:
    if versions is None:
        return None

    def read(strategy_id: str) -> tuple[str, Mapping[str, Decimal]] | None:
        live = versions.live(strategy_id)
        return (live.tag, live.params) if live is not None else None

    return read


def _bindings(
    config: AppConfig,
    adapters: Mapping[str, BrokerAdapter],
    versions: VersionRegistry | None,
    clock: Clock,
) -> tuple[list[StrategyBinding], dict[str, set[Timeframe]], dict[str, list[Instrument]]]:
    out: list[StrategyBinding] = []
    timeframes: dict[str, set[Timeframe]] = {name: set() for name in adapters}
    for s in config.strategies:
        if not s.enabled:
            continue
        broker = s.broker or (next(iter(adapters)) if len(adapters) == 1 else None)
        if broker is None or broker not in adapters:
            raise BuildError(
                f"strategy {s.id}: choose one of the configured brokers ({', '.join(adapters)})"
            )
        try:
            tf = Timeframe(s.timeframe)
        except ValueError:
            raise BuildError(f"strategy {s.id}: unknown timeframe {s.timeframe!r}") from None
        live = versions.live(s.id) if versions else None
        params = dict(live.params) if live else dict(s.params)
        try:
            strategy = create(s.id, params)
        except (KeyError, ValueError) as exc:
            raise BuildError(f"strategy {s.id}: {exc}") from exc
        if versions is not None and live is None:
            # BUG-043: the configured parameters are the first live version, so the learning loop
            # has an incumbent to optimise, compare against, demote and distil from
            first = versions.register(
                s.id,
                strategy.params,
                base_version=info(s.id).cls.version,
                origin="configuration",
                now=clock.now(),
                note="initial version from config.yaml",
            )
            live = versions.set_live(
                s.id, first.tag, by="setup", now=clock.now(), reason="initial version"
            )
        out.append(
            StrategyBinding(strategy, tuple(s.instruments), broker, live.tag if live else None)
        )
        timeframes[broker].add(tf)
    return out, timeframes, {name: [] for name in adapters}


def _contract(oms: OrderManager, key: str) -> tuple[Decimal, Decimal] | None:
    spec = oms.spec_for(key)
    return (spec.multiplier, spec.price_divisor) if spec is not None else None


def _enforce_license_tier(
    lm: LicenseManager,
    config: AppConfig,
    adapter_names: set[str],
    built: dict[str, Any],
    now: datetime | None = None,
) -> None:
    """Enforce tier restrictions at bot start-up in LIVE mode (G-20).

    Raises :class:`BuildError` for anything that violates the license so the operator learns about it
    before any orders are placed, not silently at the first entry.  PAPER is always unrestricted."""
    from bot.licensing.models import Feature  # noqa: PLC0415

    violations: list[str] = []

    # brokers are counted by adapter type; several accounts of one broker need multi-account
    entries = [(b.name, b.adapter) for b in config.brokers]
    adapters = {adapter for _, adapter in entries} or adapter_names
    reason = lm.check_broker_count(adapters, now)
    if reason:
        violations.append(reason)
    reason = lm.check_accounts(entries, now)
    if reason:
        violations.append(reason)

    # adapter types (wildcard "*" needs ALL_ADAPTERS; specific names must be listed)
    for name in sorted(adapters):
        r = lm.check_adapter(name, now)
        if r:
            violations.append(r)

    # strategies
    for s in config.strategies:
        if not lm.strategy_allowed(s.id, now):
            violations.append(
                f"strategy {s.id!r} requires Pro or above (not in this license's feature set)"
            )

    # learning loop
    if config.learning.get("enabled") and not lm.has_feature(Feature.LEARNING_LOOP, now):
        violations.append("the learning loop requires a Pro license; disable it or upgrade")

    # AI layer
    if config.ai.get("enabled") and not lm.has_feature(Feature.AI_LAYER, now):
        violations.append("the AI layer requires a Pro license; disable it or upgrade")

    if violations:
        raise BuildError(
            "License tier violation(s) in LIVE mode:\n" + "\n".join(f"  • {v}" for v in violations)
        )


def _make_fill_notify(notifier: Notifier) -> Callable[..., Awaitable[None]]:
    """Return a fill-notification hook for the OMS (G-18).

    Called after every applied fill; formats a one-line subject and a detail body and delivers it
    on every configured channel whose threshold is INFO or below.  A channel failure never reaches
    the order path (caught by ``OrderManager._deliver_fill_notify``)."""
    from bot.core.orders import Fill  # noqa: PLC0415 - local import avoids a circular dep in tests
    from bot.oms.store import OrderMeta  # noqa: PLC0415

    async def _notify(adapter: str, fill: Fill, order: Any, meta: OrderMeta) -> None:
        side = fill.side.value
        qty = format(fill.quantity, "f")
        price = format(fill.price, "f")
        key = fill.instrument_key.split(":")[-1]  # strip exchange prefix for readability
        subject = f"Fill: {side} {qty} {key} @ {price}"
        body_parts = [f"adapter: {adapter}", f"kind: {meta.kind}", f"strategy: {meta.strategy_id}"]
        if fill.fees is not None:
            body_parts.append(f"fee: {format(fill.fees.amount, 'f')} {fill.fees.currency}")
        if order is not None:
            total = format(order.request.quantity, "f")
            filled = format(order.filled_quantity, "f")
            if filled != total:
                body_parts.append(f"filled {filled}/{total}")
        await notifier.send(AlertLevel.INFO, subject, "\n".join(body_parts), code="oms.fill")

    return _notify


def _channels(
    config: AppConfig, secrets: SecretsProvider, http: httpx.AsyncClient
) -> list[Channel]:
    out: list[Channel] = []
    token = secrets.get("telegram_bot_token")
    if config.telegram.enabled and token is not None and config.telegram.allowed_user_ids:
        out.append(TelegramChannel(token, list(config.telegram.allowed_user_ids), http))
    mail = config.notifications.get("email")
    if isinstance(mail, dict) and mail.get("host"):
        out.append(
            EmailChannel(
                str(mail["host"]),
                int(mail.get("port", 587)),
                str(mail["sender"]),
                list(mail["recipients"]),
                username=mail.get("username"),
                password=secrets.get("smtp_password"),
            )
        )
    sms = config.notifications.get("sms")
    if isinstance(sms, dict) and sms.get("url"):
        out.append(
            SmsChannel(
                str(sms["url"]),
                dict(sms.get("body", {})),
                list(sms["recipients"]),
                http,
                token=secrets.get("sms_token"),
            )
        )
    return out


def _ai(
    config: AppConfig,
    secrets: SecretsProvider,
    plane: ControlPlane,
    clock: Clock,
    client: LlmClient | None,
) -> AiService | None:
    if not config.ai.get("enabled"):
        return None
    key = secrets.get("anthropic_api_key")
    if client is None and key is None:
        return None  # enabled but no key yet: the assistant stays off and says so
    settings = dict(config.ai)
    settings.pop("daily_summary_hour_utc", None)  # the runtime's, not the AI package's
    settings.pop("hamza", None)  # the Hamza desk's, read by build_app
    # DECISIONS 92: the AI-assisted swing strategy is reviewed by Claude unless the customer says otherwise
    settings.setdefault("review_strategies", ["ai_swing"])
    ai_config = AiConfig(**settings)
    return build_ai_service(
        ai_config, executor=ControlCommandExecutor(plane), clock=clock, api_key=(key.reveal if key else None),
        client=client, journal=plane.journal, secrets_in_use=[key.reveal()] if key else [],
        lessons_path=Path(config.data_dir) / "ai_lessons.db",  # BUG-045: lessons survive a restart
    )  # fmt: skip


def _desk_brains(
    config: AppConfig,
    secrets: SecretsProvider,
    ai: AiService | None,
    clock: Clock,
    client: LlmClient | None,
) -> dict[str, Brain]:
    """Both brains for the Hamza desk.  One without its key is listed, but cannot be picked."""
    settings = dict(config.ai.get("hamza") or {})
    rules = desk_rules(settings)
    brains: dict[str, Brain] = {}
    for name, (default_model, default_minutes) in BRAINS.items():
        chosen = name == rules.brain
        model = rules.model if chosen else default_model
        minutes = int(settings.get("every_minutes") or default_minutes)
        if name == "claude_code":
            if chosen or settings.get("claude_code") is True:  # off unless the owner sets it up
                brains[name] = _claude_code_brain(settings, clock, model, minutes, client)
            continue
        if name == "claude":
            label = "Claude"
            if ai is None:
                brains[name] = Brain(
                    name, label, model, minutes, missing="Add the secret anthropic_api_key."
                )
                continue
            base = ai.gateway.config
            paid = base.model_copy(update={"models": {**base.models, Role.PROPOSER: model}})
            paid.price_for(model)  # an unpriced model would dodge the daily cost cap
            g = ai.gateway
            gateway = AiGateway(g.client, paid, g.budget, g.scrubber, clock)
            brains[name] = Brain(name, label, model, minutes, TradeProposer(gateway), gateway)
            continue
        label = "Gemini free"
        key = secrets.get("gemini_api_key")
        if key is None and not (chosen and client is not None):
            brains[name] = Brain(
                name, label, model, minutes, missing="Add the secret gemini_api_key."
            )
            continue
        free = ModelPrice(input=Decimal(0), output=Decimal(0))  # set real prices if billed
        cfg = AiConfig(
            enabled=True,
            models={**DEFAULT_MODELS, Role.PROPOSER: model},
            prices={**DEFAULT_PRICES, model: free},
        )
        inner = client if client is not None else GeminiClient(cast(Any, key).reveal)
        meter = RequestMeter(clock, int(settings.get("free_requests_per_day") or 500))
        scrubber = Scrubber([key.reveal()] if key else [])
        # separate token counts, so chatting cannot use up what trading needs
        trading, chat = (
            AiGateway(
                MeteredClient(inner, meter, kind),
                cfg,
                TokenBudget(cfg, MemoryUsageStore()),
                scrubber,
                clock,
            )
            for kind in ("trading", "chat")
        )
        brains[name] = Brain(name, label, model, minutes, TradeProposer(trading), chat, meter)
    return brains


def _telegram(
    config: AppConfig,
    secrets: SecretsProvider,
    plane: ControlPlane,
    clock: Clock,
    http: httpx.AsyncClient,
    api: TelegramApi | None,
) -> TelegramBot | None:
    if not config.telegram.enabled or not config.telegram.allowed_user_ids:
        return None
    token = secrets.get("telegram_bot_token")
    if api is None:
        if token is None:
            return None
        api = HttpTelegramApi(token, http)
    return TelegramBot(
        plane, api, allowed_user_ids=frozenset(config.telegram.allowed_user_ids), clock=clock
    )


def _claude_code_brain(
    settings: Mapping[str, Any],
    clock: Clock,
    model: str,
    minutes: int,
    client: LlmClient | None,
) -> Brain:
    """Claude through the Claude Code installed on this machine, with Gemini standing by."""
    program = shutil.which(str(settings.get("claude_program") or "claude"))
    if program is None and client is None:
        return Brain(
            "claude_code",
            "Claude Code",
            model,
            minutes,
            missing="Install Claude Code on this machine and sign in.",
            fallback="gemini",
        )
    cli = ClaudeCliClient(
        clock,
        program=program or "claude",
        daily_limit=int(settings.get("claude_code_requests_per_day") or 100),
    )
    included = ModelPrice(input=Decimal(0), output=Decimal(0))  # part of the owner's plan
    cfg = AiConfig(
        enabled=True,
        models={**DEFAULT_MODELS, Role.PROPOSER: model},
        prices={**DEFAULT_PRICES, model: included},
    )
    gateway = AiGateway(
        client if client is not None else cli,
        cfg,
        TokenBudget(cfg, MemoryUsageStore()),
        Scrubber(),
        clock,
    )
    return Brain(
        "claude_code",
        "Claude Code",
        model,
        minutes,
        TradeProposer(gateway),
        gateway,
        fallback="gemini",
        warning=lambda: cli.warning,
    )


def _equity(accounts: AccountBook, base: str) -> Decimal:
    total = Decimal(0)
    for snap in accounts.snapshots({}):
        if snap.summary.equity.currency == base:
            total += snap.summary.equity.amount
    return total or Decimal(100_000)


def _reference_bars(bars: BarStore, oms: OrderManager, market: str) -> Sequence[Any]:
    for key, spec in oms.specs.items():
        if spec.instrument.exchange == market and bars.get(key):
            return bars.get(key)
    return ()


def _version() -> str:
    from importlib import metadata  # noqa: PLC0415

    try:
        return metadata.version("trading-bot")
    except metadata.PackageNotFoundError:
        return "unknown"

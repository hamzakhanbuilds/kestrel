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
import dataclasses
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import yaml

from bot.ai.client import LlmClient
from bot.ai.lessons import LessonStore
from bot.ai.proposer import MAX_BARS, ProposalInput, TradeProposer
from bot.backtest.engine import BacktestConfig
from bot.brokers.base import BrokerAdapter
from bot.brokers.paper import PaperBroker
from bot.brokers.registry import AdapterRegistry, default_registry
from bot.compliance.exporter import ComplianceExporterImpl
from bot.compliance.gate import ComplianceGate, ComplianceState
from bot.compliance.jurisdiction import apply_jurisdiction_defaults
from bot.core.clock import Clock, SystemClock, check_clock
from bot.core.config import DEFAULT_CONFIG_FILE, AppConfig
from bot.core.enums import Mode, Timeframe
from bot.core.journal import Journal
from bot.core.logging import configure_logging
from bot.core.market import Bar
from bot.core.secrets import SecretsProvider
from bot.data.events import LayeredEventCalendar
from bot.data.freshness import FreshnessGuard
from bot.data.fx import FXService
from bot.data.instrument_master import InstrumentMaster
from bot.interfaces.auth import (
    AuthConfig,
    AuthService,
    CredentialStore,
    TotpSecrets,
    UserTotp,
    login_for,
)
from bot.interfaces.brain_setup import BrainSetup
from bot.interfaces.connect import BrokerConnector
from bot.interfaces.control_socket import ControlServer, socket_path
from bot.interfaces.dashboard import (
    DashboardConfig,
    create_dashboard,
)
from bot.interfaces.hamza import DeskRules, HamzaDesk, desk_rules, training_cutoffs
from bot.interfaces.hamza_agent import Brain
from bot.interfaces.hamza_feed import FeedStore
from bot.interfaces.hamza_gate import GateStore, run_gate
from bot.interfaces.modes import (
    ModeController,
    ModeStore,
    OpenPositionInfo,
    StartupGate,
)
from bot.interfaces.notify import (
    Channel,
    Notifier,
    NotifierSink,
)
from bot.interfaces.preferences import PreferencesStore
from bot.interfaces.service import ControlPlane, StrategySwitchboard
from bot.interfaces.telegram import TelegramApi
from bot.interfaces.tickets import TradeTickets
from bot.learning.distill import Distiller
from bot.learning.loop import AllocationBook, LearningLoop
from bot.learning.optimizer import BacktestEvaluator
from bot.learning.promotion import PromotionPipeline
from bot.learning.regime import RegimeService
from bot.learning.store import LearningStore
from bot.learning.versions import VersionRegistry
from bot.licensing.manager import LicenseManager
from bot.licensing.models import Feature
from bot.markets.registry import RulePackRegistry, build_registry
from bot.oms import OmsConfig, OmsKillSwitch, OrderManager
from bot.oms.baskets import BasketManager
from bot.risk.alerts import AlertLevel
from bot.risk.ceilings import SellerCeilings
from bot.risk.keys import KeyProvider
from bot.risk.limits import profile_limits
from bot.risk.reporting import LimitUtilization
from bot.risk.signing import write_signed_limits
from bot.risk.system import RiskSystem
from bot.runtime.app_state import (
    ACCOUNT_REFRESH_SECONDS,
    FEED_HEARTBEAT_SECONDS,
    AdapterInstrumentSource,
    BuildError,
    StartResult,
)
from bot.runtime.context import ContextBuilder
from bot.runtime.correlation import BarCorrelations
from bot.runtime.credentials import credential_specs, secret_name
from bot.runtime.runner import StrategyRunner
from bot.runtime.shadow import ShadowRunner
from bot.runtime.state import AccountBook, BarStore, ClockState, QuoteBook
from bot.runtime.stores import stores_for
from bot.runtime.supervisor import Supervisor
from bot.runtime.trading_app import TradingApp
from bot.runtime.wiring import (
    _account_registry,
    _AccountSink,
    _ai,
    _alert,
    _bindings,
    _channels,
    _configure_heartbeats,
    _contract,
    _create_adapter,
    _desk_brains,
    _enforce_license_tier,
    _equity,
    _google_signin,
    _live_version_reader,
    _make_fill_notify,
    _public_ip,
    _reference_bars,
    _secrets,
    _telegram,
)
from bot.strategies.registry import info

__all__ = ["AdapterInstrumentSource", "BuildError", "StartResult", "TradingApp", "build_app"]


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
                built[b.name] = _create_adapter(b, reg, secrets, mode, data_dir, clock)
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
    training_cutoffs(desk_settings)  # a date that cannot be read stops the start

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

    async def backtester(asker: TradeProposer, model: str) -> dict[str, Any]:
        desk = plane.hamza
        assert desk is not None  # only a desk asks for a backtest
        cutoff = training_cutoffs(desk_settings).get(model)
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
        handle = oms.handle(desk.account)
        specs, history = [], {}
        for key in desk.instruments:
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

    def make_desk(brains: dict[str, Brain], rules: DeskRules) -> HamzaDesk:
        proposer = brains[rules.brain].proposer
        assert proposer is not None
        return HamzaDesk(
            plane=plane,
            proposer=proposer,
            market=market,
            instruments=list(desk_settings.get("instruments", [])),
            account=str(desk_settings.get("account") or next(iter(built))),
            feed=FeedStore(Path(config.data_dir) / "hamza_feed.jsonl"),
            gate=GateStore(Path(config.data_dir) / "hamza_gate.json"),
            backtester=backtester,
            lessons=ai.lessons if ai else LessonStore(Path(config.data_dir) / "ai_lessons.db"),
            rules=rules,
            brains=brains,
            live_autonomous=lambda: (
                license_manager is not None
                and license_manager.has_feature(Feature.AI_AUTONOMY, clock.now())
            ),
        )

    if brains and brains[desk_rules(desk_settings).brain].proposer is not None:
        plane.hamza = make_desk(brains, desk_rules(desk_settings))

    def apply_brain() -> None:
        """A model chosen on the dashboard starts working without a restart."""
        saved = yaml.safe_load(Path(DEFAULT_CONFIG_FILE).read_text(encoding="utf-8"))
        fresh = config.model_copy(update={"ai": saved["ai"]})
        settings = dict(fresh.ai["hamza"])
        rules = desk_rules(settings)
        found = _desk_brains(
            fresh, secrets, _ai(fresh, secrets, plane, clock, llm_client), clock, llm_client
        )
        if found[rules.brain].proposer is None:
            raise ValueError(found[rules.brain].missing)
        account = str(settings.get("account") or next(iter(built)))
        if account not in built:  # connected since the start: its adapter comes with a restart
            raise ValueError("that account is used after a restart")
        desk_settings.clear()
        desk_settings.update(settings)
        if plane.hamza is None:
            # a desk first set up here trades practice money until the bot has been restarted
            plane.hamza = make_desk(found, replace(rules, live=False))
        else:
            plane.hamza.reconfigure(
                found,
                rules,
                list(settings.get("instruments", [])),
                account,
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
        brain_setup = BrainSetup(
            config_path=Path(DEFAULT_CONFIG_FILE), write_secret=stores_for(config).write_secret,
            read_secret=secrets.get, now=clock.now, journal=journal, apply=apply_brain,
            blocked=lambda: plane.hamza.changing_blocked if plane.hamza else "",
        )  # fmt: skip
        dashboard = create_dashboard(
            plane,
            dashboard_auth,
            connector=connector,
            google=_google_signin(config.dashboard.google, secrets),
            brain_setup=brain_setup,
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
        control=ControlServer(plane, socket_path(data_dir), login_for=partial(login_for, CredentialStore(data_dir))), dashboard=dashboard, dashboard_auth=dashboard_auth,
        telegram=telegram, learning=learning, ai=ai, sleep=sleep, ntp=ntp, events=events,
        learning_history=learning_history,
        backup_passphrase=secrets.get("backup_passphrase"),
    )  # fmt: skip
    app.gate = StartupGate(mode_store, app.preflight_inputs, clock)
    app_holder["app"] = app
    return app

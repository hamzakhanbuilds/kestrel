"""Small helpers ``build_app`` uses to put the parts together.

Split out of ``bot.runtime.app``.
"""

from __future__ import annotations

import shutil
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import httpx

from bot.accounts import AccountRegistry
from bot.accounts.models import ACCOUNT_COLORS
from bot.ai.budget import MemoryUsageStore, TokenBudget
from bot.ai.claude_cli import ClaudeCliClient
from bot.ai.client import LlmClient
from bot.ai.compatible import OPENAI_URL, CompatibleClient
from bot.ai.config import (
    DEFAULT_EFFORT,
    DEFAULT_MODELS,
    DEFAULT_PRICES,
    AiConfig,
    ModelPrice,
    Role,
)
from bot.ai.gateway import AiGateway
from bot.ai.gemini import GeminiClient
from bot.ai.openrouter import FREE_ROUTER, OpenRouterClient, is_free
from bot.ai.proposer import TradeProposer
from bot.ai.providers import (
    NEEDS_ADDRESS,
    PROVIDERS,
    UNKNOWN_PRICE,
    XAI_URL,
    check_base_url,
    read_price,
)
from bot.ai.safety import Scrubber
from bot.ai.service import AiService, build_ai_service
from bot.brokers.base import BrokerAdapter
from bot.brokers.registry import AdapterRegistry
from bot.core.clock import Clock
from bot.core.config import AppConfig, BrokerSettings, GoogleSignInSettings, HeartbeatSettings
from bot.core.enums import Mode, Timeframe
from bot.core.instruments import Instrument
from bot.core.journal import Journal
from bot.core.logging import get_logger
from bot.core.secrets import (
    ChainSecrets,
    DockerSecrets,
    EnvSecrets,
    KeyringSecrets,
    SecretsProvider,
)
from bot.data.freshness import seconds_to_timedelta
from bot.interfaces.google_auth import GoogleSignIn
from bot.interfaces.hamza import BRAINS, desk_rules
from bot.interfaces.hamza_agent import Brain, MeteredClient, RequestMeter
from bot.interfaces.hamza_guard import PricedClient
from bot.interfaces.notify import (
    Channel,
    EmailChannel,
    Notifier,
    SmsChannel,
    TelegramChannel,
)
from bot.interfaces.service import ControlCommandExecutor, ControlPlane
from bot.interfaces.telegram import HttpTelegramApi, TelegramApi, TelegramBot
from bot.learning.versions import VersionRegistry
from bot.licensing.manager import LicenseManager
from bot.oms import OrderManager
from bot.oms.protection import STOP_HEARTBEAT
from bot.risk.alerts import AlertLevel
from bot.risk.heartbeat import HeartbeatRegistry
from bot.runtime.app_state import BuildError
from bot.runtime.credentials import build_adapter_kwargs
from bot.runtime.runner import StrategyBinding
from bot.runtime.state import AccountBook, BarStore
from bot.strategies.registry import create, info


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
_log = get_logger("runtime.wiring")


def _secrets(config: AppConfig) -> SecretsProvider:
    providers: list[SecretsProvider] = []
    for backend in config.secrets.backends:
        if backend == "env":
            providers.append(EnvSecrets())
        elif backend == "keyring":
            providers.append(KeyringSecrets(config.secrets.keyring_service))
        elif backend == "docker":
            providers.append(DockerSecrets(config.secrets.docker_secrets_dir))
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


# ------------------------------------------------------------------------------------ builder helpers
def _alert(clock: Clock, level: str, code: str, message: str) -> Any:
    from bot.risk.alerts import Alert  # noqa: PLC0415

    return Alert(AlertLevel(level), code, message, clock.now())


def _create_adapter(
    setting: BrokerSettings,
    reg: AdapterRegistry,
    secrets: SecretsProvider,
    mode: Mode,
    data_dir: Path,
    clock: Clock,
) -> BrokerAdapter:
    kwargs = build_adapter_kwargs(setting, reg, secrets)
    if setting.adapter == "perps_practice":  # its account is kept with the bot's other data
        kwargs.setdefault("state_file", str(data_dir / f"practice-{setting.name}.json"))
        kwargs["clock"] = clock  # it stamps the prices it polls, so it must share the bot's clock
    if setting.paper is not None:
        kwargs["paper"] = setting.paper
    adapter = reg.create_for_mode(setting.adapter, mode, **kwargs)
    if setting.adapter == "perps_practice":
        adapter.name = setting.name  # orders, accounts and the desk find it by the configured name
    return adapter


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
    connected: Mapping[str, Any] = settings.get("connected") or {}
    price = read_price(settings.get("price_per_million"))  # for the chosen model only
    for name, (default_model, default_minutes) in BRAINS.items():
        chosen = name == rules.brain
        saved = connected.get(name)  # what was entered when this one was connected
        model = rules.model if chosen else str((saved or {}).get("model") or default_model)
        minutes = int(settings.get("every_minutes") or default_minutes)
        if name in ("openai", "xai", "openrouter", "local", "custom"):
            if chosen or saved:  # only listed when the owner has set it up
                brains[name] = _own_key_brain(
                    config,
                    secrets,
                    settings if chosen else dict(saved or {}),
                    clock,
                    name,
                    model,
                    minutes,
                    client,
                )
            continue
        if name == "claude_code":
            # off unless the owner sets it up
            if chosen or saved or settings.get("claude_code") is True:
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
            update: dict[str, Any] = {"models": {**base.models, Role.PROPOSER: model}}
            g = ai.gateway
            inner_claude = g.client
            used = price if chosen else None
            if used is None and model not in base.prices:
                used = UNKNOWN_PRICE  # an unpriced model would dodge the daily cost cap
            if used is not None:
                update["prices"] = {**base.prices, model: used}
                inner_claude = PricedClient(g.client, used)
            if "haiku" in model:  # Haiku takes no effort setting
                update["effort"] = {**base.effort, Role.PROPOSER: None}
            paid = base.model_copy(update=update)
            gateway = AiGateway(inner_claude, paid, g.budget, g.scrubber, clock)
            brains[name] = Brain(name, label, model, minutes, TradeProposer(gateway), gateway)
            continue
        label = "Gemini free"
        key = secrets.get("gemini_api_key")
        if key is None and not (chosen and client is not None):
            brains[name] = Brain(
                name, label, model, minutes, missing="Add the secret gemini_api_key."
            )
            continue
        # free unless the owner says what the key is billed
        free = (price if chosen else None) or ModelPrice(input=Decimal(0), output=Decimal(0))
        cfg = AiConfig(
            enabled=True,
            models={**DEFAULT_MODELS, Role.PROPOSER: model},
            prices={**DEFAULT_PRICES, model: free},
        )
        inner: LlmClient = client if client is not None else GeminiClient(cast(Any, key).reveal)
        if chosen and price is not None:
            inner = PricedClient(inner, price)
        # when OpenRouter is the chosen brain it is not also the stand-in
        stand_in = (
            None
            if rules.brain == "openrouter"
            else _openrouter_brain(config, secrets, settings, clock, minutes)
        )
        if stand_in is not None:
            brains[stand_in.key] = stand_in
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
        brains[name] = Brain(
            name,
            label,
            model,
            minutes,
            TradeProposer(trading),
            chat,
            meter,
            fallback="" if rules.brain == "openrouter" else "openrouter",
        )
    return brains


def _google_signin(settings: GoogleSignInSettings, secrets: SecretsProvider) -> GoogleSignIn | None:
    """``None`` while Google sign-in is off, or on without its client secret (password sign-in works either way)."""
    if not settings.enabled:
        return None
    secret = secrets.get("google_client_secret")
    if secret is None:
        _log.warning("google_signin_off", reason="no google_client_secret: run `bot google secret`")
        return None
    return GoogleSignIn(
        settings.client_id, secret, settings.public_url, app_redirect=settings.app_redirect
    )


def _own_key_brain(
    config: AppConfig,
    secrets: SecretsProvider,
    settings: Mapping[str, Any],
    clock: Clock,
    name: str,
    model: str,
    minutes: int,
    client: LlmClient | None,
) -> Brain:
    """The model the owner named, on their own key: OpenAI, OpenRouter or a compatible service."""
    provider = PROVIDERS[name]
    key = secrets.get(provider.secret)
    if key is None and provider.key_needed and client is None:
        return Brain(
            name, provider.label, model, minutes, missing=f"Add the secret {provider.secret}."
        )
    price = read_price(settings.get("price_per_million"))
    reveal = key.reveal if key is not None else None
    inner: LlmClient
    if client is not None:
        inner = client
    elif name == "openrouter":  # it says what each answer cost
        inner = OpenRouterClient(cast(Any, reveal))
    else:
        base_url = XAI_URL if name == "xai" else OPENAI_URL
        if name in NEEDS_ADDRESS:
            base_url = check_base_url(str(settings.get("base_url") or ""))
        inner = CompatibleClient(reveal, base_url=base_url, label=provider.label)
    free = ModelPrice(input=Decimal(0), output=Decimal(0))
    price = price or (free if name == "local" else UNKNOWN_PRICE)  # your own computer is free
    if name != "openrouter":
        inner = PricedClient(inner, price)
    extra: dict[str, Any] = {}
    if config.ai.get("daily_cost_cap_usd") is not None:
        extra["daily_cost_cap_usd"] = config.ai["daily_cost_cap_usd"]
    cfg = AiConfig(
        enabled=True,
        models={**DEFAULT_MODELS, Role.PROPOSER: model},
        effort={**DEFAULT_EFFORT, Role.PROPOSER: None},
        prices={**DEFAULT_PRICES, model: price},
        **extra,
    )
    scrubber = Scrubber([key.reveal()] if key else [])
    trading, chat = (
        AiGateway(inner, cfg, TokenBudget(cfg, MemoryUsageStore()), scrubber, clock)
        for _ in ("trading", "chat")  # chatting cannot use up what trading needs
    )
    return Brain(name, provider.label, model, minutes, TradeProposer(trading), chat)


def _openrouter_brain(
    config: AppConfig,
    secrets: SecretsProvider,
    settings: Mapping[str, Any],
    clock: Clock,
    minutes: int,
) -> Brain | None:
    """The stand-in for Gemini.  Present only when its key has been added."""
    key = secrets.get("openrouter_api_key")
    if key is None:
        return None
    model = str(settings.get("openrouter_model") or FREE_ROUTER)
    paid = not is_free(model)
    if paid and settings.get("openrouter_paid") is not True:
        raise ValueError(
            "ai.hamza.openrouter_model costs money: add ai.hamza.openrouter_paid: true to allow it"
        )
    extra: dict[str, Any] = {}
    if config.ai.get("daily_cost_cap_usd") is not None:
        extra["daily_cost_cap_usd"] = config.ai["daily_cost_cap_usd"]
    cfg = AiConfig(
        enabled=True,
        models={**DEFAULT_MODELS, Role.PROPOSER: model},
        # the client reports what each answer cost; this entry only lets the model be looked up
        prices={**DEFAULT_PRICES, model: ModelPrice(input=Decimal(0), output=Decimal(0))},
        **extra,
    )
    gateway = AiGateway(
        OpenRouterClient(key.reveal),
        cfg,
        TokenBudget(cfg, MemoryUsageStore()),
        Scrubber([key.reveal()]),
        clock,
    )
    return Brain(
        "openrouter",
        "OpenRouter",
        model,
        minutes,
        TradeProposer(gateway),
        stand_in=True,
        paid=paid,
    )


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

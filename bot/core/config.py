"""Layered, validated configuration (SPEC §1, §14).

Precedence, lowest to highest:  built-in defaults  ->  ``config.yaml``  ->  environment variables.

* The shipped default is ``mode: live``; ``mode: paper`` switches the whole system to paper.
* Each mode gets its own database file / database and its own client-order-ID namespace, so
  paper and live state can never mix (bug class #28).
* Secrets never live in config files: the loader rejects secret-looking keys in ``config.yaml``
  and secret values are only read from env / OS keychain / Docker secrets (see ``secrets.py``).
* Environment overrides use ``BOT__SECTION__KEY=value`` (double underscore nests), for example
  ``BOT__MODE=paper`` or ``BOT__MARKET_DATA__STALE_QUOTE_SECONDS=3``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from bot.core.currency import CurrencyCode
from bot.core.dataio import load_yaml, parse_json
from bot.core.enums import Mode
from bot.core.secrets import Secret, is_sensitive_key
from bot.core.types import PosDec

__all__ = [
    "AppConfig",
    "BrokerSettings",
    "ClockConfig",
    "ConfigError",
    "DashboardSettings",
    "DatabaseBackend",
    "DatabaseConfig",
    "GoogleSignInSettings",
    "LoggingConfig",
    "MarketDataConfig",
    "RetentionConfig",
    "RulesConfig",
    "SecretsConfig",
    "StrategySettings",
    "TelegramSettings",
    "TelemetrySettings",
    "load_config",
]

ENV_PREFIX = "BOT__"
DEFAULT_CONFIG_FILE = "config.yaml"


class ConfigError(ValueError):
    """The configuration is invalid or unsafe."""


class _Section(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class DatabaseBackend(StrEnum):
    SQLITE = "sqlite"
    POSTGRESQL = "postgresql"


class DatabaseConfig(_Section):
    backend: DatabaseBackend = DatabaseBackend.SQLITE
    # PostgreSQL: SQLAlchemy URL containing "{mode}" so each mode gets its own database, e.g.
    # postgresql+psycopg://bot@db-host/bot_{mode}.  It may embed a password, so it is a Secret
    # and is supplied through the environment, never the YAML file.
    postgres_url_template: Secret | None = None
    sqlite_synchronous: Literal["FULL", "NORMAL"] = "FULL"  # FULL = fsync every commit

    @model_validator(mode="after")
    def _postgres_needs_template(self) -> Self:
        if self.backend is DatabaseBackend.POSTGRESQL:
            template = self.postgres_url_template
            if template is None or "{mode}" not in template.reveal():
                raise ValueError(
                    "postgresql backend needs postgres_url_template containing '{mode}' "
                    "so that live/paper/backtest/shadow never share a database"
                )
        return self


class LoggingConfig(_Section):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    json_format: bool = True
    to_file: bool = True
    log_dir: Path = Path("logs")
    max_file_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)
    backup_count: int = Field(default=10, ge=1)
    retention_days: int = Field(default=30, ge=1)


class BackupSettings(_Section):
    """Encrypted database backups (G-02); the passphrase is the secret ``backup_passphrase``."""

    enabled: bool = False
    hour_utc: int = Field(default=3, ge=0, le=23)
    keep: int = Field(default=14, ge=1)
    directory: Path | None = None  # default: <data_dir>/backups


class RetentionConfig(_Section):
    # India's retail algo framework requires audit logs for 5 years; this is the default floor.
    audit_retention_days: int = Field(default=1825, ge=30)
    min_free_disk_mb: int = Field(default=1024, ge=1)
    min_free_disk_percent: PosDec = Decimal(5)
    max_db_size_mb: int | None = Field(default=None, ge=1)


class MarketDataConfig(_Section):
    stale_quote_seconds: PosDec = Decimal(5)
    stale_quote_overrides: dict[str, PosDec] = Field(default_factory=dict)  # by exchange code
    future_quote_tolerance_seconds: PosDec = Decimal(2)
    fx_stale_seconds: PosDec = Decimal(60)
    instrument_master_max_age_hours: PosDec = Decimal(24)
    cache_dir: Path = Path("data/market_cache")


class ClockConfig(_Section):
    ntp_servers: tuple[str, ...] = ("time.cloudflare.com", "pool.ntp.org", "time.google.com")
    max_drift_ms: PosDec = Decimal(500)
    recheck_interval_seconds: int = Field(default=3600, ge=60)


class HeartbeatSettings(_Section):
    """System heartbeats (SPEC §8.3): a missing heartbeat blocks new orders; a prolonged outage
    alerts and, if enabled here, flattens the book through the kill switch (re-arm needs 2FA)."""

    # None: six times each component's allowed silence
    prolonged_after_seconds: PosDec | None = None
    # components whose prolonged outage flattens the book: "feed" (market data), "broker" (any
    # adapter connection), "stops" (the synthetic stop manager), "oms" (the order system's cycle)
    auto_flatten: frozenset[Literal["feed", "broker", "stops", "oms"]] = frozenset()


class RiskDataSettings(_Section):
    """What the exposure checks need from the customer (SPEC §8.3 checks 6 and 13)."""

    # instrument key -> sector or cluster, e.g. {"XNSE:HDFCBANK": "banks"}; unlisted = unknown
    sectors: dict[str, str] = Field(default_factory=dict)
    correlation_lookback_bars: int = Field(default=60, ge=10, le=1000)
    correlation_min_returns: int = Field(default=20, ge=5, le=1000)


class RulesConfig(_Section):
    # Directory with locally refreshed rule data; bundled defaults are used when absent.
    rules_dir: Path | None = None
    max_data_age_days: int = Field(default=7, ge=1)


class SecretsConfig(_Section):
    backends: tuple[Literal["env", "keyring", "docker"], ...] = ("env", "keyring")
    keyring_service: str = "trading-bot"
    docker_secrets_dir: Path = Path("/run/secrets")


class BrokerSettings(_Section):
    """One broker connection.  Credentials are never here: they come from the secrets chain."""

    name: str = Field(
        pattern=r"^[a-z0-9][a-z0-9_\-:]{0,31}$"
    )  # the label used in orders, logs and the dashboard
    adapter: str  # a name in the adapter registry: alpaca, zerodha, ibkr, ccxt ...
    account_id: str | None = (
        None  # the live preflight refuses to start if the connected account differs
    )
    paper: bool | None = None  # None: derived from the mode
    instruments: tuple[
        str, ...
    ] = ()  # instrument keys (EXCHANGE:SYMBOL) traded through this broker
    static_ip: str | None = None  # the whitelisted public IP, where the broker requires one (India)
    options: dict[str, str] = Field(default_factory=dict)  # adapter-specific, non-secret


class StrategySettings(_Section):
    id: str
    enabled: bool = True
    params: dict[str, Decimal] = Field(default_factory=dict)  # overrides of the strategy's defaults
    instruments: tuple[str, ...] = ()
    broker: str | None = None  # a BrokerSettings.name; defaults to the only broker
    timeframe: str = "1d"


class GoogleSignInSettings(_Section):
    """Sign in with Google, off by default.  The client secret is stored as a secret, not here."""

    enabled: bool = False
    client_id: str = ""
    # the https address you open the dashboard at, e.g. https://mac.tailnet.ts.net:8444
    public_url: str = ""
    app_redirect: str = "kestrel://signin"  # where a native app is sent back to

    @model_validator(mode="after")
    def complete(self) -> GoogleSignInSettings:
        if not self.enabled:
            return self
        url = urlsplit(self.public_url)
        https = url.scheme == "https" and bool(url.netloc) and url.path in ("", "/")
        if not self.client_id or not https:
            raise ValueError(
                "dashboard.google needs client_id and public_url (https://host[:port])"
            )
        if url.query or url.fragment or "@" in url.netloc:
            raise ValueError("dashboard.google.public_url must be only https://host[:port]")
        scheme = self.app_redirect.partition("://")[0]
        if scheme in ("", "http", "https") or "?" in self.app_redirect:
            raise ValueError(
                "dashboard.google.app_redirect must be an app's own scheme, e.g. kestrel://signin"
            )
        return self


class DashboardSettings(_Section):
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = Field(default=8443, ge=1, le=65535)
    tls_cert: Path | None = None
    tls_key: Path | None = None
    ip_allowlist: tuple[str, ...] = ()
    trusted_proxies: tuple[str, ...] = ()
    allow_insecure_loopback: bool = False  # development only: plain HTTP, loopback only
    google: GoogleSignInSettings = Field(default_factory=GoogleSignInSettings)


class TelegramSettings(_Section):
    enabled: bool = False
    allowed_user_ids: tuple[int, ...] = ()
    daily_report_hour_utc: int | None = Field(default=None, ge=0, le=23)


class TelemetrySettings(_Section):
    """Opt-in only: nothing is sent unless ``enabled`` and an https ``endpoint`` are both set."""

    enabled: bool = False
    endpoint: str | None = None
    interval_hours: int = Field(default=24, ge=1, le=168)


class IndiaCompliance(_Section):
    """SEBI retail algo framework: every algo order carries an Algo-ID (since 1 April 2026)."""

    # strategy id -> the broker-assigned Algo-ID ("*" covers every strategy)
    algo_ids: dict[str, str] = Field(default_factory=dict)
    # account id -> its own strategy -> Algo-ID map (used before the map above)
    account_algo_ids: dict[str, dict[str, str]] = Field(default_factory=dict)
    require_algo_id: bool = True
    # self-registration applies from 10 orders per second per exchange: stay below it
    ops_per_second: int = Field(default=8, ge=1, le=9)


class UsCompliance(_Section):
    """FINRA's intraday-margin standard replaced the pattern-day-trader rule (June 2026)."""

    min_margin_equity: PosDec = Decimal(
        2000
    )  # minimum equity for a margin account that uses leverage
    # a broker not yet on the new standard (deadline 20 Oct 2027) may still enforce the old rule
    legacy_pdt: bool = False
    legacy_pdt_equity: PosDec = Decimal(25_000)


class EuUkCompliance(_Section):
    """Retail product eligibility (PRIIPs/KID): a blocklist plus what broker rejects tell us."""

    product_blocklist: tuple[str, ...] = ()  # instrument keys (EXCHANGE:SYMBOL) or bare symbols
    eligibility_reject_phrases: tuple[str, ...] = (
        "not eligible",
        "retail",
        "priips",
        "key information document",
        "kid ",
        "restricted product",
        "professional clients",
    )


class RestrictedMarketsCompliance(_Section):
    """Markets where a position cannot be protected on its entry day (no day trading)."""

    allow: tuple[str, ...] = ()  # exchange codes the customer has explicitly enabled


class ComplianceSettings(_Section):
    india: IndiaCompliance = Field(default_factory=IndiaCompliance)
    us: UsCompliance = Field(default_factory=UsCompliance)
    eu_uk: EuUkCompliance = Field(default_factory=EuUkCompliance)
    restricted: RestrictedMarketsCompliance = Field(default_factory=RestrictedMarketsCompliance)


class AppConfig(_Section):
    """Root configuration.  ``mode`` defaults to LIVE; preflight (Task 4) gates real trading."""

    mode: Mode = Mode.LIVE
    base_currency: CurrencyCode = "USD"
    jurisdiction: str | None = None  # customer's ISO country code, e.g. "IN", "US"
    data_dir: Path = Path("data")
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    retention: RetentionConfig = Field(default_factory=RetentionConfig)
    backup: BackupSettings = Field(default_factory=BackupSettings)
    market_data: MarketDataConfig = Field(default_factory=MarketDataConfig)
    clock: ClockConfig = Field(default_factory=ClockConfig)
    heartbeats: HeartbeatSettings = Field(default_factory=HeartbeatSettings)
    risk_data: RiskDataSettings = Field(default_factory=RiskDataSettings)
    rules: RulesConfig = Field(default_factory=RulesConfig)
    secrets: SecretsConfig = Field(default_factory=SecretsConfig)
    brokers: tuple[BrokerSettings, ...] = ()
    strategies: tuple[StrategySettings, ...] = ()
    dashboard: DashboardSettings = Field(default_factory=DashboardSettings)
    telegram: TelegramSettings = Field(default_factory=TelegramSettings)
    telemetry: TelemetrySettings = Field(default_factory=TelemetrySettings)
    seller_jurisdictions: tuple[str, ...] = ()  # from the license; compliance hooks read it
    compliance: ComplianceSettings = Field(default_factory=ComplianceSettings)
    # sections validated by the package that owns them (bot.ai, bot.learning, bot.interfaces.notify)
    ai: dict[str, Any] = Field(default_factory=dict)
    learning: dict[str, Any] = Field(default_factory=dict)
    notifications: dict[str, Any] = Field(default_factory=dict)

    @field_validator("jurisdiction")
    @classmethod
    def _jurisdiction(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip().upper()
        if len(v) != 2 or not v.isalpha():
            raise ValueError("jurisdiction must be a 2-letter ISO country code")
        return v

    # ------------------------------------------------------------------ per-mode isolation
    def db_path(self, mode: Mode | None = None) -> Path:
        """SQLite file for ``mode`` (``data/live.db``, ``data/paper.db`` ...)."""
        return self.data_dir / f"{(mode or self.mode).value}.db"

    def database_url(self, mode: Mode | None = None) -> str:
        """SQLAlchemy URL for the journal of ``mode``; always distinct per mode."""
        mode = mode or self.mode
        if self.database.backend is DatabaseBackend.SQLITE:
            return f"sqlite:///{self.db_path(mode).resolve()}"
        template = self.database.postgres_url_template
        assert template is not None  # guaranteed by DatabaseConfig validation
        return template.reveal().format(mode=mode.value)

    def stale_quote_seconds_for(self, exchange: str) -> Decimal:
        return self.market_data.stale_quote_overrides.get(
            exchange.upper(), self.market_data.stale_quote_seconds
        )


# ---------------------------------------------------------------------- loading
def _deep_merge(base: dict[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in extra.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _reject_secrets_in_file(node: Any, path: str = "") -> None:
    """Secrets must come from env/keychain/Docker secrets, never from ``config.yaml``."""
    if isinstance(node, Mapping):
        for key, value in node.items():
            here = f"{path}.{key}" if path else str(key)
            if is_sensitive_key(str(key)) and value not in (None, ""):
                raise ConfigError(
                    f"config file key '{here}' looks like a secret. Secrets must not be stored "
                    "in config files; use an environment variable, the OS keychain or a "
                    "Docker secret."
                )
            _reject_secrets_in_file(value, here)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _reject_secrets_in_file(item, f"{path}[{index}]")


def _parse_env_value(raw: str) -> Any:
    stripped = raw.strip()
    if stripped[:1] in ("[", "{"):
        return parse_json(stripped)
    return raw


def _env_layer(env: Mapping[str, str]) -> dict[str, Any]:
    layer: dict[str, Any] = {}
    for name, raw in env.items():
        if not name.startswith(ENV_PREFIX):
            continue
        parts = [p.lower() for p in name[len(ENV_PREFIX) :].split("__") if p]
        if not parts:
            continue
        cursor = layer
        for part in parts[:-1]:
            nxt = cursor.setdefault(part, {})
            if not isinstance(nxt, dict):
                raise ConfigError(f"conflicting environment overrides near {name}")
            cursor = nxt
        cursor[parts[-1]] = _parse_env_value(raw)
    return layer


def load_config(
    path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> AppConfig:
    """Build the configuration: defaults -> YAML file -> environment -> ``overrides`` (tests).

    ``path`` defaults to ``config.yaml`` in the working directory if that file exists.  An
    explicitly supplied path must exist.  Unknown keys are errors, so typos cannot silently
    leave a safety setting at its default.
    """
    data: dict[str, Any] = {}
    file_path = Path(path) if path is not None else Path(DEFAULT_CONFIG_FILE)
    if file_path.exists():
        loaded = load_yaml(file_path)
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, dict):
            raise ConfigError(f"{file_path} must contain a mapping at the top level")
        _reject_secrets_in_file(loaded)
        data = _deep_merge(data, loaded)
    elif path is not None:
        raise ConfigError(f"config file not found: {file_path}")

    data = _deep_merge(data, _env_layer(os.environ if env is None else env))
    if overrides:
        data = _deep_merge(data, overrides)
    try:
        return AppConfig.model_validate(data)
    except ValueError as exc:
        raise ConfigError(f"invalid configuration: {exc}") from exc

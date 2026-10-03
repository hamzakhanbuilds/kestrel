"""TradingView alert receiver.

Facts from TradingView's webhook documentation (checked when this was written): POST only, JSON
if the message is valid JSON else text/plain, ports 80/443 only, the request is cancelled after
**three seconds**, alerts come from four published IP addresses, and **no custom headers or request
signing are offered**.  The design follows from that:

* **Two ways to authenticate.**  ``hmac``: a relay or script you control signs
  ``"<timestamp>.<body>"`` with HMAC-SHA256 and sends ``X-Signature: sha256=<hex>`` and
  ``X-Timestamp``.  ``passphrase``: because TradingView itself cannot sign, the secret travels in
  the alert body (over TLS) and is compared in constant time.  The passphrase mode is weaker (anyone
  who sees the body can reuse the secret) so it also requires a fresh timestamp, a unique alert id
  and the source-IP allowlist, and the HMAC mode is preferred whenever you can put a relay in front.
* **Replay protection.**  Every alert carries a timestamp and a unique id.  Alerts older than
  ``max_skew`` or from the future are refused; an id seen before is refused; alerts stamped before
  this process started are refused (so a capture replayed after a restart cannot work).
* **Alerts are proposals, never orders.**  The receiver turns a valid alert into a ``Signal`` (with
  a mandatory stop) and hands it to a sink; the Risk Engine decides.  Only symbols on the allowlist
  and strategies on the allowlist are accepted.  Exits become ``ExitRequest`` objects.
* **Fast.**  Handling is pure and non-blocking (no I/O); the sink must only enqueue.
* **Quiet failure.**  Every authentication failure returns the same 401 body so the endpoint is not
  an oracle for which check failed; the reason is logged without the secret.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from bot.core.dataio import parse_json
from bot.core.enums import Side
from bot.core.instruments import InstrumentSpec
from bot.core.orders import Signal

__all__ = [
    "TRADINGVIEW_IPS",
    "AuthMode",
    "ExitRequest",
    "ReplayCache",
    "WebhookConfig",
    "WebhookReceiver",
    "WebhookResult",
    "sign",
]

log = logging.getLogger(__name__)

TRADINGVIEW_IPS = ("52.89.214.238", "34.212.75.30", "54.218.53.128", "52.32.178.7")
_MAX_BODY = 4096
_UNAUTHORISED = "unauthorised"


class AuthMode(StrEnum):
    HMAC = "hmac"
    PASSPHRASE = "passphrase"  # noqa: S105 - a mode name, not a secret


@dataclass(frozen=True)
class ExitRequest:
    instrument_key: str
    strategy_id: str
    reason: str
    alert_id: str


@dataclass(frozen=True)
class WebhookResult:
    status: int
    message: str
    signal: Signal | None = None
    exit: ExitRequest | None = None

    @property
    def accepted(self) -> bool:
        return self.status == 200


@dataclass
class WebhookConfig:
    secret: bytes
    mode: AuthMode = AuthMode.HMAC
    symbols: Mapping[str, InstrumentSpec] = field(default_factory=dict)  # alert symbol -> spec
    strategies: frozenset[str] = frozenset()  # allowed alert strategy names
    allowed_ips: tuple[str, ...] = TRADINGVIEW_IPS  # empty tuple disables the check (relay setups)
    max_skew: timedelta = timedelta(seconds=60)
    max_per_minute: int = 30
    strategy_version: str = "tv-1"

    def __post_init__(self) -> None:
        if len(self.secret) < 16:
            raise ValueError("webhook secret must be at least 16 bytes")
        if not self.symbols or not self.strategies:
            raise ValueError("configure at least one allowed symbol and strategy (fail closed)")


class ReplayCache:
    """Remembers recent alert ids for at least twice the allowed clock skew."""

    def __init__(self, ttl: timedelta, capacity: int = 10_000) -> None:
        self._ttl, self._capacity = ttl, capacity
        self._seen: OrderedDict[str, datetime] = OrderedDict()

    def check_and_add(self, alert_id: str, now: datetime) -> bool:
        """True if new (and now recorded); False if already seen."""
        while self._seen:
            oldest, at = next(iter(self._seen.items()))
            if now - at > self._ttl or len(self._seen) >= self._capacity:
                del self._seen[oldest]
            else:
                break
        if alert_id in self._seen:
            return False
        self._seen[alert_id] = now
        return True


def sign(secret: bytes, timestamp: str, body: bytes) -> str:
    """The ``X-Signature`` value for ``body`` stamped ``timestamp``."""
    mac = hmac.new(secret, timestamp.encode() + b"." + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def _parse_ts(value: Any) -> datetime | None:
    try:
        if isinstance(value, Decimal | int):
            return datetime.fromtimestamp(float(value), UTC)
        text = str(value).strip()
        if text.replace(".", "", 1).isdigit():
            return datetime.fromtimestamp(float(text), UTC)
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else None  # naive time is ambiguous: refuse
    except (ValueError, OverflowError, OSError):
        return None


class WebhookReceiver:
    def __init__(
        self,
        config: WebhookConfig,
        sink: Callable[[WebhookResult], None],
        *,
        started_at: datetime,
    ) -> None:
        self.config = config
        self._sink = sink
        self._started_at = started_at
        self._replay = ReplayCache(config.max_skew * 2 + timedelta(seconds=5))
        self._recent: list[datetime] = []

    # ------------------------------------------------------------------ entry point
    def handle(
        self, *, body: bytes, headers: Mapping[str, str], remote_ip: str, now: datetime
    ) -> WebhookResult:
        result = self._handle(body, {k.lower(): v for k, v in headers.items()}, remote_ip, now)
        if result.accepted:
            self._sink(result)
        return result

    def _reject(self, status: int, message: str, why: str) -> WebhookResult:
        log.warning("webhook rejected: %s", why)  # never includes the body or the secret
        return WebhookResult(status, message)

    def _handle(
        self, body: bytes, headers: Mapping[str, str], remote_ip: str, now: datetime
    ) -> WebhookResult:
        cfg = self.config
        if not self._ip_ok(remote_ip):
            return self._reject(403, "forbidden", f"source ip {remote_ip} not allowed")
        if len(body) > _MAX_BODY:
            return self._reject(413, "too large", "body too large")
        if not self._rate_ok(now):
            return self._reject(429, "slow down", "rate limit")
        data = self._decode(body)
        if data is None:
            return self._reject(400, "bad request", "not a JSON object")
        if cfg.mode is AuthMode.HMAC:
            ok = self._hmac_ok(body, headers, now)
        else:
            ok = self._passphrase_ok(data)
        if not ok:
            return self._reject(401, _UNAUTHORISED, f"authentication failed ({cfg.mode.value})")
        return self._to_result(data, now)

    # ------------------------------------------------------------------ checks
    def _ip_ok(self, remote_ip: str) -> bool:
        if not self.config.allowed_ips:
            return True
        try:
            ip = ipaddress.ip_address(remote_ip)
        except ValueError:
            return False
        return any(ip == ipaddress.ip_address(allowed) for allowed in self.config.allowed_ips)

    def _rate_ok(self, now: datetime) -> bool:
        self._recent = [t for t in self._recent if now - t < timedelta(minutes=1)]
        if len(self._recent) >= self.config.max_per_minute:
            return False
        self._recent.append(now)
        return True

    @staticmethod
    def _decode(body: bytes) -> dict[str, Any] | None:
        try:
            data = parse_json(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _hmac_ok(self, body: bytes, headers: Mapping[str, str], now: datetime) -> bool:
        ts, given = headers.get("x-timestamp", ""), headers.get("x-signature", "")
        if not ts or not given:
            return False
        expected = sign(self.config.secret, ts, body)
        return hmac.compare_digest(expected.encode(), given.encode())

    def _passphrase_ok(self, data: Mapping[str, Any]) -> bool:
        given = data.get("passphrase")
        if not isinstance(given, str):
            return False
        return hmac.compare_digest(given.encode(), self.config.secret)

    # ------------------------------------------------------------------ alert -> signal
    def _to_result(self, data: Mapping[str, Any], now: datetime) -> WebhookResult:
        cfg = self.config
        alert_id, strategy = data.get("id"), data.get("strategy")
        symbol, action = data.get("symbol"), str(data.get("action", "")).lower()
        when = _parse_ts(data.get("ts"))
        if not isinstance(alert_id, str) or not alert_id.strip() or len(alert_id) > 128:
            return self._reject(400, "bad request", "missing alert id")
        if when is None:
            return self._reject(400, "bad request", "missing or unreadable timestamp")
        if abs(now - when) > cfg.max_skew:
            return self._reject(400, "stale", f"timestamp outside {cfg.max_skew} of server time")
        if when < self._started_at:
            return self._reject(400, "stale", "alert predates this process")
        if strategy not in cfg.strategies:
            return self._reject(400, "bad request", "strategy not allowed")
        spec = cfg.symbols.get(symbol) if isinstance(symbol, str) else None
        if spec is None:
            return self._reject(400, "bad request", "symbol not allowed")
        if not self._replay.check_and_add(alert_id, now):
            return self._reject(409, "duplicate", "replayed alert id")
        strategy_id = f"tradingview:{strategy}"
        if action in ("exit", "close", "flat"):
            return WebhookResult(
                200,
                "accepted",
                exit=ExitRequest(spec.key, strategy_id, "tradingview exit", alert_id),
            )
        side = {"buy": Side.BUY, "long": Side.BUY, "sell": Side.SELL, "short": Side.SELL}.get(
            action
        )
        if side is None:
            return self._reject(400, "bad request", "unknown action")
        stop, target = data.get("stop"), data.get("target")
        if not isinstance(stop, Decimal | int | str):
            return self._reject(400, "bad request", "an alert without a stop is refused")
        try:
            stop_price = Decimal(str(stop))
            target_price = Decimal(str(target)) if target not in (None, "") else None
            if not stop_price.is_finite() or stop_price <= 0:
                raise ValueError("stop must be a positive price")
            if target_price is not None and (not target_price.is_finite() or target_price <= 0):
                raise ValueError("target must be a positive price")
            signal = Signal(
                instrument=spec.instrument,
                side=side,
                stop_price=stop_price,
                target_price=target_price,
                strategy_id=strategy_id,
                strategy_version=cfg.strategy_version,
                reason=f"tradingview alert {alert_id}",
                created_at=now,
            )
        except (ValueError, ArithmeticError, InvalidOperation) as exc:
            return self._reject(400, "bad request", f"invalid signal: {exc}")
        return WebhookResult(200, "accepted", signal=signal)


def asgi_app(receiver: WebhookReceiver, clock: Callable[[], datetime]) -> Any:
    """A dependency-free ASGI application: ``POST /`` -> the receiver.  Put it behind TLS."""

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        if scope["method"] != "POST":
            status, text = 405, "method not allowed"
        else:
            body = b""
            while True:
                message = await receive()
                body += message.get("body", b"")
                if len(body) > _MAX_BODY + 1:
                    body = body[: _MAX_BODY + 1]
                    break
                if not message.get("more_body"):
                    break
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            client = scope.get("client") or ("", 0)
            result = receiver.handle(body=body, headers=headers, remote_ip=client[0], now=clock())
            status, text = result.status, result.message
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send({"type": "http.response.body", "body": text.encode()})

    return app

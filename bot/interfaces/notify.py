"""Notifications (TASK 4 Part D): Telegram, e-mail and, optionally, SMS through a provider the customer supplies.

* A :class:`Notifier` fans an alert out to every configured channel.  A channel that fails never stops the others and never raises
  into the caller: an alert path that can crash the trading loop would be worse than a missed alert.  Failures are counted and
  logged (without the message body or any credential).
* Alerts reach it from the Risk Engine and the OMS through :class:`NotifierSink`, an ``AlertSink`` that also keeps the alert for the
  dashboard (``MemoryAlertSink``).  Alerts are *rate limited per code* so a flapping condition cannot flood a phone, except
  ``critical`` ones, which always go out.
* SMS is generic on purpose: the customer gives an HTTPS endpoint, a JSON body template and a bearer token (Twilio-style, or any
  gateway).  Nothing is sent anywhere the customer did not configure.
* No channel logs or transmits secrets: every message is passed through the redaction helpers first.
"""

from __future__ import annotations

import asyncio
import smtplib
import ssl
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Any, Protocol

import httpx

from bot.core.logging import get_logger
from bot.core.secrets import Secret, redact_secret_patterns
from bot.risk.alerts import Alert, AlertLevel, MemoryAlertSink

__all__ = [
    "Channel",
    "EmailChannel",
    "Notifier",
    "NotifierSink",
    "SmsChannel",
    "TelegramChannel",
]

_LOG = get_logger("interfaces.notify")
_RANK = {AlertLevel.INFO: 0, AlertLevel.WARNING: 1, AlertLevel.CRITICAL: 2}


class Channel(Protocol):
    name: str
    min_level: AlertLevel

    async def send(self, subject: str, body: str) -> None: ...


@dataclass
class TelegramChannel:
    """Messages to the whitelisted chat ids through the Bot API."""

    token: Secret
    chat_ids: Sequence[int]
    client: httpx.AsyncClient
    name: str = "telegram"
    min_level: AlertLevel = AlertLevel.INFO
    base_url: str = "https://api.telegram.org"

    async def send(self, subject: str, body: str) -> None:
        text = f"{subject}\n{body}".strip()[:4000]
        for chat_id in self.chat_ids:
            response = await self.client.post(
                f"{self.base_url}/bot{self.token.reveal()}/sendMessage",
                json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
                timeout=10,
            )
            response.raise_for_status()


@dataclass
class EmailChannel:
    host: str
    port: int
    sender: str
    recipients: Sequence[str]
    username: str | None = None
    password: Secret | None = None
    starttls: bool = True
    name: str = "email"
    min_level: AlertLevel = AlertLevel.WARNING

    def _send_sync(self, subject: str, body: str) -> None:
        message = EmailMessage()
        message["From"], message["To"], message["Subject"] = (
            self.sender,
            ", ".join(self.recipients),
            subject[:200],
        )
        message.set_content(body)
        context = ssl.create_default_context()
        with smtplib.SMTP(self.host, self.port, timeout=15) as smtp:
            if self.starttls:
                smtp.starttls(context=context)
            if self.username and self.password:
                smtp.login(self.username, self.password.reveal())
            smtp.send_message(message)

    async def send(self, subject: str, body: str) -> None:
        await asyncio.to_thread(self._send_sync, subject, body)


@dataclass
class SmsChannel:
    """Any SMS gateway with an HTTPS JSON API; the customer supplies the URL, body template and token."""

    url: str
    body_template: Mapping[str, str]  # values may contain {to} and {text}
    recipients: Sequence[str]
    client: httpx.AsyncClient
    token: Secret | None = None
    name: str = "sms"
    min_level: AlertLevel = AlertLevel.CRITICAL

    def __post_init__(self) -> None:
        if not self.url.startswith("https://"):
            raise ValueError("the SMS gateway URL must use HTTPS")

    async def send(self, subject: str, body: str) -> None:
        text = f"{subject}: {body}"[:300]
        headers = {"Authorization": f"Bearer {self.token.reveal()}"} if self.token else {}
        for to in self.recipients:
            payload = {k: v.format(to=to, text=text) for k, v in self.body_template.items()}
            response = await self.client.post(self.url, json=payload, headers=headers, timeout=10)
            response.raise_for_status()


@dataclass
class Notifier:
    channels: Sequence[Channel]
    clock_now: Callable[[], datetime]
    min_interval: timedelta = timedelta(minutes=5)  # per alert code, for non-critical alerts
    failures: dict[str, int] = field(default_factory=dict)
    sent: dict[str, int] = field(default_factory=dict)
    _last: dict[str, datetime] = field(default_factory=dict)
    # the owner's "don't send me these" choices (Task 8). Critical alerts and codes nobody has classified are never muted.
    mute: Callable[[str], bool] | None = None

    async def send(self, level: AlertLevel, subject: str, body: str, *, code: str = "") -> int:
        """Send to every channel whose threshold the level meets.  Returns how many channels delivered."""
        now = self.clock_now()
        if code and level is not AlertLevel.CRITICAL and self.mute is not None and self.mute(code):
            return 0
        if code and level is not AlertLevel.CRITICAL:
            last = self._last.get(code)
            if last is not None and now - last < self.min_interval:
                return 0
        if code:
            self._last[code] = now
        subject, body = redact_secret_patterns(subject), redact_secret_patterns(body)
        delivered = 0
        for channel in self.channels:
            if _RANK[level] < _RANK[channel.min_level]:
                continue
            try:
                await channel.send(subject, body)
            except Exception as exc:  # one dead channel never silences the others
                self.failures[channel.name] = self.failures.get(channel.name, 0) + 1
                _LOG.warning("notification_failed", channel=channel.name, error=type(exc).__name__)
            else:
                delivered += 1
                self.sent[channel.name] = self.sent.get(channel.name, 0) + 1
        return delivered

    async def alert(self, alert: Alert) -> int:
        icon = {"info": "i", "warning": "!", "critical": "!!!"}[alert.level.value]
        return await self.send(
            alert.level, f"[{icon}] {alert.code}", alert.message, code=alert.code
        )


class NotifierSink:
    """An ``AlertSink`` for the Risk Engine and the OMS: keeps alerts for the dashboard and pushes them to the notifier.

    ``emit`` is synchronous (the engine calls it from anywhere); delivery is scheduled on the running event loop and its failures
    are contained.  With no running loop (a thread, a test) the alert is simply kept.
    """

    def __init__(self, notifier: Notifier, memory: MemoryAlertSink | None = None) -> None:
        self.notifier = notifier
        self.memory = memory or MemoryAlertSink()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._home: asyncio.AbstractEventLoop | None = None

    @property
    def alerts(self) -> list[Alert]:
        return self.memory.alerts

    def bind(self) -> None:
        """Remember the running event loop, so alerts raised in worker threads (the learning loop) are still delivered."""
        self._home = asyncio.get_running_loop()

    def emit(self, alert: Alert) -> None:
        self.memory.emit(alert)
        try:
            loop = asyncio.get_running_loop()
        except (
            RuntimeError
        ):  # a worker thread: hand the delivery to the loop that owns the channels
            home = self._home
            if home is not None and home.is_running():
                asyncio.run_coroutine_threadsafe(self._deliver(alert), home)
            return
        task = loop.create_task(self._deliver(alert))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _deliver(self, alert: Alert) -> None:
        try:
            await self.notifier.alert(alert)
        except Exception as exc:  # pragma: no cover - Notifier.send already contains channel errors
            _LOG.warning("notification_failed", error=type(exc).__name__)

    async def drain(self) -> None:
        """Wait for scheduled deliveries (shutdown and tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

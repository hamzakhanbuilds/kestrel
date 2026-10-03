"""Alerts raised by the Risk Engine.  Task 4 routes them to Telegram, email and the dashboard."""

from __future__ import annotations

import contextlib
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol

from bot.core.logging import get_logger
from bot.core.secrets import redact_secret_patterns, redact_value

__all__ = ["Alert", "AlertLevel", "AlertSink", "MemoryAlertSink"]


class AlertLevel(StrEnum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


@dataclass(frozen=True)
class Alert:
    level: AlertLevel
    code: str
    message: str
    at: datetime
    details: dict[str, Any] = field(default_factory=dict)


class AlertSink(Protocol):
    def emit(self, alert: Alert) -> None: ...


class MemoryAlertSink:
    """Keeps alerts in memory and logs them.  Emitting never raises."""

    def __init__(self, capacity: int = 1000) -> None:
        self._alerts: list[Alert] = []
        self._capacity = capacity
        self._lock = threading.Lock()
        self._log = get_logger("risk.alerts")

    def emit(self, alert: Alert) -> None:
        # an alert is shown on the dashboard, the CLI and in reports: whatever a broker error or
        # a log line dragged into it must not carry a credential there
        alert = replace(
            alert,
            message=redact_secret_patterns(alert.message),
            details=redact_value(alert.details),
        )
        with self._lock:
            self._alerts.append(alert)
            del self._alerts[: -self._capacity]
        # a logging failure must never mask the alert itself
        with contextlib.suppress(Exception):
            self._log.warning(
                "risk_alert", level=alert.level.value, code=alert.code, message=alert.message
            )

    @property
    def alerts(self) -> list[Alert]:
        with self._lock:
            return list(self._alerts)

    def codes(self) -> list[str]:
        return [a.code for a in self.alerts]

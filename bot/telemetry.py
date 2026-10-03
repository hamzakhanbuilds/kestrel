"""Opt-in telemetry (TASK 5 Part C): off unless the customer switches it on, and then only what ``bot telemetry preview`` shows.

What can leave the machine is fixed by an **allow-list**, not by a filter over whatever happens to be around:

* the product version, the platform (operating system family and Python version), adapter *names*, and
* counts of alert **codes** (a code is a short identifier such as ``oms.unprotected``; messages are never read), and
* crash signatures: a hash of the exception type and module, never its message or traceback.

Never credentials, account numbers, balances, positions, orders, instrument names, prices, file paths or free text.  Every code is
checked against a strict pattern, so even a mistake elsewhere cannot make a message travel as a code.

It needs two things from the customer's configuration: ``telemetry.enabled: true`` **and** an https ``telemetry.endpoint`` (the seller's
collector).  With either missing nothing is sent and nothing is stored.  Sending never affects trading: every failure is swallowed.
"""

from __future__ import annotations

import hashlib
import json
import platform
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from bot.core.clock import Clock
from bot.interfaces.files import atomic_write_text

__all__ = ["TelemetryReporter", "build_payload", "crash_signature"]

_CODE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+){0,3}$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,31}$")
MAX_CODES = 50
SCHEMA = 1


def crash_signature(exc: BaseException) -> str:
    """A hash of *where* and *what kind*, never the message (which can contain anything)."""
    tb = exc.__traceback__
    last = None
    while tb is not None:
        last = tb
        tb = tb.tb_next
    module = last.tb_frame.f_globals.get("__name__", "?") if last is not None else "?"
    return hashlib.sha256(
        f"{type(exc).__module__}.{type(exc).__qualname__}@{module}".encode()
    ).hexdigest()[:16]


def build_payload(
    *,
    version: str,
    adapters: Iterable[str],
    alert_codes: Mapping[str, int],
    crash_signatures: Iterable[str] = (),
) -> dict[str, Any]:
    """The exact document that would be sent.  Anything that does not match its pattern is dropped, not cleaned."""
    codes = {
        c: int(n) for c, n in alert_codes.items() if _CODE.match(c) and isinstance(n, int) and n > 0
    }
    top = dict(sorted(codes.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_CODES])
    return {
        "schema": SCHEMA,
        "version": version if re.fullmatch(r"[0-9A-Za-z.\-+]{1,32}", version) else "unknown",
        "platform": f"{platform.system().lower()}/py{platform.python_version()}",
        "adapters": sorted({a for a in adapters if _NAME.match(a)}),
        "alert_codes": top,
        "crashes": sorted({s for s in crash_signatures if re.fullmatch(r"[0-9a-f]{16}", s)}),
    }


@dataclass
class TelemetryReporter:
    enabled: bool
    endpoint: str | None
    interval: timedelta
    state_file: Path
    clock: Clock
    version: Callable[[], str]
    adapters: Callable[[], Iterable[str]]
    alert_codes: Callable[[], Iterable[str]]
    post: Callable[[str, bytes], None]
    crash_signatures: Callable[[], Iterable[str]] = lambda: ()

    def active(self) -> bool:
        return bool(self.enabled and self.endpoint and self.endpoint.startswith("https://"))

    def preview(self) -> str:
        """What would be sent right now (the customer can read this before opting in)."""
        return json.dumps(self._payload(), indent=2, sort_keys=True)

    def _payload(self) -> dict[str, Any]:
        return build_payload(
            version=self.version(),
            adapters=self.adapters(),
            alert_codes=Counter(self.alert_codes()),
            crash_signatures=self.crash_signatures(),
        )

    def _last_sent(self) -> datetime | None:
        try:
            return datetime.fromisoformat(
                json.loads(self.state_file.read_text(encoding="utf-8"))["last_sent"]
            )
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def due(self) -> bool:
        last = self._last_sent()
        return last is None or self.clock.now() - last >= self.interval

    def send_if_due(self) -> bool:
        """Send one report if opted in and due.  Never raises; returns whether something was sent."""
        if not self.active() or not self.due():
            return False
        try:
            body = json.dumps(self._payload(), sort_keys=True).encode()
            self.post(str(self.endpoint), body)
            atomic_write_text(
                self.state_file, json.dumps({"last_sent": self.clock.now().isoformat()})
            )
        except Exception:
            return False
        return True

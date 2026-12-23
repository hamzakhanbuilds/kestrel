"""Which request allowance a dashboard request is counted against (G-19).

One shared allowance let the app's own screens use it up: style files went missing, the desktop app said it could not open the
screen, and Re-arm was refused. So each kind of request has its own count:

* page files are not counted: they hold no data, are served from memory, and a screen needs every one of them;
* a signed-in person's reads have a large one per sign-in;
* a signed-in person's stop buttons have their own, so nothing else can use it up;
* a signed-in person's Re-arm has its own small one, because each try is a guess at an authenticator code;
* everything else, including every sign-in and every request from a stranger, keeps the strict count per address.
"""

from __future__ import annotations

from datetime import datetime

from bot.interfaces.auth import RequestRateLimiter, Session

__all__ = ["DashboardLimits"]

_PAGES = frozenset(
    {"/", "/hamza", "/brain", "/sw.js", "/manifest.webmanifest", "/healthz", "/favicon.ico"}
)
_STOPS = frozenset(
    {
        "/api/kill",
        "/api/freeze",
        "/api/flatten",
        "/api/stop",
        "/api/hamza/off",
        "/api/hamza/disarm",
    }
)
_REARMS = frozenset({"/api/rearm/kill-switch", "/api/rearm/scope", "/api/rearm/drawdown"})

REARM_PER_MINUTE = 10


class DashboardLimits:
    def __init__(self, per_minute: int) -> None:
        self._strict = RequestRateLimiter(max_requests=per_minute)
        self._generous = RequestRateLimiter(max_requests=per_minute * 10)
        self._stops = RequestRateLimiter(max_requests=per_minute)
        self._rearms = RequestRateLimiter(max_requests=min(per_minute, REARM_PER_MINUTE))

    @staticmethod
    def is_page(method: str, path: str) -> bool:
        return method in ("GET", "HEAD") and (path in _PAGES or path.startswith("/static/"))

    def is_allowed(
        self, method: str, path: str, ip: str, session: Session | None, now: datetime
    ) -> bool:
        if self.is_page(method, path):
            return True
        if session is not None:
            if method in ("GET", "HEAD"):
                return self._generous.is_allowed(f"session:{session.token_hash}", now)
            if path in _STOPS:
                return self._stops.is_allowed(ip, now)
            if path in _REARMS:
                return self._rearms.is_allowed(ip, now)
        return self._strict.is_allowed(ip, now)

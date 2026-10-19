"""The Telegram bot (TASK 4 Part D): read-only commands answer at once; anything that trades or changes settings asks first.

Rules, each with a test:

* **Whitelist.**  Only configured user ids, and only in a private chat, get any reply.  Everyone else is ignored silently, so the
  bot does not reveal itself.  Per-user rate limit.
* **Confirm before acting.**  ``/pause``, ``/resume``, ``/freeze``, ``/kill`` (and anything the AI proposes from free text) show an
  inline *Confirm / Cancel* button.  The token is random, single-use, bound to the user who asked and valid for 60 seconds.
* **Loosening is not done here.**  Re-arming, mode switches, saving limits and approving a strategy version need the dashboard (a
  TOTP code plus a session); the bot tells you so rather than offering a weaker path.
* **The AI only proposes.**  Free text goes to the natural-language parser (typed, whitelisted commands, the same confirm button);
  ``/ask <question>`` goes to the research assistant, which can only describe.
* ``/login`` sends the broker's own login link for brokers with a daily token (Indian brokers); the bot never sees credentials.
* Messages are plain text (no Markdown parsing of user or broker strings).
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

import httpx

from bot.core.clock import Clock
from bot.core.logging import get_logger
from bot.core.secrets import Secret, redact_secret_patterns
from bot.interfaces.reports import (
    Report,
    build_daily_report,
    build_monthly_report,
    build_weekly_report,
)
from bot.interfaces.service import ControlError, ControlPlane

__all__ = ["CONFIRM_TTL", "HttpTelegramApi", "PendingAction", "TelegramApi", "TelegramBot"]

CONFIRM_TTL = timedelta(seconds=60)
RATE_LIMIT = (20, timedelta(minutes=1))
_LOG = get_logger("interfaces.telegram")

HELP = """Commands
/status  mode, kill switch, strategies
/pnl  equity and realized results
/positions [account]  open positions and stops
/accounts  your accounts and their status
/use <account>  choose which account /positions shows (view only)
/risk  breakers and limit use
/pause <strategy>  /resume <strategy>
/freeze [account|broker:name|all]  stop new orders (default: all)
/kill [account|broker:name|all]  flatten: close every position (default: all)
/login  broker login link (daily-token brokers)
/ask <question>  ask about the account
Free text such as "pause trend_following" is understood too, and always asks you to confirm first.
Re-arming, switching mode, limits and approving strategy versions are done in the dashboard."""


class TelegramApi(Protocol):
    async def get_updates(self, offset: int, timeout: int) -> list[dict[str, Any]]: ...

    async def send_message(
        self, chat_id: int, text: str, buttons: list[tuple[str, str]] | None = None
    ) -> None: ...

    async def answer_callback(self, callback_id: str, text: str) -> None: ...

    async def get_me(self) -> bool: ...


class HttpTelegramApi:
    def __init__(
        self, token: Secret, client: httpx.AsyncClient, base_url: str = "https://api.telegram.org"
    ) -> None:
        self._token, self._client, self._base = token, client, base_url

    async def _call(self, method: str, payload: Mapping[str, Any], timeout: float = 15) -> Any:
        response = await self._client.post(
            f"{self._base}/bot{self._token.reveal()}/{method}", json=dict(payload), timeout=timeout
        )
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            raise RuntimeError(f"telegram {method} failed")
        return data["result"]

    async def get_updates(self, offset: int, timeout: int) -> list[dict[str, Any]]:
        result = await self._call(
            "getUpdates",
            {
                "offset": offset,
                "timeout": timeout,
                "allowed_updates": ["message", "callback_query"],
            },
            timeout=timeout + 10,
        )
        return list(result)

    async def send_message(
        self, chat_id: int, text: str, buttons: list[tuple[str, str]] | None = None
    ) -> None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text[:4000],
            "disable_web_page_preview": True,
        }
        if buttons:
            payload["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": label, "callback_data": data} for label, data in buttons]
                ]
            }
        await self._call("sendMessage", payload)

    async def answer_callback(self, callback_id: str, text: str) -> None:
        await self._call(
            "answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:180]}
        )

    async def get_me(self) -> bool:
        try:
            await self._call("getMe", {}, timeout=10)
        except Exception:
            return False
        return True


@dataclass(frozen=True)
class PendingAction:
    token: str
    user_id: int
    chat_id: int
    kind: str  # pause | resume | freeze | kill | ai
    argument: str
    summary: str
    expires_at: datetime


class TelegramBot:
    def __init__(
        self,
        plane: ControlPlane,
        api: TelegramApi,
        *,
        allowed_user_ids: frozenset[int],
        clock: Clock,
        login_links: Callable[[], Awaitable[Mapping[str, str]]] | None = None,
        new_token: Callable[[], str] = lambda: secrets.token_urlsafe(9),
    ) -> None:
        if not allowed_user_ids:
            raise ValueError("configure at least one allowed Telegram user id")
        self.plane, self.api, self.allowed = plane, api, allowed_user_ids
        self.clock, self._login_links, self._new_token = clock, login_links, new_token
        self._pending: dict[str, PendingAction] = {}
        self._viewing: dict[
            int, str
        ] = {}  # chat -> the account /positions shows; it only changes what is shown
        self._recent: dict[int, deque[datetime]] = defaultdict(deque)
        self._offset = 0
        self.ignored = 0

    # ------------------------------------------------------------------ plumbing
    async def say(
        self, chat_id: int, text: str, buttons: list[tuple[str, str]] | None = None
    ) -> None:
        # every message to the owner's phone passes here: scrub anything credential-shaped first
        await self.api.send_message(chat_id, redact_secret_patterns(text), buttons)

    def _limited(self, user_id: int) -> bool:
        now, (limit, window) = self.clock.now(), RATE_LIMIT
        recent = self._recent[user_id]
        while recent and now - recent[0] > window:
            recent.popleft()
        if len(recent) >= limit:
            return True
        recent.append(now)
        return False

    def _who(self, user: Mapping[str, Any]) -> str:
        return f"tg:{user['id']}"

    async def handle_update(self, update: Mapping[str, Any]) -> None:
        try:
            if "callback_query" in update:
                await self._on_callback(update["callback_query"])
            elif "message" in update:
                await self._on_message(update["message"])
        except ControlError as exc:
            chat = (
                (update.get("message") or update.get("callback_query", {}).get("message") or {})
                .get("chat", {})
                .get("id")
            )
            if chat is not None:
                await self.say(int(chat), f"Not done: {exc}")
        except Exception as exc:  # a bug in one command must not stop the bot
            _LOG.warning("telegram_handler_failed", error=type(exc).__name__)

    # ------------------------------------------------------------------ messages
    async def _on_message(self, message: Mapping[str, Any]) -> None:
        user, chat = message.get("from") or {}, message.get("chat") or {}
        if user.get("id") not in self.allowed or chat.get("type") != "private":
            self.ignored += 1
            return
        text = str(message.get("text") or "").strip()
        if not text:
            return
        chat_id, user_id = int(chat["id"]), int(user["id"])
        if self._limited(user_id):
            await self.say(chat_id, "Slow down: too many messages. Try again in a minute.")
            return
        if not text.startswith("/"):
            await self._free_text(chat_id, user, text)
            return
        command, _, arg = text.partition(" ")
        command = command.split("@", 1)[0].lower()
        arg = arg.strip()
        handler = {
            "/start": self._help, "/help": self._help, "/status": self._status, "/pnl": self._pnl,
            "/positions": self._positions, "/accounts": self._accounts, "/use": self._use, "/risk": self._risk, "/pause": self._pause, "/resume": self._resume,
            "/freeze": self._freeze, "/kill": self._kill, "/login": self._login, "/ask": self._ask,
        }.get(command)  # fmt: skip
        if handler is None:
            await self.say(chat_id, "Unknown command. Send /help.")
            return
        await handler(chat_id, user, arg)

    async def _help(self, chat_id: int, user: Mapping[str, Any], arg: str) -> None:
        await self.say(chat_id, HELP)

    async def _status(self, chat_id: int, user: Mapping[str, Any], arg: str) -> None:
        s = self.plane.status()
        lines = [
            f"Mode: {s.mode.value.upper()}   Trading: {'running' if s.trading_active else 'stopped'}",
            f"Kill switch: {s.kill_switch.value}   Open positions: {s.open_positions}",
        ]
        if s.license:
            lines.append(f"License: {s.license}")
        for v in s.strategies:
            state = (
                f"paused by {v.paused_by}"
                if v.paused
                else "paused by breaker"
                if v.breaker_paused
                else "running"
            )
            lines.append(f"- {v.strategy_id} {v.version}: {state}")
        if s.daily_halt or s.weekly_halt or s.drawdown_halt:
            lines.append(
                "BREAKERS TRIPPED: "
                + ", ".join(
                    n
                    for n, on in (
                        ("daily", s.daily_halt),
                        ("weekly", s.weekly_halt),
                        ("drawdown", s.drawdown_halt),
                    )
                    if on
                )
            )
        if s.reconciliation:
            lines.append(
                "RECONCILIATION: " + "; ".join(f"{a}: {r}" for a, r in s.reconciliation.items())
            )
        await self.say(chat_id, "\n".join(lines))

    async def _pnl(self, chat_id: int, user: Mapping[str, Any], arg: str) -> None:
        p = await self.plane.pnl()
        equity = (
            "n/a"
            if p.equity is None
            else f"{p.equity:,.2f}" + (" (incomplete)" if p.partial else "")
        )
        await self.say(
            chat_id,
            f"Equity: {equity} {p.currency}\nToday: {p.realized_today:,.2f}\nThis week: {p.realized_week:,.2f}\nTotal realized: {p.realized_total:,.2f}",
        )

    async def _positions(self, chat_id: int, user: Mapping[str, Any], arg: str) -> None:
        wanted = arg.strip() or self._viewing.get(chat_id)
        rows = [p for p in self.plane.positions() if wanted is None or p.adapter == wanted]
        if not rows:
            await self.say(chat_id, "No open positions" + (f" at {wanted}." if wanted else "."))
            return
        lines = [
            f"{p.adapter} {p.instrument_key}: {p.quantity} @ {p.avg_price}, stop "
            + (f"{p.stop_price} ({p.stop_kind})" if p.stop_price is not None else "NONE")
            + (f", P&L {p.unrealized_pnl:,.2f}" if p.unrealized_pnl is not None else "")
            for p in rows
        ]
        await self.say(chat_id, "\n".join(lines))

    async def _accounts(self, chat_id: int, user: Mapping[str, Any], arg: str) -> None:
        if self.plane.accounts is None:
            await self.say(chat_id, "Accounts are not set up.")
            return
        view = await self.plane.accounts_overview()
        lines = []
        for a in view["accounts"]:
            money = (
                f"{a['equity_base']:,.2f} {view['base_currency']}"
                if a["equity_base"] is not None
                else "equity unknown"
            )
            note = "" if a["verified"] else f" - not verified: {a['reason']}"
            hold = "" if a["kill_switch"] == "armed" else f" [{a['kill_switch']}]"
            lines.append(
                f"{a['account_id']} ({a['display_name']}, {a['mode'].upper()}): {a['connection']}, {money}{hold}{note}"
            )
        total = view["combined"]
        if total["equity_base"] is not None:
            lines.append(
                f"Verified total: {total['equity_base']:,.2f} {view['base_currency']} ({total['accounts_counted']} of {total['accounts_total']})"
            )
        await self.say(chat_id, "\n".join(lines) or "No accounts yet.")

    async def _use(self, chat_id: int, user: Mapping[str, Any], arg: str) -> None:
        known = (
            {a.account_id for a in self.plane.accounts.all()}
            if self.plane.accounts
            else set(self.plane.oms.handles)
        )
        if arg == "all":
            self._viewing.pop(chat_id, None)
            await self.say(chat_id, "Now showing all accounts.")
        elif arg in known:
            self._viewing[chat_id] = arg
            await self.say(
                chat_id,
                f"Now showing {arg}. This only changes what you see here: every order names its own account and asks you to confirm.",
            )
        else:
            await self.say(
                chat_id, "Usage: /use <account>  (or /use all). Send /accounts to see the names."
            )

    def _scope_of(self, arg: str) -> tuple[str, str | None] | None:
        """``''``/``all`` -> everything; ``broker:name`` -> a broker; otherwise an account id. None when it is not one."""
        word = arg.strip()
        if word in ("", "all"):
            return "all", None
        if word.startswith("broker:"):
            return "broker", word.split(":", 1)[1]
        known = (
            {a.account_id for a in self.plane.accounts.all()}
            if self.plane.accounts
            else set(self.plane.oms.handles)
        )
        return ("account", word) if word in known or word in self.plane.oms.handles else None

    async def _risk(self, chat_id: int, user: Mapping[str, Any], arg: str) -> None:
        r = await self.plane.risk()
        b = r["breakers"]
        lines = [
            f"Kill switch: {r['kill_switch'].value}",
            f"Daily halt: {'TRIPPED' if b.daily_halt else 'ok'}   Weekly: {'TRIPPED' if b.weekly_halt else 'ok'}   Drawdown: {'TRIPPED' if b.drawdown_halt else 'ok'}",
        ]
        lines += [
            f"{u.name}: {u.current:.2f} of {u.limit:.2f} {u.unit} ({u.used_pct:.0f}%)"
            for u in r["utilization"]
        ]
        lines += [f"Ramp-up {k}: {v}" for k, v in r["ramp_up"].items()]
        await self.say(chat_id, "\n".join(lines))

    # ------------------------------------------------------------------ confirmed actions
    async def _ask_confirmation(
        self, chat_id: int, user: Mapping[str, Any], kind: str, argument: str, summary: str
    ) -> None:
        self._purge()
        token = self._new_token()
        self._pending[token] = PendingAction(
            token, int(user["id"]), chat_id, kind, argument, summary, self.clock.now() + CONFIRM_TTL
        )
        await self.say(
            chat_id,
            f"Confirm within 60 seconds:\n{summary}",
            [("Confirm", f"ok:{token}"), ("Cancel", f"no:{token}")],
        )

    async def _pause(self, chat_id: int, user: Mapping[str, Any], arg: str) -> None:
        if not arg:
            await self.say(chat_id, "Usage: /pause <strategy>")
            return
        await self._ask_confirmation(
            chat_id,
            user,
            "pause",
            arg,
            f"Pause {arg}: no new trades; open positions keep their stops.",
        )

    async def _resume(self, chat_id: int, user: Mapping[str, Any], arg: str) -> None:
        if not arg:
            await self.say(chat_id, "Usage: /resume <strategy>")
            return
        await self._ask_confirmation(chat_id, user, "resume", arg, f"Resume {arg}.")

    async def _freeze(self, chat_id: int, user: Mapping[str, Any], arg: str) -> None:
        scope = self._scope_of(arg)
        if scope is None:
            await self.say(
                chat_id,
                "Usage: /freeze [account | broker:name | all]. Send /accounts for the names.",
            )
            return
        what = "ALL accounts" if scope[0] == "all" else f"{scope[0]} {scope[1]}"
        await self._ask_confirmation(
            chat_id,
            user,
            "freeze",
            arg.strip(),
            f"FREEZE {what}: cancel working orders and stop new orders. Positions stay open with their stops.",
        )

    async def _kill(self, chat_id: int, user: Mapping[str, Any], arg: str) -> None:
        scope = self._scope_of(arg)
        if scope is None:
            await self.say(
                chat_id, "Usage: /kill [account | broker:name | all]. Send /accounts for the names."
            )
            return
        what = (
            "EVERY position at ALL accounts"
            if scope[0] == "all"
            else f"every position at {scope[0]} {scope[1]}"
        )
        await self._ask_confirmation(
            chat_id,
            user,
            "kill",
            arg.strip(),
            f"KILL: close {what} at market and stop trading there.",
        )

    async def _free_text(self, chat_id: int, user: Mapping[str, Any], text: str) -> None:
        reply = await self.plane.command(text, user=self._who(user))
        if reply.pending is None:
            await self.say(chat_id, reply.text)
            return
        self._purge()
        # the AI layer owns this token (60 s, single use, bound to the asking user); we only carry it
        self._pending[reply.pending.token] = PendingAction(
            reply.pending.token,
            int(user["id"]),
            chat_id,
            "ai",
            reply.pending.token,
            reply.pending.summary,
            reply.pending.expires_at,
        )
        await self.say(
            chat_id,
            reply.text,
            [("Confirm", f"ok:{reply.pending.token}"), ("Cancel", f"no:{reply.pending.token}")],
        )

    async def _ask(self, chat_id: int, user: Mapping[str, Any], arg: str) -> None:
        if not arg:
            await self.say(chat_id, "Usage: /ask <question about the account>")
            return
        await self.say(chat_id, await self.plane.ask(arg, user=self._who(user)))

    async def _login(self, chat_id: int, user: Mapping[str, Any], arg: str) -> None:
        if self._login_links is None:
            await self.say(chat_id, "No broker here needs a daily login.")
            return
        links = await self._login_links()
        if not links:
            await self.say(chat_id, "No broker needs a login right now.")
            return
        await self.say(
            chat_id,
            "Open the broker's own login page, sign in there, and the bot picks up the new session:\n"
            + "\n".join(f"{b}: {url}" for b, url in links.items()),
        )

    def _purge(self) -> None:
        now = self.clock.now()
        for token in [t for t, p in self._pending.items() if p.expires_at <= now]:
            del self._pending[token]

    # ------------------------------------------------------------------ callbacks
    async def _on_callback(self, callback: Mapping[str, Any]) -> None:
        user = callback.get("from") or {}
        message = callback.get("message") or {}
        callback_id = str(callback.get("id", ""))
        if (
            user.get("id") not in self.allowed
            or (message.get("chat") or {}).get("type") != "private"
        ):
            self.ignored += 1
            return
        data = str(callback.get("data", ""))
        verb, _, token = data.partition(":")
        pending = self._pending.pop(token, None)  # single use, whatever happens next
        if verb not in ("ok", "no") or pending is None:
            await self.api.answer_callback(callback_id, "That confirmation is not valid any more.")
            return
        chat_id = int(message["chat"]["id"])
        if pending.user_id != int(user["id"]):
            await self.api.answer_callback(
                callback_id, "That confirmation belongs to someone else."
            )
            return
        if verb == "no":
            if pending.kind == "ai" and self.plane.ai is not None:
                self.plane.ai.control.cancel(token)
            await self.api.answer_callback(callback_id, "Cancelled.")
            await self.say(chat_id, "Cancelled.")
            return
        if self.clock.now() > pending.expires_at:
            await self.api.answer_callback(callback_id, "Expired.")
            await self.say(chat_id, "That confirmation expired. Ask again.")
            return
        await self.api.answer_callback(callback_id, "Working...")
        by = self._who(user)
        if pending.kind == "pause":
            self.plane.pause(pending.argument, by=by, source="telegram")
            await self.say(chat_id, f"Paused {pending.argument}.")
        elif pending.kind == "resume":
            self.plane.resume(pending.argument, by=by, source="telegram")
            await self.say(chat_id, f"Resumed {pending.argument}.")
        elif pending.kind in ("freeze", "kill"):
            scope = self._scope_of(pending.argument)
            if scope is None:
                await self.say(chat_id, "That account is no longer known; nothing was done.")
                return
            act = self.plane.freeze_scope if pending.kind == "freeze" else self.plane.flatten_scope
            report = await act(*scope, by=by, source="telegram", reason=f"telegram /{pending.kind}")
            rows = [
                f"{a}: {o.status}" + (f" ({'; '.join(o.reasons)})" if o.reasons else "")
                for a, o in sorted(report.accounts.items())
            ]
            verb = "Frozen" if pending.kind == "freeze" else "Flatten sent"
            await self.say(chat_id, f"{verb} - {report.scope}.\n" + "\n".join(rows))
        elif pending.kind == "ai":
            await self.say(chat_id, await self.plane.confirm_command(pending.token, user=by))

    # ------------------------------------------------------------------ push and reports
    async def push(self, text: str) -> None:
        for chat_id in self.allowed:  # a private chat id equals the user id
            try:
                await self.say(int(chat_id), text)
            except Exception as exc:
                _LOG.warning("telegram_push_failed", error=type(exc).__name__)

    async def send_report(self, report: Report) -> None:
        await self.push(report.as_text())

    async def daily_report(self) -> None:
        await self.send_report(await build_daily_report(self.plane))

    async def weekly_report(self) -> None:
        await self.send_report(await build_weekly_report(self.plane))

    async def monthly_report(self) -> None:
        await self.send_report(await build_monthly_report(self.plane))

    async def reachable(self) -> bool:
        """For the live preflight: can the kill switch be reached from Telegram?"""
        return await self.api.get_me()

    # ------------------------------------------------------------------ polling
    async def poll_once(self, timeout: int = 0) -> int:
        updates = await self.api.get_updates(self._offset, timeout)
        for update in updates:
            self._offset = max(self._offset, int(update["update_id"]) + 1)
            await self.handle_update(update)
        return len(updates)

    async def poll_forever(self, stop: asyncio.Event, *, timeout: int = 30) -> None:
        delay = 1.0
        clock = asyncio.get_running_loop()
        while not stop.is_set():
            try:
                started = clock.time()
                handled = await self.poll_once(timeout)
                delay = 1.0
                if handled == 0 and timeout > 0 and clock.time() - started < 0.5:
                    # a long poll that comes back at once with nothing (a proxy, a misbehaving server): do not spin on it
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), timeout=1.0)
                else:
                    await asyncio.sleep(0)  # always give the other tasks, and the stop flag, a turn
            except Exception as exc:
                _LOG.warning("telegram_poll_failed", error=type(exc).__name__)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                delay = min(delay * 2, 60.0)

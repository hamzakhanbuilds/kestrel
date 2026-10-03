"""Natural-language control (SPEC §12 role 4): free text -> a typed, whitelisted command.

Hard rules (all tested):

* The model only *proposes* ``{"command", "args"}``.  Parsing validates the name against a fixed
  whitelist and every argument against what actually exists (known strategy ids, instruments the
  account holds, a fraction in (0, 1], a finite threshold).  Anything else is "not understood".
* There is no command that changes risk limits, profiles, ceilings, modes, keys or withdrawals, and
  none that sends an order directly.  ``ClosePosition`` only becomes a *request* handed to the
  executor the interface layer owns, after a human presses confirm.
* Commands that trade or change settings need a confirm token that is single-use, bound to the
  user who asked, and expires after 60 seconds.  Read-only commands run immediately.
* This module has no executor of its own and imports no broker, OMS or risk-signing code.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol

from bot.ai.client import LlmError
from bot.ai.config import Role
from bot.ai.gateway import AiGateway
from bot.ai.prompts import COMMAND_SYSTEM
from bot.ai.safety import wrap_untrusted
from bot.ai.schemas import CommandOutput, MalformedOutput, parse_output

__all__ = [
    "ClosePosition",
    "Command",
    "CommandExecutor",
    "Freeze",
    "NaturalLanguageControl",
    "Parsed",
    "PauseStrategy",
    "PendingCommand",
    "Reply",
    "ResumeStrategy",
    "SetAlert",
    "ShowPnl",
    "ShowPositions",
    "ShowRisk",
    "Universe",
]

CONFIRM_TTL = timedelta(seconds=60)
ALERT_KINDS = ("drawdown_pct", "daily_loss_pct", "price_above", "price_below")


@dataclass(frozen=True)
class PauseStrategy:
    strategy_id: str
    requires_confirmation = True


@dataclass(frozen=True)
class ResumeStrategy:
    strategy_id: str
    requires_confirmation = True


@dataclass(frozen=True)
class ClosePosition:
    instrument_key: str
    fraction: Decimal
    requires_confirmation = True


@dataclass(frozen=True)
class SetAlert:
    kind: str
    threshold: Decimal
    instrument_key: str | None = None
    requires_confirmation = True


@dataclass(frozen=True)
class Freeze:
    reason: str
    requires_confirmation = True


@dataclass(frozen=True)
class ShowRisk:
    requires_confirmation = False


@dataclass(frozen=True)
class ShowPositions:
    requires_confirmation = False


@dataclass(frozen=True)
class ShowPnl:
    requires_confirmation = False


Command = (
    PauseStrategy
    | ResumeStrategy
    | ClosePosition
    | SetAlert
    | Freeze
    | ShowRisk
    | ShowPositions
    | ShowPnl
)


@dataclass(frozen=True)
class Universe:
    """What exists, supplied by the caller from read-only state."""

    strategies: frozenset[str]
    held_instruments: frozenset[str]  # instruments with an open position
    instruments: frozenset[str]  # instrument master keys (for price alerts)


@dataclass(frozen=True)
class Parsed:
    command: Command | None
    reason: str = ""


def describe(c: Command) -> str:
    match c:
        case PauseStrategy(s):
            return f"Pause strategy {s} (no new trades; open positions keep their stops)"
        case ResumeStrategy(s):
            return f"Resume strategy {s}"
        case ClosePosition(k, f):
            return f"Close {f:.0%} of your position in {k}"
        case SetAlert(kind, thr, key):
            return f"Alert when {kind}{' for ' + key if key else ''} reaches {thr}"
        case Freeze(r):
            return f"FREEZE: stop all new orders ({r})"
        case ShowRisk():
            return "Show risk utilisation"
        case ShowPositions():
            return "Show positions"
        case ShowPnl():
            return "Show profit and loss"
    raise AssertionError("unreachable")  # pragma: no cover


class CommandExecutor(Protocol):
    """Implemented by the interface layer.  The AI package never constructs one."""

    async def execute(self, command: Command, user_id: str) -> str: ...


@dataclass(frozen=True)
class PendingCommand:
    token: str
    user_id: str
    command: Command
    expires_at: datetime
    summary: str


@dataclass(frozen=True)
class Reply:
    text: str
    pending: PendingCommand | None = None  # show a confirm button for this token


def _dec(value: object) -> Decimal | None:
    try:
        d = Decimal(str(value))
    except Exception:
        return None
    return d if d.is_finite() else None


def validate(out: CommandOutput, world: Universe) -> Parsed:
    """Whitelist + argument validation; the model only supplies a name and values."""
    if not out.ok or out.command == "None":
        return Parsed(None, "I could not map that to one of my commands.")
    a = dict(out.args)
    name = out.command

    def only(*allowed: str) -> bool:
        return set(a) <= set(allowed)

    match name:
        case "ShowRisk" | "ShowPositions" | "ShowPnl" if not a:
            read_only: dict[str, Command] = {
                "ShowRisk": ShowRisk(),
                "ShowPositions": ShowPositions(),
                "ShowPnl": ShowPnl(),
            }
            return Parsed(read_only[name])
        case "PauseStrategy" | "ResumeStrategy" if only("strategy_id"):
            sid = str(a.get("strategy_id", ""))
            if sid not in world.strategies:
                return Parsed(None, f"unknown strategy {sid[:40]!r}")
            return Parsed(PauseStrategy(sid) if name == "PauseStrategy" else ResumeStrategy(sid))
        case "ClosePosition" if only("instrument_key", "fraction"):
            key, frac = str(a.get("instrument_key", "")), _dec(a.get("fraction", 1))
            if key not in world.held_instruments:
                return Parsed(None, f"no open position in {key[:40]!r}")
            if frac is None or not Decimal(0) < frac <= Decimal(1):
                return Parsed(None, "fraction must be between 0 and 1")
            return Parsed(ClosePosition(key, frac))
        case "SetAlert" if only("kind", "threshold", "instrument_key"):
            kind, thr = str(a.get("kind", "")), _dec(a.get("threshold"))
            alert_key = str(a["instrument_key"]) if "instrument_key" in a else None
            if kind not in ALERT_KINDS or thr is None or thr <= 0:
                return Parsed(None, "unsupported alert")
            if kind.startswith("price_") and alert_key not in world.instruments:
                return Parsed(None, "a price alert needs a known instrument")
            return Parsed(SetAlert(kind, thr, alert_key))
        case "Freeze" if only("reason"):
            return Parsed(Freeze(str(a.get("reason", "requested by user"))[:100]))
    return Parsed(None, "that command or its arguments are not allowed")


class NaturalLanguageControl:
    def __init__(
        self,
        gateway: AiGateway,
        executor: CommandExecutor,
        *,
        new_token: Callable[[], str] = lambda: secrets.token_urlsafe(12),
    ) -> None:
        self._gateway, self._executor, self._new_token = gateway, executor, new_token
        self._pending: dict[str, PendingCommand] = {}

    async def handle(self, text: str, user_id: str, world: Universe) -> Reply:
        now = self._gateway.clock.now()
        prompt = (
            "Known strategies: " + ", ".join(sorted(world.strategies)[:30])
            + "\nPositions held: " + ", ".join(sorted(world.held_instruments)[:50])
            + "\nUser message:\n" + wrap_untrusted(text, "user_message", max_chars=500)
        )  # fmt: skip
        try:
            res = await self._gateway.call(
                Role.COMMAND_PARSER, COMMAND_SYSTEM, prompt, max_tokens=200, timeout=15
            )
            parsed = validate(parse_output(CommandOutput, res.text), world)
        except MalformedOutput:
            return Reply("I could not understand that. Try a command like /pause or /positions.")
        except (LlmError, RuntimeError) as exc:
            return Reply(
                f"The assistant is unavailable ({type(exc).__name__}); use the explicit commands."
            )
        if parsed.command is None:
            return Reply(parsed.reason)
        cmd = parsed.command
        if not cmd.requires_confirmation:
            return Reply(await self._executor.execute(cmd, user_id))
        token = self._new_token()
        pending = PendingCommand(token, user_id, cmd, now + CONFIRM_TTL, describe(cmd))
        self._pending[token] = pending
        return Reply(f"Confirm within 60 seconds: {pending.summary}", pending)

    async def confirm(self, token: str, user_id: str) -> str:
        """Called by the interface when a human presses the confirm button."""
        now = self._gateway.clock.now()
        pending = self._pending.pop(token, None)  # single use, whatever happens next
        if pending is None:
            return "That confirmation is not valid (already used or unknown)."
        if pending.user_id != user_id:
            return "That confirmation belongs to another user."
        if now > pending.expires_at:
            return "That confirmation expired; ask again."
        return await self._executor.execute(pending.command, user_id)

    def cancel(self, token: str) -> None:
        self._pending.pop(token, None)

    def purge_expired(self) -> int:
        now = self._gateway.clock.now()
        dead = [t for t, p in self._pending.items() if now > p.expires_at]
        for t in dead:
            del self._pending[t]
        return len(dead)

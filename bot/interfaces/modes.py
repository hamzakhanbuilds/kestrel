"""Operating modes and the start-up gate (TASK 4 A.1, A.2).

* ``mode: live`` is the shipped default.  The customer's choice (set through the dashboard, the CLI or
  Telegram) is persisted in ``<data_dir>/mode.json`` so it survives restarts; when the file does not
  exist the configured default (LIVE) applies.  An unreadable or tampered file is an error, never a
  silent fall-back to either mode: nothing starts until a person looks at it.
* Only LIVE and PAPER are operating modes a customer can switch between.  SHADOW (the learning loop's
  signals-only twin) and BACKTEST run *beside* the operating mode and are never persisted as it.
* Switching needs, in this order: trading stopped; open positions flattened (or explicitly confirmed
  as remaining with the broker, unmanaged by the bot); a valid single-use 2FA code.  Every switch is
  written to the journal *before* the new mode is persisted, so there is no unaudited switch.
* Every LIVE start passes through :class:`StartupGate`, which runs the Live Preflight and refuses to
  start trading on any failure.  PAPER starts need no preflight (no real capital).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from bot.core.clock import Clock
from bot.core.enums import Mode
from bot.core.journal import EventType, Journal, NewEvent
from bot.interfaces.files import atomic_write_text
from bot.interfaces.preflight import (
    CheckResult,
    CheckStatus,
    LivePreflight,
    PreflightInputs,
    PreflightReport,
)
from bot.risk.twofactor import ReArmAuthorizer

__all__ = [
    "ModeController",
    "ModeState",
    "ModeStateError",
    "ModeStore",
    "ModeSwitchError",
    "OpenPositionInfo",
    "StartupBlockedError",
    "StartupGate",
    "SwitchResult",
]

SWITCHABLE = (Mode.LIVE, Mode.PAPER)
_HISTORY_LIMIT = 50


class ModeStateError(RuntimeError):
    """``mode.json`` exists but cannot be trusted."""


class ModeSwitchError(RuntimeError):
    """A mode switch was refused; the mode is unchanged.  The message says what to do."""


class StartupBlockedError(RuntimeError):
    """LIVE trading may not start: the preflight failed.  ``report`` has every check."""

    def __init__(self, report: PreflightReport) -> None:
        super().__init__(report.as_text())
        self.report = report


@dataclass(frozen=True)
class ModeState:
    mode: Mode
    changed_at: datetime | None = None
    changed_by: str | None = None
    history: tuple[dict[str, Any], ...] = ()


class ModeStore:
    """The persisted operating mode.  Writes are atomic (temp file, fsync, rename)."""

    def __init__(self, data_dir: Path | str, default: Mode = Mode.LIVE) -> None:
        if default not in SWITCHABLE:
            raise ValueError("the default operating mode must be LIVE or PAPER")
        self.path = Path(data_dir) / "mode.json"
        self.default = default

    def load(self) -> ModeState:
        if not self.path.exists():
            return ModeState(self.default)
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            mode = Mode(raw["mode"])
            if mode not in SWITCHABLE:
                raise ValueError(f"{mode.value} is not an operating mode")
            changed_at = (
                datetime.fromisoformat(raw["changed_at"]) if raw.get("changed_at") else None
            )
            if changed_at is not None and changed_at.tzinfo is None:
                raise ValueError("changed_at is not timezone-aware")
            history = tuple(dict(item) for item in raw.get("history", []))
            return ModeState(mode, changed_at, raw.get("changed_by"), history)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ModeStateError(
                f"{self.path} is unreadable or invalid ({exc}). Trading will not start until it is "
                "fixed: delete the file to return to the default mode, or restore it from a backup."
            ) from exc

    def save(self, state: ModeState) -> None:
        payload = {
            "mode": state.mode.value,
            "changed_at": state.changed_at.isoformat() if state.changed_at else None,
            "changed_by": state.changed_by,
            "history": list(state.history)[-_HISTORY_LIMIT:],
        }
        atomic_write_text(self.path, json.dumps(payload, indent=2))


@dataclass(frozen=True)
class OpenPositionInfo:
    adapter: str
    instrument_key: str
    quantity: Decimal  # signed


@dataclass(frozen=True)
class SwitchResult:
    previous: Mode
    current: Mode
    flattened: int  # positions closed by the switch
    left_open: tuple[OpenPositionInfo, ...]  # positions the customer confirmed stay open
    preflight_required: bool  # the next start in the new mode must pass the Live Preflight
    message: str = field(default="")


class ModeController:
    def __init__(
        self,
        *,
        store: ModeStore,
        authorizer: ReArmAuthorizer,
        clock: Clock,
        trading_active: Callable[[], bool],
        open_positions: Callable[[], Sequence[OpenPositionInfo]],
        journal: Journal | None = None,
        flatten: Callable[[], Awaitable[int]] | None = None,
    ) -> None:
        self._store, self._auth, self._clock = store, authorizer, clock
        self._active, self._positions = trading_active, open_positions
        self._journal, self._flatten = journal, flatten

    @property
    def current(self) -> Mode:
        return self._store.load().mode

    def state(self) -> ModeState:
        return self._store.load()

    async def switch(
        self,
        target: Mode,
        *,
        user: str,
        code: str,
        confirm_open_positions: bool = False,
        flatten: bool = False,
    ) -> SwitchResult:
        previous = self.current
        if target not in SWITCHABLE:
            raise ModeSwitchError(
                f"'{target.value}' is not an operating mode. Choose live or paper; shadow and "
                "backtest run alongside them."
            )
        if target is previous:
            raise ModeSwitchError(f"already in {previous.value} mode")
        if self._active():
            raise ModeSwitchError(
                "trading is running. Stop trading first (pause every strategy and wait for working "
                "orders to finish), then switch."
            )
        remaining = tuple(self._positions())
        if remaining and not flatten and not confirm_open_positions:
            listing = ", ".join(f"{p.instrument_key} ({p.quantity})" for p in remaining[:8])
            raise ModeSwitchError(
                f"{len(remaining)} position(s) are open ({listing}). Flatten them, or confirm that "
                f"they stay open at the broker and will no longer be managed by the bot "
                f"in {previous.value} mode."
            )
        if not self._auth.verify(user, code, self._clock.now()):
            raise ModeSwitchError(
                "2FA code rejected. Enter the current code from your authenticator."
            )
        flattened = 0
        if remaining and flatten:
            if self._flatten is None:
                raise ModeSwitchError(
                    "flattening is not available here; confirm the positions instead"
                )
            flattened = await self._flatten()
            remaining = tuple(self._positions())
            if remaining:
                raise ModeSwitchError(
                    f"{len(remaining)} position(s) are still open after flattening; the mode was not changed"
                )
        now = self._clock.now()
        entry = {
            "at": now.isoformat(),
            "by": user,
            "from": previous.value,
            "to": target.value,
            "flattened": flattened,
            "left_open": [f"{p.adapter}:{p.instrument_key}:{p.quantity}" for p in remaining],
        }
        self._audit(entry)  # a failing audit aborts the switch: no unaudited switches
        state = self._store.load()
        try:
            self._store.save(ModeState(target, now, user, (*state.history, entry)))
        except OSError as exc:
            raise ModeSwitchError(
                f"could not save the new mode ({exc}); the mode is unchanged"
            ) from exc
        return SwitchResult(
            previous=previous,
            current=target,
            flattened=flattened,
            left_open=remaining,
            preflight_required=target is Mode.LIVE,
            message=f"switched from {previous.value} to {target.value}"
            + (
                "; the Live Preflight must pass before trading starts"
                if target is Mode.LIVE
                else ""
            ),
        )

    def _audit(self, entry: dict[str, Any]) -> None:
        if self._journal is None:
            return
        try:
            self._journal.append(
                NewEvent(event_type=EventType.CONFIG_CHANGE, payload={"mode_switch": entry})
            )
        except Exception as exc:
            raise ModeSwitchError(
                f"could not write the audit record ({exc}); the mode is unchanged"
            ) from exc


class StartupGate:
    """Decides whether trading may start in the persisted mode.  LIVE needs a passing preflight."""

    def __init__(
        self,
        mode_store: ModeStore,
        preflight_inputs: Callable[[], PreflightInputs],
        clock: Clock,
    ) -> None:
        self._store = mode_store
        self._inputs = preflight_inputs
        self._clock = clock

    async def authorize_start(self) -> tuple[Mode, PreflightReport | None]:
        mode = self._store.load().mode
        if mode is not Mode.LIVE:
            return mode, None
        try:
            report = await LivePreflight(self._inputs()).run()
        except Exception as exc:  # the inputs could not even be built: fail closed
            report = PreflightReport(
                self._clock.now(),
                (
                    CheckResult(
                        "preflight",
                        CheckStatus.FAIL,
                        f"the preflight could not run: {exc!r}",
                        "check the configuration and the broker connection, then start again",
                    ),
                ),
            )
        if not report.passed:
            raise StartupBlockedError(report)
        return mode, report

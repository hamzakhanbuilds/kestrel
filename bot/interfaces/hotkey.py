"""A local hotkey for the kill switch (TASK 4 Part D).

A global key combination that asks the running bot to **freeze** (stop new orders, cancel working ones; positions keep their
stops).  It goes through the same control socket as the CLI, so it is audited with source ``hotkey`` and the same operating-system
user check applies.  It never flattens by default: a stray key press must not close a portfolio.  ``action="flatten"`` is an
explicit opt-in.

Global hotkeys need an operating-system hook.  :class:`PynputBackend` uses the optional ``pynput`` package
(``pip install trading-bot[hotkey]``); macOS asks for the Accessibility permission the first time, and Wayland desktops do not
allow global hooks at all.  Where that is unavailable, bind any OS-level shortcut to ``bot freeze`` instead: it is the same
operation.  A double trigger within ``debounce`` seconds counts once.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any, Protocol

from bot.interfaces.control_socket import ControlClient
from bot.interfaces.service import ControlError

__all__ = [
    "DEFAULT_COMBO",
    "HotkeyBackend",
    "HotkeyKillSwitch",
    "HotkeyUnavailableError",
    "PynputBackend",
]

DEFAULT_COMBO = "<ctrl>+<alt>+<shift>+k"


class HotkeyUnavailableError(RuntimeError):
    """The platform or the optional package cannot provide a global hotkey."""


class HotkeyBackend(Protocol):
    def start(self, combo: str, callback: Callable[[], None]) -> None: ...

    def stop(self) -> None: ...


class PynputBackend:
    def __init__(self) -> None:
        self._listener: Any = None

    def start(self, combo: str, callback: Callable[[], None]) -> None:
        try:
            from pynput import keyboard  # noqa: PLC0415 - optional dependency
        except (
            Exception
        ) as exc:  # ImportError, or a missing display/accessibility permission at import time
            raise HotkeyUnavailableError(
                "global hotkeys need the optional 'pynput' package and a desktop session that allows them. "
                "Install it with `pip install trading-bot[hotkey]`, or bind an OS shortcut to `bot freeze`."
            ) from exc
        self._listener = keyboard.GlobalHotKeys({combo: callback})
        self._listener.start()

    def stop(self) -> None:
        if self._listener is not None:
            self._listener.stop()
            self._listener = None


class HotkeyKillSwitch:
    def __init__(
        self,
        client: ControlClient | Any,
        *,
        combo: str = DEFAULT_COMBO,
        action: str = "freeze",
        backend: HotkeyBackend | None = None,
        debounce: float = 3.0,
        clock: Callable[[], float] = time.monotonic,
        notify: Callable[[str], None] = lambda message: None,
    ) -> None:
        if action not in ("freeze", "flatten"):
            raise ValueError("the hotkey action must be freeze or flatten")
        self.client, self.combo, self.action = client, combo, action
        self.backend = backend or PynputBackend()
        self._debounce, self._clock, self._notify = debounce, clock, notify
        self._last: float | None = None
        self.triggered = 0

    def start(self) -> None:
        self.backend.start(self.combo, self._on_press)

    def stop(self) -> None:
        self.backend.stop()

    def _on_press(self) -> None:
        self.trigger()

    def trigger(self) -> bool:
        """Ask the bot to freeze (or flatten).  Returns whether a request was sent; never raises into the key hook."""
        now = self._clock()
        if self._last is not None and now - self._last < self._debounce:
            return False
        self._last = now
        try:
            result = self.client.call(self.action, {"reason": "local hotkey"}, source="hotkey")
        except ControlError as exc:
            self._notify(f"Kill switch hotkey: NOT sent ({exc})")
            return False
        except Exception as exc:  # the OS key hook must never be taken down by an error here
            self._notify(f"Kill switch hotkey failed: {type(exc).__name__}")
            return False
        self.triggered += 1
        self._notify(f"Kill switch hotkey: {self.action} -> {result.get('state', 'sent')}")
        return True

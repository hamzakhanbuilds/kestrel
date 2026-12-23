"""Per-user display preferences for the dashboard (Task 8): which mode of the interface, theme, language, privacy, the guide.

These are *display* choices only. Nothing here can reach a risk limit, a strategy, the trading mode or a broker setting:
the model has no such field, rejects unknown ones, and the store writes only ``<data_dir>/ui_preferences.json``.
Switching Easy, Standard or Pro changes how much the page shows, never what the bot does (Task 8 rule 2).
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

__all__ = ["Preferences", "PreferencesStore", "SetupProgress", "notification_kind"]


NotificationKind = Literal["fills", "breakers", "broker_problems", "daily_summary"]


def _all_notifications_on() -> dict[NotificationKind, bool]:
    return {"fills": True, "breakers": True, "broker_problems": True, "daily_summary": True}


# Which kind of message an alert code belongs to. A code that isn't listed is a kind nobody can mute.
_KIND_PREFIXES: dict[NotificationKind, tuple[str, ...]] = {
    "fills": ("oms.fill",),
    "breakers": ("breaker.", "risk.breaker"),
    "broker_problems": (
        "runtime.connect",
        "runtime.outage",
        "runtime.recovery",
        "oms.adapter",
        "oms.reconcil",
        "reconcil",
        "token",
        "session",
    ),
    "daily_summary": ("ai.daily_summary",),
}


def notification_kind(code: str) -> NotificationKind | None:
    for kind, prefixes in _KIND_PREFIXES.items():
        if code.startswith(prefixes):
            return kind
    return None


class SetupProgress(BaseModel):
    """Milestones the Easy Home checklist tracks that the bot can't see by itself (the rest come from live state)."""

    model_config = ConfigDict(extra="forbid")

    tried_paper: bool = False
    check_passed: bool = False  # the start-up check has passed at least once
    profile_chosen: bool = False  # a risk profile was picked on purpose, not just the default

    @model_validator(mode="before")
    @classmethod
    def _forget_lessons(cls, data: object) -> object:
        """Preferences saved while there were lessons still carry their progress; drop it."""
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if k not in ("first_lesson_done", "lessons_done")}
        return data


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ui_mode: Literal["easy", "standard", "pro"] = "easy"  # new users start in Easy
    theme: Literal["system", "light", "dark"] = "system"
    language: Literal["en", "ar", "hi"] = "en"
    privacy_default: bool = False
    guide_visible: bool = True
    sound: bool = False  # off by default (Task 8 Phase 6)
    notifications: dict[NotificationKind, bool] = Field(default_factory=_all_notifications_on)
    setup: SetupProgress = Field(default_factory=SetupProgress)
    # which account the page is showing (Task 9); display only, it is never where an order goes
    active_account: str = Field(default="all", pattern=r"^(all|[a-z0-9][a-z0-9_\-:]{0,31})$")


class PreferencesStore:
    """``<data_dir>/ui_preferences.json`` (mode 0600), one entry per dashboard user."""

    def __init__(self, data_dir: Path | str) -> None:
        self.path = Path(data_dir) / "ui_preferences.json"
        self._lock = threading.Lock()

    def _load_all(self) -> dict[str, dict[str, object]]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}  # a damaged file falls back to defaults; it never blocks sign-in or trading
        return raw if isinstance(raw, dict) else {}

    def is_muted(self, code: str) -> bool:
        """True when this kind of message is switched off by every dashboard user who has chosen anything. With no choices
        saved, or an unclassified code, nothing is muted."""
        kind = notification_kind(code)
        if kind is None:
            return False
        users = list(self._load_all().values())
        if not users:
            return False
        for entry in users:
            try:
                prefs = Preferences.model_validate(entry)
            except ValueError:
                return False  # a damaged entry never silences anything
            if prefs.notifications.get(kind, True):
                return False
        return True

    def get(self, user: str) -> Preferences:
        with self._lock:
            entry = self._load_all().get(user)
        try:
            return Preferences.model_validate(entry or {})
        except ValueError:
            return Preferences()

    def update(self, user: str, changes: dict[str, object]) -> Preferences:
        """Merge ``changes`` into the user's preferences; unknown or invalid fields raise ``ValueError``."""
        with self._lock:
            everything = self._load_all()
            current = everything.get(user) or {}
            merged = {**Preferences.model_validate(current).model_dump(), **changes}
            prefs = Preferences.model_validate(merged)
            everything[user] = prefs.model_dump()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(everything, indent=1, sort_keys=True), encoding="utf-8")
            os.chmod(tmp, 0o600)
            tmp.replace(self.path)
            return prefs

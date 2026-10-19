"""Live ramp-up (SPEC §1.2): half size for the first live trading days and after a strategy
version change.

A day counts once the account has had at least one approved LIVE order on it; a strategy's
counter restarts whenever its version changes.  Paper, backtest and shadow modes are not ramped.
Turning the ramp-up off takes two things: ``ramp_up_enabled: false`` in the signed limits *and* a
recorded acknowledgment (who, when, the text they confirmed).  Without the acknowledgment the
ramp-up stays on, and a seller ceiling can forbid switching it off at all.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from bot.core.enums import Mode
from bot.risk.limits import RiskLimits
from bot.risk.state import StateStore

__all__ = ["RampStatus", "RampUpTracker"]

_ONE = Decimal(1)


@dataclass(frozen=True)
class RampStatus:
    multiplier: Decimal
    account_days: int  # distinct live trading days including today
    strategy_days: int
    reason: str


class RampUpTracker:
    _KEY = "ramp_up"

    def __init__(self, store: StateStore) -> None:
        self._store = store
        state = store.load(self._KEY) or {}
        self._live_days: set[str] = set(state.get("live_days", []))
        self._strategies: dict[str, dict[str, Any]] = dict(state.get("strategies", {}))
        self._ack: dict[str, str] | None = state.get("disable_ack")
        # accounts connected later count their own live days (Task 9): a new account starts its own
        # ramp-up; accounts there before keep the installation's count (no change on upgrade)
        self._accounts: dict[str, set[str]] = {
            a: set(d) for a, d in state.get("accounts", {}).items()
        }

    def _persist(self) -> None:
        self._store.save(
            self._KEY,
            {
                "live_days": sorted(self._live_days),
                "strategies": self._strategies,
                "disable_ack": self._ack,
                "accounts": {a: sorted(d) for a, d in sorted(self._accounts.items())},
            },
        )

    @property
    def disable_acknowledged(self) -> bool:
        return self._ack is not None

    def register_account(self, account: str) -> None:
        """A newly connected account: from now on it counts its own live days."""
        if account not in self._accounts:
            self._accounts[account] = set()
            self._persist()

    def status(
        self,
        limits: RiskLimits,
        mode: Mode,
        strategy_id: str,
        version: str,
        trading_day: date,
        *,
        account: str | None = None,
    ) -> RampStatus:
        if mode is not Mode.LIVE:
            return RampStatus(_ONE, 0, 0, f"no ramp-up in {mode.value} mode")
        today = trading_day.isoformat()
        own = self._accounts.get(account) if account is not None else None
        account_days = len((own if own is not None else self._live_days) | {today})
        entry = self._strategies.get(strategy_id)
        strat_days_set = set(entry["days"]) if entry and entry.get("version") == version else set()
        strategy_days = len(strat_days_set | {today})
        if not limits.ramp_up_enabled and self.disable_acknowledged:
            return RampStatus(_ONE, account_days, strategy_days, "ramp-up disabled (acknowledged)")
        note = "" if limits.ramp_up_enabled else " (disable requested but not acknowledged)"
        if account_days <= limits.ramp_up_days:
            return RampStatus(
                limits.ramp_up_multiplier,
                account_days,
                strategy_days,
                f"live day {account_days} of {limits.ramp_up_days}{note}",
            )
        if strategy_days <= limits.ramp_up_days:
            return RampStatus(
                limits.ramp_up_multiplier,
                account_days,
                strategy_days,
                f"strategy {strategy_id} v{version} day {strategy_days} "
                f"of {limits.ramp_up_days}{note}",
            )
        return RampStatus(_ONE, account_days, strategy_days, "ramp-up complete")

    def record_approval(
        self,
        mode: Mode,
        strategy_id: str,
        version: str,
        trading_day: date,
        *,
        account: str | None = None,
    ) -> None:
        """Count ``trading_day`` as a live trading day for the account and the strategy version."""
        if mode is not Mode.LIVE:
            return
        today = trading_day.isoformat()
        changed = today not in self._live_days
        self._live_days.add(today)
        own = self._accounts.get(account) if account is not None else None
        if own is not None and today not in own:
            own.add(today)
            changed = True
        entry = self._strategies.get(strategy_id)
        if entry is None or entry.get("version") != version:
            self._strategies[strategy_id] = {"version": version, "days": [today]}
            changed = True
        elif today not in entry["days"]:
            entry["days"] = sorted({*entry["days"], today})
            changed = True
        if changed:
            self._persist()

    def acknowledge_disable(self, user: str, text: str, at: datetime) -> None:
        """Record the customer's explicit acknowledgment for switching the ramp-up off."""
        if not user.strip() or len(text.strip()) < 10:
            raise ValueError("an acknowledgment needs the user and the confirmed warning text")
        self._ack = {"user": user, "text": text, "at": at.isoformat()}
        self._persist()

    def withdraw_disable(self) -> None:
        self._ack = None
        self._persist()

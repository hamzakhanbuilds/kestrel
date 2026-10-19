"""Portfolio / account circuit breakers (SPEC §8.3, TASK 2 §2.5).

All measured on equity **including unrealized P&L, in base currency**:

* daily loss  >= limit -> no new entries for the rest of that trading day
* weekly loss >= limit -> no new entries until the next ISO week
* drawdown from the equity high-water mark >= limit -> full stop until a manual re-arm with 2FA
* N consecutive losing trades in one strategy -> that strategy is paused for the day
* the volatility breaker is stateless (sizing multiplier; see the engine)

Every trip is persisted before it is reported, and state is reloaded at start-up: a restart
never resets a halt.  If persisting fails the in-memory halt still applies (fail closed).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from bot.core.money import Money
from bot.risk.alerts import Alert, AlertLevel, AlertSink
from bot.risk.errors import StateError
from bot.risk.limits import RiskLimits
from bot.risk.state import StateStore
from bot.risk.twofactor import ReArmAuthorizer

__all__ = ["BreakerBoard", "BreakerState"]

_HUNDRED = Decimal(100)


def _week_id(day: date) -> str:
    year, week, _ = day.isocalendar()
    return f"{year}-W{week:02d}"


@dataclass(frozen=True)
class BreakerState:
    """Read-only view for the dashboard and reports."""

    currency: str | None
    high_water_mark: Decimal | None
    day: str | None
    day_start_equity: Decimal | None
    week: str | None
    week_start_equity: Decimal | None
    daily_halt: bool
    weekly_halt: bool
    drawdown_halt: bool
    paused_strategies: tuple[str, ...]
    consecutive_losses: dict[str, int]


class BreakerBoard:
    def __init__(
        self, store: StateStore, alerts: AlertSink, key: str = "breakers", label: str = ""
    ) -> None:
        """``key`` is where the state lives; ``label`` names the account when this board is one account's own."""
        self._store = store
        self._alerts = alerts
        self._key = key
        self._label = label
        self._s: dict[str, Any] = store.load(self._key) or {}
        self._s.setdefault("strategies", {})

    # ------------------------------------------------------------------ persistence helpers
    def _persist(self) -> None:
        try:
            self._store.save(self._key, self._s)
        except StateError:
            # The halt stays in force in memory; the caller will also see the failure.
            raise

    def _dec(self, name: str) -> Decimal | None:
        value = self._s.get(name)
        return Decimal(value) if value is not None else None

    def _alert(self, now: datetime, code: str, message: str, **details: Any) -> None:
        if self._label:
            message, details = (
                f"account {self._label}: {message}",
                {**details, "account": self._label},
            )
        self._alerts.emit(Alert(AlertLevel.CRITICAL, code, message, now, details))

    # ------------------------------------------------------------------ updates
    def observe_equity(
        self, equity: Money, trading_day: date, now: datetime, limits: RiskLimits
    ) -> list[str]:
        """Update high-water mark and period anchors; trip breakers.  Returns newly tripped ones."""
        if equity.amount <= 0:
            raise StateError("equity must be positive to evaluate breakers")
        currency = self._s.get("currency")
        if currency is not None and currency != equity.currency:
            raise StateError(
                f"breaker state is in {currency} but equity arrived in {equity.currency}; "
                "base currency changes need a manual reset"
            )
        before = dict(self._s)
        value = equity.amount
        self._s["currency"] = equity.currency
        day, week = trading_day.isoformat(), _week_id(trading_day)
        if self._s.get("day") != day:
            self._s["day"], self._s["day_start"] = day, format(value, "f")
        if self._s.get("week") != week:
            self._s["week"], self._s["week_start"] = week, format(value, "f")
        hwm = self._dec("hwm")
        if hwm is None or value > hwm:
            self._s["hwm"] = format(value, "f")
            hwm = value

        tripped: list[str] = []
        day_start, week_start = self._dec("day_start"), self._dec("week_start")
        assert day_start is not None and week_start is not None
        daily_loss = (day_start - value) / day_start * _HUNDRED
        weekly_loss = (week_start - value) / week_start * _HUNDRED
        drawdown = (hwm - value) / hwm * _HUNDRED
        if daily_loss >= limits.max_daily_loss_pct and self._s.get("daily_halt_day") != day:
            self._s["daily_halt_day"] = day
            tripped.append("daily_loss")
        if weekly_loss >= limits.max_weekly_loss_pct and self._s.get("weekly_halt_week") != week:
            self._s["weekly_halt_week"] = week
            tripped.append("weekly_loss")
        if drawdown >= limits.max_drawdown_pct and not self._s.get("drawdown_halt"):
            self._s["drawdown_halt"] = {
                "since": now.isoformat(),
                "equity": format(value, "f"),
                "hwm": format(hwm, "f"),
            }
            tripped.append("drawdown")
        if self._s != before:
            self._persist()
        messages = {
            "daily_loss": f"daily loss {daily_loss:.2f}% hit the "
            f"{limits.max_daily_loss_pct}% limit: no new entries until the next session",
            "weekly_loss": f"weekly loss {weekly_loss:.2f}% hit the {limits.max_weekly_loss_pct}% "
            "limit: no new entries until next week",
            "drawdown": f"drawdown {drawdown:.2f}% from the high-water mark hit the "
            f"{limits.max_drawdown_pct}% limit: trading stopped until re-armed with 2FA",
        }
        for name in tripped:
            self._alert(now, f"breaker.{name}", messages[name], equity=format(value, "f"))
        return tripped

    def on_trade_closed(
        self,
        strategy_id: str,
        pnl_base: Money,
        trading_day: date,
        now: datetime,
        limits: RiskLimits,
    ) -> bool:
        """Count consecutive losses; returns True if the strategy was paused by this trade."""
        entry = self._s["strategies"].setdefault(strategy_id, {"losses": 0, "paused_day": None})
        paused = False
        if pnl_base.amount < 0:
            entry["losses"] = int(entry["losses"]) + 1
            if entry["losses"] >= limits.consecutive_loss_limit:
                entry["paused_day"] = trading_day.isoformat()
                entry["losses"] = 0
                paused = True
        else:
            entry["losses"] = 0
        self._persist()
        if paused:
            self._alert(
                now,
                "breaker.consecutive_losses",
                f"strategy {strategy_id} paused for {trading_day}: "
                f"{limits.consecutive_loss_limit} consecutive losses",
            )
        return paused

    # ------------------------------------------------------------------ queries
    def entry_block_reason(self, strategy_id: str, trading_day: date) -> str | None:
        """Why new entries are blocked right now (``None`` if they are not)."""
        if self._s.get("drawdown_halt"):
            return "max-drawdown breaker tripped: trading stopped until re-armed with 2FA"
        if self._s.get("weekly_halt_week") == _week_id(trading_day):
            return "weekly-loss breaker tripped: no new entries until next week"
        if self._s.get("daily_halt_day") == trading_day.isoformat():
            return "daily-loss breaker tripped: no new entries until the next session"
        entry = self._s["strategies"].get(strategy_id)
        if entry and entry.get("paused_day") == trading_day.isoformat():
            return f"strategy {strategy_id} paused for today after consecutive losses"
        return None

    @property
    def drawdown_halted(self) -> bool:
        return bool(self._s.get("drawdown_halt"))

    def state(self, trading_day: date) -> BreakerState:
        today = trading_day.isoformat()
        strategies = self._s["strategies"]
        return BreakerState(
            currency=self._s.get("currency"),
            high_water_mark=self._dec("hwm"),
            day=self._s.get("day"),
            day_start_equity=self._dec("day_start"),
            week=self._s.get("week"),
            week_start_equity=self._dec("week_start"),
            daily_halt=self._s.get("daily_halt_day") == today,
            weekly_halt=self._s.get("weekly_halt_week") == _week_id(trading_day),
            drawdown_halt=self.drawdown_halted,
            paused_strategies=tuple(
                sorted(s for s, e in strategies.items() if e.get("paused_day") == today)
            ),
            consecutive_losses={s: int(e.get("losses", 0)) for s, e in strategies.items()},
        )

    # ------------------------------------------------------------------ re-arm
    def rearm_drawdown(
        self, user: str, code: str, authorizer: ReArmAuthorizer, now: datetime, new_hwm: Money
    ) -> bool:
        """Clear the drawdown halt after 2FA.  The high-water mark restarts at current equity so
        the same drawdown does not immediately re-trip."""
        if not self.drawdown_halted:
            return True
        if not authorizer.verify(user, code, now):
            self._alert(now, "breaker.rearm_denied", f"drawdown re-arm by {user} failed 2FA")
            return False
        self._s["drawdown_halt"] = None
        self._s["hwm"] = format(new_hwm.amount, "f")
        self._s.setdefault("rearm_history", []).append({"user": user, "at": now.isoformat()})
        self._persist()
        self._alerts.emit(
            Alert(AlertLevel.WARNING, "breaker.rearmed", f"drawdown halt re-armed by {user}", now)
        )
        return True

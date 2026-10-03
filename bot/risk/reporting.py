"""Read-only risk reporting (TASK 2 §2.8) - the only risk module the AI layer and the learning
loop may import.  Nothing here can change limits, breakers or the kill switch, sign anything or
reach a key.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Protocol

from bot.core.decimals import ZERO
from bot.core.enums import Mode
from bot.core.money import Money
from bot.risk.breakers import BreakerState
from bot.risk.context import RiskContext
from bot.risk.decision import Decision
from bot.risk.limits import RiskLimits
from bot.risk.rampup import RampStatus
from bot.risk.switch_state import KillSwitchState

__all__ = ["LimitUtilization", "RiskReadOnlyView", "RiskReportingSource"]

_HUNDRED = Decimal(100)


@dataclass(frozen=True)
class LimitUtilization:
    name: str
    current: Decimal
    limit: Decimal
    unit: str  # "%", "x", "count"

    @property
    def used_pct(self) -> Decimal:
        return ZERO if self.limit == 0 else self.current / self.limit * _HUNDRED


class RiskReportingSource(Protocol):
    """What the view reads from (the assembled Risk Engine components)."""

    def effective_limits(self) -> RiskLimits: ...

    def breaker_state(self, trading_day: date) -> BreakerState: ...

    def kill_switch_state(self) -> KillSwitchState: ...

    def ramp_status(self, mode: Mode, strategy_id: str, version: str, day: date) -> RampStatus: ...

    def recent_decisions(self, n: int) -> list[Decision]: ...

    @property
    def base_currency(self) -> str: ...


class RiskReadOnlyView:
    def __init__(self, source: RiskReportingSource) -> None:
        self._source = source

    def limits(self) -> RiskLimits:
        return self._source.effective_limits()

    def breakers(self, trading_day: date) -> BreakerState:
        return self._source.breaker_state(trading_day)

    def kill_switch(self) -> KillSwitchState:
        return self._source.kill_switch_state()

    def ramp_up(self, mode: Mode, strategy_id: str, version: str, day: date) -> RampStatus:
        return self._source.ramp_status(mode, strategy_id, version, day)

    def recent_decisions(self, n: int = 20) -> list[dict[str, Any]]:
        """Last ``n`` decisions with their reasons (plain dicts, safe to render or send)."""
        return [
            {
                "decision_id": d.decision_id,
                "at": d.evaluated_at.isoformat(),
                "kind": d.kind.value,
                "approved": d.approved,
                "reason": d.reason,
                "rejected_by": d.rejected_by,
                "fault": d.fault,
                "quantity": str(d.sizing.quantity) if d.sizing else None,
            }
            for d in self._source.recent_decisions(n)
        ]

    def utilization(self, ctx: RiskContext) -> list[LimitUtilization]:
        """Current use of each portfolio limit, from the book in ``ctx`` (base currency)."""
        limits = self.limits()
        base = self._source.base_currency
        equity = Money.total((ctx.fx.convert(a.summary.equity, base) for a in ctx.accounts), base)
        eq = equity.amount
        if eq <= 0:
            return []
        by_key: dict[str, Decimal] = {}
        leveraged = ZERO
        for item in ctx.book:
            local = item.spec.notional(item.mark_price, item.position.quantity)
            amount = ctx.fx.convert(local, base).amount
            by_key[item.key] = by_key.get(item.key, ZERO) + amount
            if item.position.product.value not in ("CNC", "CASH"):
                leveraged += abs(amount)
        gross = sum((abs(v) for v in by_key.values()), ZERO)
        net = abs(sum(by_key.values(), ZERO))
        largest = max((abs(v) for v in by_key.values()), default=ZERO)
        state = self.breakers(ctx.trading_day)
        out = [
            LimitUtilization("gross_exposure", gross / eq, limits.max_gross_exposure, "x"),
            LimitUtilization("net_exposure", net / eq, limits.net_exposure_cap, "x"),
            LimitUtilization("leverage", leveraged / eq, limits.max_leverage, "x"),
            LimitUtilization(
                "open_positions",
                Decimal(sum(1 for v in by_key.values() if v != 0)),
                Decimal(limits.max_open_positions),
                "count",
            ),
            LimitUtilization(
                "largest_instrument", largest / eq * _HUNDRED, limits.max_per_instrument_pct, "%"
            ),
        ]
        if state.day_start_equity:
            loss = max(ZERO, (state.day_start_equity - eq) / state.day_start_equity * _HUNDRED)
            out.append(LimitUtilization("daily_loss", loss, limits.max_daily_loss_pct, "%"))
        if state.week_start_equity:
            loss = max(ZERO, (state.week_start_equity - eq) / state.week_start_equity * _HUNDRED)
            out.append(LimitUtilization("weekly_loss", loss, limits.max_weekly_loss_pct, "%"))
        if state.high_water_mark:
            dd = max(ZERO, (state.high_water_mark - eq) / state.high_water_mark * _HUNDRED)
            out.append(LimitUtilization("drawdown", dd, limits.max_drawdown_pct, "%"))
        return out

    def strategy_risk(self, ctx: RiskContext) -> dict[str, Decimal]:
        """Open risk at stop per strategy, % of equity (no stop: the whole notional counts)."""
        base = self._source.base_currency
        equity = Money.total((ctx.fx.convert(a.summary.equity, base) for a in ctx.accounts), base)
        if equity.amount <= 0:
            return {}
        out: dict[str, Decimal] = {}
        for item in ctx.book:
            per_unit = (
                abs(item.mark_price - item.stop_price)
                if item.stop_price is not None
                else abs(item.mark_price)
            )
            local = Money(
                amount=abs(item.position.quantity)
                * per_unit
                * item.spec.multiplier
                / item.spec.price_divisor,
                currency=item.spec.instrument.currency,
            )
            risk = ctx.fx.convert(local, base).amount / equity.amount * _HUNDRED
            name = item.strategy_id or "unassigned"
            out[name] = out.get(name, ZERO) + risk
        return out

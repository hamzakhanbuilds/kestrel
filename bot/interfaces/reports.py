"""Daily and weekly reports (TASK 4 Part D; the PDF and monthly statement build on these in Task 5).

A :class:`Report` is plain data (a title, a few sections of label/value rows) that renders as text for Telegram and e-mail, as JSON
for the dashboard, and as a PDF in ``bot.interfaces.pdf_reports``.  Everything is computed from the journal and the control plane:
nothing is estimated, and figures that cannot be computed say so instead of showing zero.  Reports describe what happened; they
carry the standing reminder that past results do not predict future results and never project returns.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from bot.core.journal.records import TradeRecord
from bot.interfaces.service import ControlPlane

__all__ = [
    "PERIODS",
    "Report",
    "Section",
    "build_daily_report",
    "build_monthly_report",
    "build_period_report",
    "build_report",
    "build_weekly_report",
]

REMINDER = "Past results do not predict future results. This report describes what happened; it is not advice."
_ZERO = Decimal(0)


@dataclass(frozen=True)
class Section:
    heading: str
    rows: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Report:
    title: str
    period_start: datetime
    period_end: datetime
    sections: tuple[Section, ...] = field(default=())
    footer: str = REMINDER

    def as_text(self) -> str:
        lines = [self.title, f"{self.period_start:%Y-%m-%d} to {self.period_end:%Y-%m-%d}", ""]
        for section in self.sections:
            lines.append(section.heading)
            lines.extend(f"  {label}: {value}" for label, value in section.rows)
            lines.append("")
        lines.append(self.footer)
        return "\n".join(lines)


def _money(value: Decimal | None, currency: str) -> str:
    return "n/a" if value is None else f"{value:,.2f} {currency}"


def _trade_rows(trades: Sequence[TradeRecord], currency: str) -> tuple[tuple[str, str], ...]:
    mine = [t for t in trades if t.pnl_base.currency == currency]
    if not mine:
        return (("Closed trades", "0"),)
    pnl = [t.pnl_base.amount for t in mine]
    wins = [p for p in pnl if p > 0]
    losses = [p for p in pnl if p < 0]
    gross_win, gross_loss = sum(wins, _ZERO), -sum(losses, _ZERO)
    rows = [
        ("Closed trades", str(len(mine))),
        ("Net result", _money(sum(pnl, _ZERO), currency)),
        ("Winning / losing", f"{len(wins)} / {len(losses)}"),
        (
            "Profit factor",
            f"{gross_win / gross_loss:.2f}" if gross_loss > 0 else "n/a (nothing to divide by)",
        ),
        ("Best trade", _money(max(pnl), currency)),
        ("Worst trade", _money(min(pnl), currency)),
        ("Costs paid", _money(sum((t.costs.amount for t in mine), _ZERO), currency)),
    ]
    return tuple(rows)


def _by_strategy(trades: Sequence[TradeRecord], currency: str) -> tuple[tuple[str, str], ...]:
    totals: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    counts: dict[str, int] = defaultdict(int)
    for t in trades:
        if t.pnl_base.currency == currency:
            totals[t.strategy_id] += t.pnl_base.amount
            counts[t.strategy_id] += 1
    return tuple(
        (sid, f"{_money(totals[sid], currency)} over {counts[sid]} trade(s)")
        for sid in sorted(totals)
    ) or (("(no closed trades)", ""),)


async def build_period_report(
    plane: ControlPlane, title: str, start: datetime, end: datetime
) -> Report:
    pnl = await plane.pnl()
    status = plane.status()
    risk = await plane.risk()
    trades = plane.journal.trades(since=start, until=end)
    cur = pnl.currency
    breakers = risk["breakers"]
    return Report(
        title,
        start,
        end,
        (
            Section(
                "Account",
                (
                    ("Mode", status.mode.value),
                    (
                        "Equity",
                        _money(pnl.equity, cur)
                        + (" (incomplete: an account could not be read)" if pnl.partial else ""),
                    ),
                    ("Open positions", str(status.open_positions)),
                    ("Kill switch", status.kill_switch.value),
                ),
            ),
            Section("Trades", _trade_rows(trades, cur)),
            Section("By strategy", _by_strategy(trades, cur)),
            Section(
                "Risk",
                (
                    ("Daily halt", "TRIPPED" if breakers.daily_halt else "ok"),
                    ("Weekly halt", "TRIPPED" if breakers.weekly_halt else "ok"),
                    ("Drawdown halt", "TRIPPED" if breakers.drawdown_halt else "ok"),
                    ("Paused strategies", ", ".join(breakers.paused_strategies) or "none"),
                    (
                        "Reconciliation",
                        "; ".join(f"{a}: {r}" for a, r in status.reconciliation.items()) or "clean",
                    ),
                ),
            ),
        ),
    )


async def build_daily_report(plane: ControlPlane, day: datetime | None = None) -> Report:
    end = day or plane.clock.now()
    start = datetime(end.year, end.month, end.day, tzinfo=end.tzinfo)
    return await build_period_report(plane, "Daily report", start, start + timedelta(days=1))


async def build_weekly_report(plane: ControlPlane, day: datetime | None = None) -> Report:
    end = day or plane.clock.now()
    midnight = datetime(end.year, end.month, end.day, tzinfo=end.tzinfo)
    start = midnight - timedelta(days=midnight.weekday())
    return await build_period_report(plane, "Weekly report", start, start + timedelta(days=7))


def _daily_results(
    trades: Sequence[TradeRecord], currency: str
) -> tuple[tuple[tuple[str, str], ...], Decimal]:
    """Net realised result per UTC day, and the largest peak-to-trough fall of the running total (0 if it never fell)."""
    per_day: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    for t in sorted(trades, key=lambda t: t.closed_at):
        if t.pnl_base.currency == currency:
            per_day[t.closed_at.astimezone(UTC).strftime("%Y-%m-%d")] += t.pnl_base.amount
    rows, running, peak, worst = [], _ZERO, _ZERO, _ZERO
    for day in sorted(per_day):
        running += per_day[day]
        peak = max(peak, running)
        worst = max(worst, peak - running)
        rows.append((day, _money(per_day[day], currency)))
    return tuple(rows) or (("(no closed trades)", ""),), worst


async def build_monthly_report(plane: ControlPlane, day: datetime | None = None) -> Report:
    """The monthly performance statement: the period report plus the day-by-day realised results.

    It states what was realised in the calendar month (UTC).  It does not compute a percentage return, because the account's
    balance at the start of the month is not recorded in the journal and a guessed denominator would be a made-up number.
    """
    end = day or plane.clock.now()
    start = datetime(end.year, end.month, 1, tzinfo=UTC)
    following = datetime(start.year + (start.month == 12), start.month % 12 + 1, 1, tzinfo=UTC)
    base = await build_period_report(plane, "Monthly performance statement", start, following)
    currency = (await plane.pnl()).currency
    rows, fall = _daily_results(plane.journal.trades(since=start, until=following), currency)
    extra = (
        Section("Day by day (realised, UTC)", rows),
        Section(
            "Largest fall of the running realised total",
            (("Peak to trough", _money(fall, currency)),),
        ),
    )
    return Report(
        base.title,
        base.period_start,
        base.period_end - timedelta(days=1),
        (*base.sections, *extra),
        base.footer,
    )


PERIODS = ("daily", "weekly", "monthly")


async def build_report(plane: ControlPlane, period: str) -> Report:
    if period == "daily":
        return await build_daily_report(plane)
    if period == "weekly":
        return await build_weekly_report(plane)
    if period == "monthly":
        return await build_monthly_report(plane)
    raise ValueError(f"unknown report period {period!r}; choose from {', '.join(PERIODS)}")

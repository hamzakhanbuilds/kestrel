"""Prometheus metrics (SPEC §3, gap G-01): the text exposition format, built from the control plane's own views.

No client library: the format is a few lines of text, and fewer dependencies means less to audit.  Only what an operator
alerts on is exported - state, halts, positions, equity - never credentials, order contents or customer data.  The dashboard
serves it at ``/metrics`` behind a bearer token (disabled when none is configured).
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal
from typing import TYPE_CHECKING

from bot.risk.switch_state import KillSwitchState

if TYPE_CHECKING:
    from bot.interfaces.service import ControlPlane

__all__ = ["CONTENT_TYPE", "render_metrics"]

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _line(name: str, value: Decimal | int | float | bool, **labels: str) -> str:
    text = ",".join(f'{k}="{_escape(v)}"' for k, v in labels.items())
    number = (
        format(value, "f")
        if isinstance(value, Decimal)
        else str(int(value) if isinstance(value, bool) else value)
    )
    return f"{name}{{{text}}} {number}" if text else f"{name} {number}"


def _family(name: str, help_text: str, rows: Iterable[str]) -> list[str]:
    return [f"# HELP {name} {help_text}", f"# TYPE {name} gauge", *rows]


async def render_metrics(plane: ControlPlane) -> str:
    status = plane.status()
    out: list[str] = []

    def add(name: str, help_text: str, *rows: str) -> None:
        if rows:
            out.extend(_family(name, help_text, rows))

    add(
        "bot_trading_active",
        "1 when new entries may be sent",
        _line("bot_trading_active", status.trading_active),
    )
    add(
        "bot_kill_switch",
        "1 for the current kill-switch state",
        *(
            _line("bot_kill_switch", s is status.kill_switch, state=s.value)
            for s in KillSwitchState
        ),
    )
    add(
        "bot_halt",
        "1 while a circuit breaker halt is active",
        _line("bot_halt", status.daily_halt, kind="daily"),
        _line("bot_halt", status.weekly_halt, kind="weekly"),
        _line("bot_halt", status.drawdown_halt, kind="drawdown"),
    )
    add("bot_open_positions", "Open positions", _line("bot_open_positions", status.open_positions))
    add(
        "bot_reconciliation_flags",
        "Adapters flagged by reconciliation",
        _line("bot_reconciliation_flags", len(status.reconciliation)),
    )
    add(
        "bot_strategy_paused",
        "1 while a strategy is paused (by the operator or its breaker)",
        *(
            _line("bot_strategy_paused", s.paused or s.breaker_paused, strategy=s.strategy_id)
            for s in status.strategies
        ),
    )
    add(
        "bot_strategy_allocation_multiplier",
        "Nightly size multiplier of a strategy",
        *(
            _line(
                "bot_strategy_allocation_multiplier",
                s.allocation_multiplier,
                strategy=s.strategy_id,
            )
            for s in status.strategies
            if s.allocation_multiplier is not None
        ),
    )
    pnl = await plane.pnl()
    add(
        "bot_pnl_partial",
        "1 when equity is incomplete because an account could not be read",
        _line("bot_pnl_partial", pnl.partial, currency=pnl.currency),
    )
    if pnl.equity is not None:
        add(
            "bot_equity",
            "Total equity in the base currency",
            _line("bot_equity", pnl.equity, currency=pnl.currency),
        )
    add(
        "bot_realized_pnl",
        "Realized P&L in the base currency",
        _line("bot_realized_pnl", pnl.realized_today, currency=pnl.currency, window="today"),
        _line("bot_realized_pnl", pnl.realized_week, currency=pnl.currency, window="week"),
        _line("bot_realized_pnl", pnl.realized_total, currency=pnl.currency, window="total"),
    )
    add(
        "bot_position_unprotected",
        "1 when an open position has no protective stop",
        *(
            _line(
                "bot_position_unprotected",
                p.stop_price is None,
                adapter=p.adapter,
                instrument=p.instrument_key,
            )
            for p in plane.positions()
        ),
    )
    return "\n".join(out) + "\n"

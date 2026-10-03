"""Builders shared by the learning-loop tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from bot.backtest.synthetic import SyntheticConfig, generate_series
from bot.core.enums import Side, Timeframe
from bot.core.journal.records import TradeRecord
from bot.core.market import Bar
from bot.core.money import Money

T0 = datetime(2025, 1, 6, 15, 0, tzinfo=UTC)


def weekday_starts(n: int, start: datetime = T0) -> list[datetime]:
    out: list[datetime] = []
    cursor = start
    while len(out) < n:
        if cursor.weekday() < 5:
            out.append(cursor)
        cursor += timedelta(days=1)
    return out


def synthetic_bars(n: int = 500, seed: int = 7, key: str = "XNAS:AAPL") -> list[Bar]:
    return generate_series(key, weekday_starts(n), Timeframe.D1, SyntheticConfig(seed=seed)).bars


def trade(
    strategy: str = "trend_following",
    *,
    pnl: str,
    day: int,
    market: str = "XNAS",
    regime: str | None = "trend_low_vol",
    costs: str = "1",
    expected: str | None = None,
    entry: str = "100",
    side: Side = Side.BUY,
    version: str = "1.0",
    qty: str = "10",
    instrument: str = "XNAS:AAPL",
) -> TradeRecord:
    closed = T0 + timedelta(days=day)
    return TradeRecord(
        strategy_id=strategy,
        strategy_version=version,
        instrument_key=instrument,
        market=market,
        regime_label=regime,
        side=side,
        quantity=D(qty),
        signal_ts=closed - timedelta(days=2),
        order_ts=closed - timedelta(days=2),
        entry_fill_ts=closed - timedelta(days=1),
        closed_at=closed,
        expected_entry_price=D(expected) if expected is not None else None,
        actual_entry_price=D(entry),
        exit_price=D(entry),
        costs=Money.of(costs, "USD"),
        holding_seconds=86_400,
        exit_reason="target",
        pnl_instrument=Money.of(pnl, "USD"),
        pnl_base=Money.of(pnl, "USD"),
    )

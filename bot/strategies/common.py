"""Small helpers shared by the built-in strategies."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from bot.core.market import Bar

__all__ = ["bars_since", "bounded_stop_distance", "closes", "same_session"]

_HUNDRED = Decimal(100)
_MAX_ATR_MULT = Decimal("4.8")  # the Risk Engine rejects stops wider than 5 x ATR


def closes(bars: Sequence[Bar]) -> list[Decimal]:
    return [b.close for b in bars]


def bounded_stop_distance(
    price: Decimal, atr: Decimal, atr_mult: Decimal, min_pct: Decimal
) -> Decimal | None:
    """A stop distance the Risk Engine can accept, or ``None`` if no such stop exists.

    The distance is ``atr_mult`` x ATR, but never less than ``min_pct`` percent of price.  The
    floor matters because a position is sized so the stop loses a fixed fraction of equity: a
    very tight stop implies a position larger than the per-instrument cap allows, and the Risk
    Engine rejects the order.  The ceiling (4.8 x ATR) keeps the stop inside the engine's
    sanity check.  When the floor exceeds the ceiling the instrument is too quiet for the risk
    limits and the strategy should skip it rather than emit an order that will be refused.
    """
    distance = max(atr * atr_mult, price * min_pct / _HUNDRED)
    return distance if distance <= atr * _MAX_ATR_MULT else None


def same_session(a: Bar, b: Bar) -> bool:
    """Whether two intraday bars fall on the same UTC calendar day (true for every supported
    equity session; 24-hour markets should use their own session logic)."""
    return a.exchange_ts.date() == b.exchange_ts.date()


def bars_since(bars: Sequence[Bar], moment: datetime) -> int:
    """How many bars in the (trailing) window completed after ``moment``.

    Use this instead of ``len(ctx.bars(key, n))`` as a bar counter: that length is capped at ``n``
    and stops growing once the history is longer than the window.
    """
    return sum(1 for b in bars if b.end_ts > moment)

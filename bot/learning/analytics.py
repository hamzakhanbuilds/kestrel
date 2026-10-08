"""Journal analytics (TASK 4 C.1): nightly statistics per strategy x market x regime, and the costs actually paid.

Every figure is computed from completed round trips in the journal (``TradeRecord``), net of costs, in the base currency.  A
statistic that cannot be computed honestly (too few trades, no losses, a curve shorter than a quarter of a year) is ``None``,
never a made-up number.

Measured costs feed the backtester's cost model: :func:`calibrate_costs` returns a ``BacktestConfig`` whose fee and spread
assumptions are at least as pessimistic as what the account really paid, so the optimiser never trusts a cost model that is kinder
than reality.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from bot.backtest.engine import BacktestConfig
from bot.backtest.fills import FillModelConfig
from bot.backtest.metrics import compute_metrics
from bot.core.decimals import ZERO
from bot.core.enums import Side
from bot.core.journal.records import TradeRecord

__all__ = [
    "GroupKey",
    "GroupStats",
    "MeasuredCost",
    "analyze",
    "calibrate_costs",
    "daily_equity_curve",
    "measured_costs",
]

_BPS = Decimal(10_000)
UNKNOWN_REGIME = "unknown"


@dataclass(frozen=True)
class GroupKey:
    strategy_id: str
    market: str  # "*" when the statistic spans markets
    regime: str  # "*" when the statistic spans regimes


@dataclass(frozen=True)
class GroupStats:
    key: GroupKey
    trades: int
    total_pnl: Decimal
    expectancy: Decimal | None  # mean net P&L per trade
    win_rate: Decimal | None
    payoff_ratio: Decimal | None  # average win / average loss
    profit_factor: Decimal | None
    sharpe: Decimal | None  # annualised from daily equity changes
    sortino: Decimal | None
    mar: Decimal | None
    max_drawdown: Decimal  # fraction of the starting equity path
    slippage_drift_bps: (
        Decimal | None
    )  # recent adverse slippage minus the earlier average (positive = getting worse)
    cost_drag: Decimal | None  # total costs / gross profit before costs


@dataclass(frozen=True)
class MeasuredCost:
    market: str
    trades: int
    avg_slippage_bps: Decimal | None  # adverse, positive = worse than expected
    avg_fee_bps: Decimal | None  # per round trip, of entry notional


def daily_equity_curve(
    trades: Sequence[TradeRecord], start_equity: Decimal
) -> list[tuple[datetime, Decimal]]:
    """End-of-day equity from cumulative net P&L, one point per calendar day between the first and last close."""
    if not trades:
        return []
    by_day: dict[date, Decimal] = defaultdict(lambda: ZERO)
    for t in trades:
        by_day[t.closed_at.date()] += t.pnl_base.amount
    first, last = min(by_day), max(by_day)
    curve: list[tuple[datetime, Decimal]] = []
    equity, day = start_equity, first
    while day <= last:
        equity += by_day.get(day, ZERO)
        curve.append((datetime(day.year, day.month, day.day, 23, 59, tzinfo=UTC), equity))
        day += timedelta(days=1)
    return curve


def slippage_bps(trade: TradeRecord) -> Decimal | None:
    """Adverse entry slippage in basis points of the expected price (positive = we paid more / received less)."""
    expected = trade.expected_entry_price
    if expected is None or expected <= 0:
        return None
    move = trade.actual_entry_price - expected
    adverse = move if trade.side is Side.BUY else -move
    return adverse / expected * _BPS


def _stats(
    key: GroupKey, trades: Sequence[TradeRecord], start_equity: Decimal, drift_window: int
) -> GroupStats:
    pnl = [t.pnl_base.amount for t in trades]
    wins = [p for p in pnl if p > 0]
    losses = [p for p in pnl if p < 0]
    gross_win, gross_loss = sum(wins, ZERO), -sum(losses, ZERO)
    curve = daily_equity_curve(trades, start_equity)
    curve_metrics = (
        compute_metrics(curve, [], start_equity=start_equity, ppy=Decimal(252))
        if len(curve) >= 2
        else None
    )
    avg_win = gross_win / len(wins) if wins else None
    avg_loss = -gross_loss / len(losses) if losses else None
    drift: Decimal | None = None
    slips = [s for s in (slippage_bps(t) for t in trades) if s is not None]
    if len(slips) >= 2 * drift_window:
        recent, earlier = slips[-drift_window:], slips[:-drift_window]
        drift = sum(recent, ZERO) / len(recent) - sum(earlier, ZERO) / len(earlier)
    costs = sum((t.costs.amount for t in trades), ZERO)
    gross_before_costs = sum(pnl, ZERO) + costs
    return GroupStats(
        key=key,
        trades=len(trades),
        total_pnl=sum(pnl, ZERO),
        expectancy=sum(pnl, ZERO) / len(pnl) if pnl else None,
        win_rate=Decimal(len(wins)) / len(pnl) if pnl else None,
        payoff_ratio=avg_win / -avg_loss if avg_win is not None and avg_loss else None,
        profit_factor=gross_win / gross_loss if gross_loss > 0 else None,
        sharpe=curve_metrics.sharpe if curve_metrics else None,
        sortino=curve_metrics.sortino if curve_metrics else None,
        mar=curve_metrics.mar if curve_metrics else None,
        max_drawdown=curve_metrics.max_drawdown if curve_metrics else ZERO,
        slippage_drift_bps=drift,
        cost_drag=costs / gross_before_costs if gross_before_costs > 0 else None,
    )


def analyze(
    trades: Sequence[TradeRecord],
    *,
    start_equity: Decimal,
    slippage_drift_window: int = 20,
) -> dict[GroupKey, GroupStats]:
    """Statistics for every strategy x market x regime, plus roll-ups (``market="*"`` and/or ``regime="*"``) per strategy."""
    groups: dict[GroupKey, list[TradeRecord]] = defaultdict(list)
    for t in sorted(trades, key=lambda x: (x.closed_at, x.trade_id)):
        regime = t.regime_label or UNKNOWN_REGIME
        for market, rg in ((t.market, regime), (t.market, "*"), ("*", regime), ("*", "*")):
            groups[GroupKey(t.strategy_id, market, rg)].append(t)
    return {
        key: _stats(key, members, start_equity, slippage_drift_window)
        for key, members in sorted(
            groups.items(), key=lambda kv: (kv[0].strategy_id, kv[0].market, kv[0].regime)
        )
    }


def measured_costs(
    trades: Sequence[TradeRecord],
    *,
    multipliers: Mapping[str, Decimal] | None = None,
    fee_in_base: Callable[[TradeRecord], Decimal | None] | None = None,
    contract_of: Callable[[str], tuple[Decimal, Decimal] | None] | None = None,
) -> dict[str, MeasuredCost]:
    """What each market really cost: average adverse slippage and fees per round trip, in basis points.

    Fee bps are ``costs / (quantity x entry price x multiplier)``.  That is only meaningful when the notional is in the same
    currency as the costs, so trades whose instrument currency differs from the base currency are skipped for fees unless
    ``fee_in_base`` supplies the notional in base currency.  ``multipliers`` maps an instrument key to its contract multiplier.
    ``contract_of(key)`` returns ``(multiplier, price divisor)`` (BUG-041: a futures contract's notional is price x multiplier, a
    pence-quoted stock's price is 1/100 of the currency); an instrument it does not know is left out of the fee average.
    """
    mult = multipliers or {}
    by_market: dict[str, list[TradeRecord]] = defaultdict(list)
    for t in trades:
        by_market[t.market].append(t)
    out: dict[str, MeasuredCost] = {}
    for market, items in sorted(by_market.items()):
        slips = [s for s in (slippage_bps(t) for t in items) if s is not None]
        fees: list[Decimal] = []
        for t in items:
            notional: Decimal | None
            if fee_in_base is not None:
                notional = fee_in_base(t)
            elif t.pnl_instrument.currency != t.costs.currency:
                notional = None
            elif contract_of is not None:
                contract = contract_of(t.instrument_key)
                notional = (
                    t.quantity * t.actual_entry_price * contract[0] / contract[1]
                    if contract is not None
                    else None
                )
            else:
                notional = (
                    t.quantity * t.actual_entry_price * mult.get(t.instrument_key, Decimal(1))
                )
            if notional is not None and notional > 0:
                fees.append(t.costs.amount / notional * _BPS)
        out[market] = MeasuredCost(
            market,
            len(items),
            sum(slips, ZERO) / len(slips) if slips else None,
            sum(fees, ZERO) / len(fees) if fees else None,
        )
    return out


def calibrate_costs(
    base: BacktestConfig, measured: Mapping[str, MeasuredCost], *, min_trades: int = 30
) -> BacktestConfig:
    """A cost model at least as pessimistic as what was measured (never kinder than ``base``).

    With fewer than ``min_trades`` measured round trips the measurement is too noisy to trust and ``base`` is returned unchanged.
    """
    usable = [m for m in measured.values() if m.trades >= 1]
    if sum(m.trades for m in usable) < min_trades:
        return base
    fee_values = [m.avg_fee_bps for m in usable if m.avg_fee_bps is not None]
    slip_values = [m.avg_slippage_bps for m in usable if m.avg_slippage_bps is not None]
    fallback = base.fallback_fee_bps
    if fee_values:
        fallback = max(fallback, max(fee_values) / 2)  # per side
    fill: FillModelConfig = base.fill
    if slip_values:
        worst = max(slip_values)
        if worst > fill.half_spread_bps:
            fill = replace(fill, half_spread_bps=worst)
    return replace(base, fallback_fee_bps=fallback, fill=fill)

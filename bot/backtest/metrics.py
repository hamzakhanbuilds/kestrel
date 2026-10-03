"""Performance metrics, all in exact ``Decimal`` (annualisation uses ``Decimal.sqrt``).

Definitions are deliberately plain so they can be audited:

* returns are simple per-bar returns of the equity curve;
* Sharpe = mean(excess) / stdev(excess) * sqrt(periods_per_year), sample stdev, risk-free rate
  ``rf_annual`` (default 0);
* Sortino uses downside deviation about the target (0): sqrt(mean(min(r, 0)^2));
* max drawdown is peak-to-trough on the equity curve; MAR = CAGR / max drawdown;
* profit factor = gross profit / gross loss (``None`` if there are no losing trades).

A metric that cannot be computed (too few points, zero variance) is ``None``, never a made-up
number.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from itertools import pairwise

from bot.backtest.portfolio import ClosedTrade
from bot.core.decimals import ZERO

__all__ = [
    "DrawdownStats",
    "PerformanceMetrics",
    "compute_metrics",
    "drawdown_series",
    "equity_returns",
    "periods_per_year",
]

_ONE = Decimal(1)
_SECONDS_PER_YEAR = Decimal(365 * 24 * 3600)


@dataclass(frozen=True)
class DrawdownStats:
    max_drawdown: Decimal  # fraction, positive (0.12 = -12 %)
    max_duration_bars: int
    current_drawdown: Decimal


@dataclass(frozen=True)
class PerformanceMetrics:
    start_equity: Decimal
    end_equity: Decimal
    total_return: Decimal
    cagr: Decimal | None
    annual_volatility: Decimal | None
    sharpe: Decimal | None
    sortino: Decimal | None
    max_drawdown: Decimal
    max_drawdown_duration_bars: int
    mar: Decimal | None
    trades: int
    win_rate: Decimal | None
    profit_factor: Decimal | None
    expectancy: Decimal | None  # mean net pnl per trade, base currency
    avg_win: Decimal | None
    avg_loss: Decimal | None
    payoff_ratio: Decimal | None
    avg_bars_held: Decimal | None
    exposure: Decimal | None  # fraction of bars with an open position
    total_costs: Decimal
    cost_drag: Decimal | None  # costs / start equity
    years: Decimal

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def periods_per_year(curve: Sequence[tuple[datetime, Decimal]]) -> Decimal:
    """Observations per year implied by the curve's median spacing, capped at trading-day norms."""
    if len(curve) < 3:
        return Decimal(252)
    gaps = sorted((b[0] - a[0]).total_seconds() for a, b in pairwise(curve))
    median = Decimal(str(gaps[len(gaps) // 2]))
    if median <= 0:
        return Decimal(252)
    day = Decimal(86_400)
    if median >= day * Decimal("0.9"):  # daily or slower: calendar-day gaps include weekends
        per_year = _SECONDS_PER_YEAR / median
        return min(per_year, Decimal(252)) if median < day * Decimal("4") else per_year
    # intraday: trading hours only, 6.5 h/day, 252 days
    return Decimal(252) * Decimal("23400") / median


def equity_returns(curve: Sequence[tuple[datetime, Decimal]]) -> list[Decimal]:
    out: list[Decimal] = []
    for (_, a), (_, b) in pairwise(curve):
        out.append((b - a) / a if a > 0 else ZERO)
    return out


def drawdown_series(curve: Sequence[tuple[datetime, Decimal]]) -> list[Decimal]:
    peak = ZERO
    out: list[Decimal] = []
    for _, equity in curve:
        peak = max(peak, equity)
        out.append((peak - equity) / peak if peak > 0 else ZERO)
    return out


def _drawdown_stats(curve: Sequence[tuple[datetime, Decimal]]) -> DrawdownStats:
    dd = drawdown_series(curve)
    longest = run = 0
    for value in dd:
        run = run + 1 if value > 0 else 0
        longest = max(longest, run)
    return DrawdownStats(max(dd, default=ZERO), longest, dd[-1] if dd else ZERO)


def _mean(values: Sequence[Decimal]) -> Decimal:
    return sum(values, ZERO) / len(values)


def _stdev(values: Sequence[Decimal]) -> Decimal | None:
    if len(values) < 2:
        return None
    m = _mean(values)
    variance = sum(((v - m) ** 2 for v in values), ZERO) / (len(values) - 1)
    return variance.sqrt() if variance > 0 else None


def _years(curve: Sequence[tuple[datetime, Decimal]]) -> Decimal:
    if len(curve) < 2:
        return ZERO
    return Decimal(str((curve[-1][0] - curve[0][0]).total_seconds())) / _SECONDS_PER_YEAR


def compute_metrics(
    curve: Sequence[tuple[datetime, Decimal]],
    trades: Sequence[ClosedTrade],
    *,
    start_equity: Decimal,
    total_costs: Decimal = ZERO,
    bars_in_market: int = 0,
    rf_annual: Decimal = ZERO,
    ppy: Decimal | None = None,
) -> PerformanceMetrics:
    with localcontext() as ctx:
        ctx.prec = 40
        end_equity = curve[-1][1] if curve else start_equity
        total_return = (end_equity - start_equity) / start_equity if start_equity > 0 else ZERO
        years = _years(curve)
        per_year = ppy or periods_per_year(curve)
        rets = equity_returns(curve)
        rf_bar = rf_annual / per_year
        excess = [r - rf_bar for r in rets]

        cagr: Decimal | None = None
        if years > Decimal("0.25") and end_equity > 0 and start_equity > 0:
            cagr = (end_equity / start_equity) ** (_ONE / years) - _ONE  # type: ignore[assignment]
        sd = _stdev(rets)
        vol = sd * per_year.sqrt() if sd is not None else None
        sharpe = None
        sd_excess = _stdev(excess)
        if sd_excess is not None:
            sharpe = _mean(excess) / sd_excess * per_year.sqrt()
        sortino = None
        if excess:
            downside = sum((min(e, ZERO) ** 2 for e in excess), ZERO) / len(excess)
            if downside > 0:
                sortino = _mean(excess) / downside.sqrt() * per_year.sqrt()
        dd = _drawdown_stats(curve)
        mar = cagr / dd.max_drawdown if cagr is not None and dd.max_drawdown > 0 else None

        pnl = [t.pnl_base for t in trades]
        wins = [p for p in pnl if p > 0]
        losses = [p for p in pnl if p < 0]
        gross_win, gross_loss = sum(wins, ZERO), -sum(losses, ZERO)
        avg_win = _mean(wins) if wins else None
        avg_loss = _mean(losses) if losses else None
        return PerformanceMetrics(
            start_equity=start_equity,
            end_equity=end_equity,
            total_return=total_return,
            cagr=cagr,
            annual_volatility=vol,
            sharpe=sharpe,
            sortino=sortino,
            max_drawdown=dd.max_drawdown,
            max_drawdown_duration_bars=dd.max_duration_bars,
            mar=mar,
            trades=len(trades),
            win_rate=Decimal(len(wins)) / len(trades) if trades else None,
            profit_factor=gross_win / gross_loss if gross_loss > 0 else None,
            expectancy=_mean(pnl) if pnl else None,
            avg_win=avg_win,
            avg_loss=avg_loss,
            payoff_ratio=avg_win / -avg_loss if avg_win is not None and avg_loss else None,
            avg_bars_held=_mean([Decimal(t.bars_held) for t in trades]) if trades else None,
            exposure=Decimal(bars_in_market) / len(curve) if curve and bars_in_market else None,
            total_costs=total_costs,
            cost_drag=total_costs / start_equity if start_equity > 0 else None,
            years=years,
        )

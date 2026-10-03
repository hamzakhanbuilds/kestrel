"""SHADOW mode (SPEC §1, §7.6): candidate strategy versions run on live data beside LIVE and send nothing.

Every candidate in the promotion pipeline's SHADOW stage gets its own strategy instance (its candidate parameters) on the
instruments its live version trades.  It sees the same completed bars through a context whose *position* and *stop* are its
own hypothetical ones, so it decides as it would if it were live.  Its trades are simulated on the bars:

* an entry signal opens a hypothetical position at the signal's entry price (the bar's close for a market signal) with the
  signal's stop and target; nothing reaches the Risk Engine or a broker (no order object is ever created);
* on each later bar the stop is checked before the target (pessimistic), a bar that opens beyond the stop exits at the open,
  and an exit signal closes at the bar's close;
* each closed hypothetical trade is reported to the pipeline (``record_shadow_signal``) with its P&L sized like the live
  trade would be: ``R x equity x risk per trade`` (``R`` = the move divided by the stop distance), so the shadow gate can
  compare expectancy and drawdown in money.

Approximations (documented in docs/learning.md): no costs or slippage beyond the stop-before-target rule, one position per
instrument, and hypothetical positions are kept in memory (a restart drops the open ones; closed results are in the pipeline).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from bot.core.decimals import RoundDirection
from bot.core.enums import Side
from bot.core.instruments import InstrumentSpec
from bot.core.market import Bar
from bot.core.money import Money
from bot.core.orders import Signal
from bot.learning.promotion import PromotionPipeline, Stage
from bot.strategies.base import ExitSignal, MarketView, Strategy, StrategyContext
from bot.strategies.registry import create

__all__ = ["ShadowRunner"]

ZERO = Decimal(0)


@dataclass
class _Open:
    side: Side
    entry: Decimal
    stop: Decimal
    target: Decimal | None


class _ShadowContext:
    """The live context, except for the strategy's own (hypothetical) position and stop."""

    def __init__(self, live: StrategyContext, book: dict[str, _Open]) -> None:
        self._live, self._book = live, book

    @property
    def now(self) -> datetime:
        return self._live.now

    def bars(self, instrument_key: str, n: int | None = None) -> Sequence[Bar]:
        return self._live.bars(instrument_key, n)

    def spec(self, instrument_key: str) -> InstrumentSpec:
        return self._live.spec(instrument_key)

    def position(self, instrument_key: str) -> Decimal:
        held = self._book.get(instrument_key)
        if held is None:
            return ZERO
        return Decimal(1) if held.side is Side.BUY else Decimal(-1)

    def open_stop(self, instrument_key: str) -> Decimal | None:
        held = self._book.get(instrument_key)
        return held.stop if held else None

    def equity(self) -> Money:
        return self._live.equity()

    def round_price(
        self, instrument_key: str, price: Decimal, direction: RoundDirection
    ) -> Decimal:
        return self._live.round_price(instrument_key, price, direction)

    def market(self, instrument_key: str) -> MarketView:
        return self._live.market(instrument_key)


@dataclass
class _Shadow:
    candidate_id: str
    strategy: Strategy
    instruments: tuple[str, ...]
    book: dict[str, _Open]


class ShadowRunner:
    def __init__(
        self,
        pipeline: PromotionPipeline,
        *,
        instruments_of: Callable[[str], Sequence[str]],
        params_of: Callable[[str, str], Mapping[str, Decimal]],
        risk_amount: Callable[[], Decimal | None],
        alert: Callable[[str, str], Any] = lambda code, message: None,
        refresh: timedelta = timedelta(minutes=5),
    ) -> None:
        """``instruments_of(strategy_id)``: what its live version trades; ``params_of(strategy_id,
        version_tag)``: a candidate's parameters; ``risk_amount()``: the money one live trade risks
        (equity x risk per trade), ``None`` when unknown (shadow P&L is then not recorded)."""
        self.pipeline = pipeline
        self._instruments_of, self._params_of = instruments_of, params_of
        self._risk_amount, self._alert, self._refresh = risk_amount, alert, refresh
        self.shadows: dict[str, _Shadow] = {}
        self._refreshed: datetime | None = None

    def refresh(self, now: datetime, *, force: bool = False) -> None:
        """Start a shadow for every SHADOW candidate; drop those that left the stage."""
        if not force and self._refreshed is not None and now - self._refreshed < self._refresh:
            return
        self._refreshed = now
        current = {c.candidate_id: c for c in self.pipeline.candidates(stage=Stage.SHADOW)}
        for cid in list(self.shadows):
            if cid not in current:
                del self.shadows[cid]
        for cid, c in current.items():
            if cid in self.shadows:
                continue
            try:
                strategy = create(c.strategy_id, self._params_of(c.strategy_id, c.version_tag))
            except Exception as exc:
                self._alert("learning.shadow_unusable", f"{cid}: {exc}")
                continue
            self.shadows[cid] = _Shadow(
                cid, strategy, tuple(self._instruments_of(c.strategy_id)), {}
            )

    def on_bar(self, bar: Bar, live: StrategyContext) -> int:
        """Advance every shadow on this bar; returns the hypothetical trades closed."""
        self.refresh(live.now)
        closed = 0
        for shadow in list(self.shadows.values()):
            if bar.instrument_key not in shadow.instruments:
                continue
            try:
                closed += self._advance(shadow, bar, live)
            except Exception as exc:  # a broken candidate never touches the live strategies
                self._alert("learning.shadow_error", f"{shadow.candidate_id}: {exc!r}")
        return closed

    def _advance(self, shadow: _Shadow, bar: Bar, live: StrategyContext) -> int:
        key = bar.instrument_key
        closed = 0
        held = shadow.book.get(key)
        if held is not None:
            exit_price = _stop_or_target(held, bar)
            if exit_price is not None:
                closed += self._close(shadow, key, held, exit_price)
        ctx = _ShadowContext(live, shadow.book)
        for action in shadow.strategy.on_bar(ctx, key):  # type: ignore[arg-type]
            if isinstance(action, ExitSignal):
                held = shadow.book.get(key)
                if held is not None:
                    closed += self._close(shadow, key, held, bar.close)
            elif isinstance(action, Signal) and key not in shadow.book:
                entry = action.entry_price if action.entry_price is not None else bar.close
                if (action.side is Side.BUY and action.stop_price >= entry) or (
                    action.side is Side.SELL and action.stop_price <= entry
                ):
                    continue  # the live Risk Engine would refuse it too
                shadow.book[key] = _Open(action.side, entry, action.stop_price, action.target_price)
        return closed

    def _close(self, shadow: _Shadow, key: str, held: _Open, price: Decimal) -> int:
        del shadow.book[key]
        risk_per_unit = abs(held.entry - held.stop)
        move = (price - held.entry) if held.side is Side.BUY else (held.entry - price)
        amount = self._risk_amount()
        pnl = None if amount is None or risk_per_unit == 0 else move / risk_per_unit * amount
        self.pipeline.record_shadow_signal(shadow.candidate_id, hypothetical_pnl=pnl)
        return 1


def _stop_or_target(held: _Open, bar: Bar) -> Decimal | None:
    """Exit price on this bar, stop first (pessimistic); a gap through the stop exits at the open."""
    if held.side is Side.BUY:
        if bar.open <= held.stop:
            return bar.open
        if bar.low <= held.stop:
            return held.stop
        if held.target is not None and bar.high >= held.target:
            return max(held.target, bar.open)
        return None
    if bar.open >= held.stop:
        return bar.open
    if bar.high >= held.stop:
        return held.stop
    if held.target is not None and bar.low <= held.target:
        return min(held.target, bar.open)
    return None

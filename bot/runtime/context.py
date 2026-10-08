"""Builds the inputs of a Risk Engine decision from live state (the live twin of the backtester's ``risk_context``).

Everything is read from caches the runtime keeps fresh: reconciled account snapshots, the OMS's book and working orders, the last
quote and its freshness verdict, bars for ATR / ADV / volatility percentile, the FX service, the hourly clock check.  Anything
that is missing is passed as missing (``None``), never invented: the Risk Engine then rejects ("fail closed").  In particular:

* margin products get a margin estimate only from the adapter (``estimate_margin``) or an explicit ``margin_rate``; with neither,
  the engine refuses margin products;
* sectors come from the configuration (``risk_data.sectors``) and correlations from the bars kept here
  (``BarCorrelations``); an instrument with no sector, or a pair without enough shared history, is passed as unknown, which
  the engine treats as "correlated" (the safe default);
* the allocation multiplier from the learning loop is passed as ``allocator_weight`` and can only be 1 or lower.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal

from bot.backtest.engine import default_product
from bot.core.clock import Clock
from bot.core.decimals import ZERO, RoundDirection
from bot.core.enums import Mode, ProductType
from bot.core.instruments import InstrumentSpec
from bot.core.market import Bar
from bot.core.money import Money
from bot.core.options import OptionChain
from bot.core.orders import OrderRequest, Position
from bot.data.events import EventCalendar, StaticEventCalendar
from bot.data.freshness import FreshnessGuard
from bot.data.fx import FXService
from bot.learning.loop import AllocationBook
from bot.markets.pack import DataDrivenRulePack
from bot.markets.registry import RulePackRegistry
from bot.markets.types import CircuitLock, MarketState
from bot.oms.manager import OrderManager
from bot.risk.context import BookPosition, CorrelationProvider, PendingOrder, RiskContext
from bot.risk.system import RiskSystem
from bot.runtime.state import AccountBook, BarStore, ChainBook, ClockState, QuoteBook
from bot.strategies.base import OPEN_MARKET, MarketView
from bot.strategies.indicators import atr, percentile_rank, returns, stdev

__all__ = ["ContextBuilder", "LiveStrategyContext"]


@dataclass
class ContextBuilder:
    mode: Mode
    system: RiskSystem
    oms: OrderManager
    registry: RulePackRegistry
    fx: FXService
    guard: FreshnessGuard
    clock: Clock
    bars: BarStore
    quotes: QuoteBook
    accounts: AccountBook
    clock_state: ClockState
    events: EventCalendar = field(default_factory=lambda: StaticEventCalendar([]))
    allocations: AllocationBook | None = None
    margin_rate: Decimal | None = None
    brokerage_profile: str | None = None
    products: Mapping[str, ProductType] = field(default_factory=dict)
    sectors: Mapping[str, str] = field(default_factory=dict)  # instrument key -> sector/cluster
    correlations: CorrelationProvider | None = None
    chains: ChainBook = field(default_factory=ChainBook)
    atr_period: int = 14
    adv_lookback: int = 20
    vol_lookback: int = 120

    # ------------------------------------------------------------------ helpers
    def pack(self, spec: InstrumentSpec) -> DataDrivenRulePack:
        pack = self.registry.pack_for_exchange(spec.instrument.exchange)
        if not isinstance(pack, DataDrivenRulePack):
            raise ValueError(f"no rule pack for {spec.instrument.exchange}")
        return pack

    def market_state(self, spec: InstrumentSpec, adapter: str) -> MarketState:
        """What the rule pack needs to know about the market right now (price bands come from the previous close).

        A circuit lock is read from the quote: the last trade at the band's edge with no one left on
        the other side (no offer at the upper limit, no bid at the lower one).  SPEC §4.3."""
        quote = self.quotes.get(spec.key)
        state = MarketState(
            as_of=self.clock.now(),
            last_price=quote.reference_price if quote else None,
            prev_close=self._prev_close(spec),
            best_bid=quote.bid if quote else None,
            best_ask=quote.ask if quote else None,
            broker=adapter,
            ssr_active=self._ssr_carried(spec),
        )
        self._note_ssr(spec, state)
        if quote is None or quote.last is None:
            return state
        try:
            band = self.pack(spec).price_band(spec, state)
        except ValueError:
            return state
        if band is None:
            return state
        no_offer = quote.ask is None or quote.ask_size == 0
        no_bid = quote.bid is None or quote.bid_size == 0
        lock = CircuitLock.NONE
        if band.upper is not None and quote.last >= band.upper and no_offer:
            lock = CircuitLock.UPPER
        elif band.lower is not None and quote.last <= band.lower and no_bid:
            lock = CircuitLock.LOWER
        return replace(state, circuit_lock=lock) if lock is not CircuitLock.NONE else state

    def _prev_close(self, spec: InstrumentSpec) -> Decimal | None:
        """The close of the previous session: the last bar from an earlier exchange-local day.

        (With intraday bars the latest bar is from today; bands and the short-sale trigger are
        defined against yesterday's close, BUG-037.)"""
        try:
            pack = self.pack(spec)
        except ValueError:
            return None
        exchange = spec.instrument.exchange
        today = pack.local_date(exchange, self.clock.now())
        for bar in reversed(self.bars.get(spec.key)):
            if pack.local_date(exchange, bar.exchange_ts) < today:
                return bar.close
        return None

    def _ssr_key(self, spec: InstrumentSpec) -> str:
        return f"runtime.ssr.{spec.key}"

    def _note_ssr(self, spec: InstrumentSpec, state: MarketState) -> None:
        """Remember the day a short-sale price test triggered (it also applies the next day)."""
        try:
            pack = self.pack(spec)
            if state.ssr_active or not pack.short_sale_test_active(spec, state):
                return
            day = pack.local_date(spec.instrument.exchange, state.as_of).isoformat()
            stored = self.oms.journal.get_state(self._ssr_key(spec))
            if stored is None or stored[0].get("day") != day:
                self.oms.journal.put_state(self._ssr_key(spec), {"day": day})
        except Exception:  # remembering is best effort; today's trigger is recomputed anyway
            return

    def _ssr_carried(self, spec: InstrumentSpec) -> bool:
        """True on the first trading day after the day the short-sale test triggered."""
        try:
            stored = self.oms.journal.get_state(self._ssr_key(spec))
            if stored is None:
                return False
            pack = self.pack(spec)
            inst = spec.instrument
            triggered = date.fromisoformat(stored[0]["day"])
            today = pack.local_date(inst.exchange, self.clock.now())
            if today <= triggered:
                return False
            day = triggered + timedelta(days=1)
            while day < today:  # any full trading day in between ends the carry-over
                if pack.is_trading_day(inst.exchange, inst.asset_class, day):
                    return False
                day += timedelta(days=1)
            return True
        except Exception:  # unknown: the stricter answer for short sales
            return True

    def product_for(self, spec: InstrumentSpec) -> ProductType:
        return self.products.get(spec.key) or default_product(spec)

    def adv(self, key: str) -> Decimal | None:
        """Average daily volume (units) from the kept bars: the fat-finger check and ADV slicing."""
        return self._adv(key)

    def _adv(self, key: str) -> Decimal | None:
        recent = self.bars.get(key, self.adv_lookback)
        if not recent:
            return None
        if all(b.volume == 0 for b in recent):
            return Decimal(10) ** 15  # no volume data (FX, indices): never the binding constraint
        days = {b.exchange_ts.date() for b in recent}
        per_day = max(1, round(len(recent) / max(1, len(days))))
        return sum((b.volume for b in recent), ZERO) / len(recent) * per_day

    def _vol_percentile(self, key: str) -> Decimal | None:
        closes = [b.close for b in self.bars.get(key, self.vol_lookback + 21)]
        if len(closes) < 40:
            return None
        rets = returns(closes)
        series = [s for i in range(20, len(rets) + 1) if (s := stdev(rets[:i], 20)) is not None]
        return (
            percentile_rank(series, min(len(series), self.vol_lookback))
            if len(series) >= 2
            else None
        )

    def _book(self) -> tuple[BookPosition, ...]:
        now = self.clock.now()
        out: list[BookPosition] = []
        for p in self.oms.positions():
            spec = self.oms.spec_for(p.instrument_key)
            if spec is None:
                continue
            quote = self.quotes.get(p.instrument_key)
            mark = (quote.reference_price if quote is not None else None) or p.avg_price
            protection = self.oms.store.protection(p.adapter, p.instrument_key)
            out.append(
                BookPosition(
                    adapter=p.adapter,
                    position=Position(
                        instrument=spec.instrument,
                        quantity=p.quantity,
                        avg_price=p.avg_price,
                        mark_price=mark,
                        product=ProductType(p.product),
                        updated_at=now,
                    ),
                    spec=spec,
                    mark_price=mark,
                    strategy_id=p.strategy_id or None,
                    stop_price=protection.stop_price if protection else None,
                    sector=self.sectors.get(p.instrument_key),
                )
            )
        return tuple(out)

    def _pending(self, exclude: frozenset[str] = frozenset()) -> tuple[PendingOrder, ...]:
        metas = {}
        for adapter in self.oms.handles:
            metas.update(self.oms.store.metas_for(adapter))
        out: list[PendingOrder] = []
        for order in self.oms.journal.open_orders():
            meta = metas.get(order.client_order_id)
            spec = self.oms.spec_for(order.instrument.key)
            if (
                order.client_order_id in exclude
                or meta is None
                or spec is None
                or meta.kind not in ("entry", "child")
            ):
                continue
            out.append(PendingOrder(meta.adapter, order, spec, self.sectors.get(spec.key)))
        return tuple(out)

    def _margin_estimator(self, adapter: str, spec: InstrumentSpec) -> object:
        probe = getattr(self.oms.handle(adapter).adapter, "estimate_margin", None)
        if probe is not None:
            return probe
        if self.margin_rate is None:
            return None
        rate = self.margin_rate

        def estimate(req: OrderRequest) -> Money:
            quote = self.quotes.get(spec.key)
            price = req.limit_price or (quote.reference_price if quote is not None else None)
            if price is None:
                raise ValueError("no price to estimate margin from")
            notional = spec.notional(price, req.quantity)
            return Money(amount=notional.amount * rate, currency=notional.currency)

        return estimate

    # ------------------------------------------------------------------ the context
    def risk_context(
        self,
        spec: InstrumentSpec,
        adapter: str,
        *,
        product: ProductType | None = None,
        strategy_id: str | None = None,
        replacing: frozenset[str] = frozenset(),
        size_weight: Decimal = Decimal(1),
        options_opt_in: bool = False,
    ) -> RiskContext:
        """``size_weight`` (in (0, 1]) further reduces size, e.g. an AI review's "reduce"."""
        key, now = spec.key, self.clock.now()
        pack = self.pack(spec)
        quote = self.quotes.get(key)
        reconciled = {
            name: self.system.reconciliation.reason(name) is None for name in self.oms.handles
        }
        market = self.market_state(spec, adapter)
        return RiskContext(
            now=now,
            trading_day=pack.local_date(spec.instrument.exchange, now),
            mode=self.mode,
            adapter=adapter,
            accounts=self.accounts.snapshots(reconciled),
            spec=spec,
            market=market,
            quote=quote,
            freshness=self.guard.evaluate(quote, now, spec.instrument.exchange) if quote else None,
            fx=self.fx,
            events=self.events,
            product=product or self.product_for(spec),
            book=self._book(),
            pending=self._pending(replacing),
            atr=atr(list(self.bars.get(key)), self.atr_period),
            adv=self._adv(key),
            volatility_percentile=self._vol_percentile(key),
            clock_check=self.clock_state.check,
            clock_checked_at=self.clock_state.checked_at,
            margin_estimator=self._margin_estimator(adapter, spec),  # type: ignore[arg-type]
            cash_ledger=self.oms.settlement.ledger(adapter) if self.oms.settlement else None,
            allocator_weight=min(Decimal(1), self._allocation(spec, strategy_id) * size_weight),
            sector=self.sectors.get(key),
            correlations=self.correlations,
            brokerage_profile=self.brokerage_profile,
            options_opt_in=options_opt_in,
        )

    def _allocation(self, spec: InstrumentSpec, strategy_id: str | None) -> Decimal:
        """The learning loop's size multiplier for this strategy and market: 1 when unknown, never above 1."""
        if self.allocations is None or strategy_id is None:
            return Decimal(1)
        return min(Decimal(1), self.allocations.multiplier(strategy_id, spec.instrument.exchange))


class LiveStrategyContext:
    """What a strategy may look at: completed bars, its position, its stop, the equity."""

    def __init__(self, builder: ContextBuilder, specs: Mapping[str, InstrumentSpec]) -> None:
        self._b, self._specs = builder, specs

    @property
    def now(self) -> datetime:
        return self._b.clock.now()

    def bars(self, instrument_key: str, n: int | None = None) -> Sequence[Bar]:
        return self._b.bars.get(instrument_key, n)

    def spec(self, instrument_key: str) -> InstrumentSpec:
        return self._specs[instrument_key]

    def position(self, instrument_key: str) -> Decimal:
        return sum(
            (p.quantity for p in self._b.oms.positions() if p.instrument_key == instrument_key),
            ZERO,
        )

    def open_stop(self, instrument_key: str) -> Decimal | None:
        for p in self._b.oms.positions():
            if p.instrument_key == instrument_key:
                prot = self._b.oms.store.protection(p.adapter, instrument_key)
                if prot is not None:
                    return prot.stop_price
        return None

    def equity(self) -> Money:
        base = self._b.system.base_currency
        total = ZERO
        for snap in self._b.accounts.snapshots({}):
            money = snap.summary.equity
            total += (money if money.currency == base else self._b.fx.convert(money, base)).amount
        return Money(amount=total, currency=base)

    def option_chain(self, instrument_key: str) -> OptionChain | None:
        spec = self._specs.get(instrument_key)
        if spec is None:
            return None
        return self._b.chains.get(spec.instrument.symbol, self._b.clock.now())

    def has_spread(self, instrument_key: str) -> bool:
        spec = self._specs.get(instrument_key)
        if spec is None:
            return False
        for record in self._b.oms.spreads.active():
            leg = self._b.oms.spec_for(record.long_key)
            if leg is not None and leg.instrument.underlying == spec.instrument.symbol:
                return True
        return False

    def market(self, instrument_key: str) -> MarketView:
        spec = self._specs.get(instrument_key)
        if spec is None:
            return OPEN_MARKET
        adapter = next(iter(self._b.oms.handles), None)
        state = self._b.market_state(spec, adapter or "")
        return MarketView(circuit_lock=state.circuit_lock.value, halted=state.halted)

    def round_price(
        self, instrument_key: str, price: Decimal, direction: RoundDirection
    ) -> Decimal:
        spec = self._specs[instrument_key]
        table = self._b.pack(spec).tick_table(spec)
        return table.round(price, direction) if table is not None else price

"""Event-driven backtester (SPEC §10).

It runs the **same** strategy, Risk Engine and rule-pack code as live trading:

* strategies see only *completed* bars and emit signals;
* a signal formed at a bar's close is risk-checked and executed at the **next** bar's open
  (bug class #3): the bar that produced it never fills it;
* every order passes ``RiskEngine.evaluate`` / ``evaluate_exit`` and its approval token is verified
  before it can fill (the chokepoint is exercised, not bypassed);
* quantities are rounded, fees come from the rule pack's dated fee model, protective stops track the
  *filled* quantity and are audited with ``ProtectiveStopRegistry`` (bug class #9);
* gaps through stops fill at the open (``BarFillModel``), and unfilled limit orders expire.

Documented simplifications: one timeframe per run; the Risk Engine's "no entries in the first/last N
minutes" windows are off by default (orders execute at the open); intraday (MIS) square-off and
Indian cash shorts are not simulated (such orders are rejected by the market rules, which the result
reports); margin is ``margin_rate`` x notional.
"""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from pathlib import Path
from typing import Any

from bot.backtest.fills import BarFillModel, FillModelConfig, FillResult
from bot.backtest.portfolio import ClosedTrade, CostBreakdown, Portfolio
from bot.backtest.universe import PointInTimeUniverse
from bot.core.clock import ClockCheck, FixedClock
from bot.core.decimals import ZERO, RoundDirection
from bot.core.enums import AssetClass, Mode, OrderStatus, OrderType, ProductType, Side
from bot.core.ids import new_client_order_id
from bot.core.instruments import InstrumentSpec
from bot.core.journal import Journal, create_journal_engine
from bot.core.market import Bar, Quote
from bot.core.money import Money
from bot.core.orders import AccountSummary, Order, OrderRequest, Position, Signal
from bot.data.events import EventCalendar, StaticEventCalendar
from bot.data.freshness import FreshnessGuard
from bot.data.fx import FXRate, FXService
from bot.markets import MarketState, RulePackRegistry
from bot.markets.fees import FeeRulesMissingError
from bot.markets.pack import DataDrivenRulePack
from bot.risk.alerts import Alert
from bot.risk.ceilings import SellerCeilings
from bot.risk.context import AccountSnapshot, BookPosition, PendingOrder, RiskContext
from bot.risk.keys import StaticKeyProvider
from bot.risk.limits import RiskLimits, profile_limits
from bot.risk.signing import LimitsSnapshot
from bot.risk.state import MemoryStateStore
from bot.risk.stops import ProtectiveStopRegistry, StopAction, StopKind, StopRecord
from bot.risk.system import RiskSystem
from bot.risk.tokens import ApprovedOrder, MemoryNonceStore
from bot.strategies.base import (
    OPEN_MARKET,
    ExitSignal,
    MarketView,
    SpreadSignal,
    Strategy,
    StrategyAction,
)
from bot.strategies.indicators import atr, percentile_rank, returns, stdev

__all__ = ["BacktestConfig", "BacktestEngine", "BacktestResult", "SimFill", "default_product"]

_FEED = "feed"
_FOREVER = timedelta(days=36_500)


def default_product(spec: InstrumentSpec) -> ProductType:
    """Product used for simulated orders: India cash=CNC, India derivatives=NRML, futures=MARGIN."""
    india = spec.instrument.exchange in ("XNSE", "XBOM", "XMCX")
    if spec.instrument.asset_class.is_derivative:
        return ProductType.NRML if india else ProductType.MARGIN
    if india:
        return ProductType.CNC
    return ProductType.CASH


@dataclass
class BacktestConfig:
    start_equity: Decimal = Decimal(100_000)
    base_currency: str = "USD"
    fx_rates: dict[tuple[str, str], Decimal] = field(default_factory=dict)  # (from, to) -> rate
    limits: RiskLimits | None = None  # default: Balanced, no-trade windows off
    fill: FillModelConfig = field(default_factory=FillModelConfig)
    fallback_fee_bps: Decimal = Decimal("1.0")  # used when the rule pack has no fee data for a date
    margin_rate: Decimal = Decimal("0.10")  # initial margin as a fraction of notional
    max_working_bars: int = 5  # unfilled entry orders are cancelled after this many bars
    atr_period: int = 14
    adv_lookback: int = 20
    vol_lookback: int = 120
    brokerage_profile: str | None = None
    events: EventCalendar | None = None
    trading_start: datetime | None = None  # bars before this only warm up the strategies
    close_at_end: bool = True  # mark open positions out at the last close
    products: dict[str, ProductType] = field(default_factory=dict)  # instrument key -> product
    universe: PointInTimeUniverse | None = (
        None  # point-in-time membership (bug #4); None = as supplied
    )


@dataclass(frozen=True)
class SimFill:
    ts: datetime
    instrument_key: str
    side: Side
    quantity: Decimal
    price: Decimal
    fee_base: Decimal
    kind: str  # entry / exit / stop / target / end_of_data
    reason: str


@dataclass
class BacktestResult:
    equity_curve: list[tuple[datetime, Decimal]]
    trades: list[ClosedTrade]
    fills: list[SimFill]
    decisions_approved: int
    rejections: Counter[str]
    costs: CostBreakdown
    warnings: list[str]
    start_equity: Decimal
    base_currency: str
    start: datetime
    end: datetime
    bars_processed: int
    unprotected_events: int  # stop-registry audits that found uncovered quantity (should be 0)
    strategy_ids: list[str]
    params: dict[str, dict[str, str]]
    bars_in_market: int = 0

    @property
    def end_equity(self) -> Decimal:
        return self.equity_curve[-1][1] if self.equity_curve else self.start_equity


class _SilentAlerts:
    def __init__(self) -> None:
        self.alerts: list[Alert] = []

    def emit(self, alert: Alert) -> None:
        self.alerts.append(alert)


class _FixedLimits:
    def __init__(self, snapshot: LimitsSnapshot) -> None:
        self._snapshot = snapshot

    def current(self) -> LimitsSnapshot:
        return self._snapshot


@dataclass
class _Working:
    wid: int
    kind: str  # entry | exit | stop | target
    request: OrderRequest
    spec: InstrumentSpec
    remaining: Decimal
    created_index: int
    strategy_id: str
    reference_price: Decimal | None = None
    trigger: Decimal | None = None  # stop trigger / target price
    approved: ApprovedOrder | None = None
    group: str | None = None


class _SimContext:
    """The strategy's window onto the simulation: completed bars only."""

    def __init__(self, run: _Run) -> None:
        self._run = run

    @property
    def now(self) -> datetime:
        return self._run.now

    def bars(self, instrument_key: str, n: int | None = None) -> Sequence[Bar]:
        hist = self._run.hist.get(instrument_key, [])
        return hist if n is None else hist[-n:]

    def spec(self, instrument_key: str) -> InstrumentSpec:
        return self._run.specs[instrument_key]

    def position(self, instrument_key: str) -> Decimal:
        pos = self._run.portfolio.positions.get(instrument_key)
        return pos.quantity if pos else ZERO

    def market(self, instrument_key: str) -> MarketView:
        return OPEN_MARKET  # bars carry no circuit or halt state

    def open_stop(self, instrument_key: str) -> Decimal | None:
        stop = self._run.stops.get(instrument_key)
        return stop.trigger if stop else None

    def equity(self) -> Money:
        return Money(amount=self._run.current_equity(), currency=self._run.config.base_currency)

    def round_price(
        self, instrument_key: str, price: Decimal, direction: RoundDirection
    ) -> Decimal:
        table = self._run.tick_table(self._run.specs[instrument_key])
        return table.round(price, direction) if table is not None else price


class _Run:
    """State of a single backtest run."""

    def __init__(self, engine: BacktestEngine, strategies: list[Strategy]) -> None:
        self.engine = engine
        self.config = engine.config
        self.registry = engine.registry
        self.specs = engine.specs
        self.strategies = strategies
        self.model = BarFillModel(self.config.fill)
        self.clock = FixedClock(datetime(1970, 1, 2, tzinfo=UTC))
        self.fx = FXService(self.config.base_currency, max_age=_FOREVER, clock=self.clock)
        self.portfolio = Portfolio(self.config.base_currency, self.config.start_equity, self.fx)
        self.hist: dict[str, list[Bar]] = {k: [] for k in self.specs}
        self.marks: dict[str, Decimal] = {}
        self.working: list[_Working] = []
        self.stops: dict[str, _Working] = {}
        self.targets: dict[str, _Working] = {}
        self.pending: list[StrategyAction] = []
        self.products: dict[str, ProductType] = {}
        self.fills: list[SimFill] = []
        self.rejections: Counter[str] = Counter()
        self.approved = 0
        self.warnings: list[str] = []
        self.unprotected = 0
        self.equity_curve: list[tuple[datetime, Decimal]] = []
        self.bar_index: dict[str, int] = dict.fromkeys(self.specs, 0)
        self.now = self.clock.now()
        self.in_market = 0
        self._wid = count(1)
        self.guard = FreshnessGuard(timedelta(seconds=5))
        self.stop_registry = ProtectiveStopRegistry(grace=timedelta(seconds=1))
        self.ctx = _SimContext(self)
        self._build_risk()

    # ------------------------------------------------------------------ setup
    def _build_risk(self) -> None:
        limits = self.config.limits or profile_limits("balanced").model_copy(
            update={"no_trade_open_minutes": 0, "no_trade_close_minutes": 0}
        )
        ceilings = SellerCeilings.product_maximums()
        snapshot = LimitsSnapshot(limits, limits, ceilings, "backtest")
        key = StaticKeyProvider(os.urandom(32))
        self.limits = limits
        self.alerts = _SilentAlerts()
        journal = Journal(create_journal_engine("sqlite://"), Mode.BACKTEST, clock=self.clock)
        self.journal = journal
        self.system = RiskSystem.create(
            mode=Mode.BACKTEST,
            base_currency=self.config.base_currency,
            limits_path=Path("backtest-limits-unused.yaml"),
            ceilings=ceilings,
            limits_keys=key,
            token_keys=key,
            registry=self.registry,
            journal=journal,
            state_store=MemoryStateStore(),
            nonce_store=MemoryNonceStore(),
            alerts=self.alerts,
            limits_source=_FixedLimits(snapshot),
        )
        self.system.heartbeats.register(_FEED, max_silence=_FOREVER)

    def seed_fx(self, start: datetime) -> None:
        base = self.config.base_currency
        for (a, b), rate in self.config.fx_rates.items():
            self.fx.set_rate(FXRate(a, b, rate, start, "backtest-config"))
        needed = {s.instrument.currency for s in self.specs.values()} - {base}
        for ccy in sorted(needed):
            try:
                self.fx.rate(ccy, base)
            except Exception as exc:
                raise ValueError(
                    f"backtest needs an FX rate between {ccy} and {base}: {exc}"
                ) from exc

    # ------------------------------------------------------------------ small helpers
    def pack(self, spec: InstrumentSpec) -> DataDrivenRulePack:
        pack = self.registry.pack_for_exchange(spec.instrument.exchange)
        if not isinstance(pack, DataDrivenRulePack):
            raise ValueError(f"no rule pack for {spec.instrument.exchange}")
        return pack

    def tick_table(self, spec: InstrumentSpec) -> Any:
        return self.pack(spec).tick_table(spec)

    def product_for(self, spec: InstrumentSpec) -> ProductType:
        return self.config.products.get(spec.key) or default_product(spec)

    def current_equity(self) -> Decimal:
        return self.portfolio.equity(self.marks, self.specs)

    def set_now(self, when: datetime) -> None:
        self.now = when
        if when > self.clock.now():
            self.clock.set(when)

    # ------------------------------------------------------------------ risk context
    def _quote(self, spec: InstrumentSpec, bar: Bar) -> Quote:
        half = bar.open * self.config.fill.half_spread_bps / Decimal(10_000)
        table = self.tick_table(spec)
        bid, ask = bar.open - half, bar.open + half
        if table is not None:  # quote on the tick grid
            bid, ask = table.round(bid, RoundDirection.DOWN), table.round(ask, RoundDirection.UP)
        return Quote(
            instrument_key=spec.key,
            bid=bid,
            ask=ask,
            last=bar.open,
            exchange_ts=self.now,
            receive_ts=self.now,
        )

    def _adv(self, key: str) -> Decimal:
        hist = self.hist[key]
        recent = hist[-self.config.adv_lookback :]
        if not recent or all(b.volume == 0 for b in recent):
            return Decimal(10) ** 15  # no volume data (FX/index): never the binding constraint
        days = {b.exchange_ts.date() for b in recent}
        per_day = max(1, round(len(recent) / max(1, len(days))))
        return sum((b.volume for b in recent), ZERO) / len(recent) * per_day

    def _vol_percentile(self, key: str) -> Decimal | None:
        closes = [b.close for b in self.hist[key][-(self.config.vol_lookback + 21) :]]
        if len(closes) < 40:
            return None
        rets = returns(closes)
        series = [s for i in range(20, len(rets) + 1) if (s := stdev(rets[:i], 20)) is not None]
        return (
            percentile_rank(series, min(len(series), self.config.vol_lookback))
            if len(series) >= 2
            else None
        )

    def _account(self) -> AccountSnapshot:
        equity = self.current_equity()
        used = ZERO
        for key, pos in self.portfolio.positions.items():
            spec = self.specs[key]
            if pos.quantity and (
                self.products.get(key) in (ProductType.MARGIN, ProductType.NRML, ProductType.MIS)
                or spec.instrument.asset_class is AssetClass.FUTURE
            ):
                value = abs(
                    self.portfolio._value(spec, self.marks.get(key, pos.avg_price), pos.quantity)
                )
                used += value * self.fx.rate(spec.instrument.currency, self.config.base_currency)
        used *= self.config.margin_rate
        ccy = self.config.base_currency
        summary = AccountSummary(
            account_id="backtest",
            broker="sim",
            equity=Money(amount=max(equity, Decimal("0.01")), currency=ccy),
            cash=Money(amount=self.portfolio.cash, currency=ccy),
            margin_used=Money(amount=used, currency=ccy),
            margin_available=Money(amount=max(ZERO, equity - used), currency=ccy),
            as_of=self.now,
        )
        return AccountSnapshot("sim", summary, reconciled=True, snapshot_at=self.now)

    def risk_context(self, spec: InstrumentSpec, bar: Bar, product: ProductType) -> RiskContext:
        key = spec.key
        quote = self._quote(spec, bar)
        pack = self.pack(spec)
        self.system.heartbeats.beat(_FEED, self.now)
        for name in self.system.heartbeats.components:
            self.system.heartbeats.beat(name, self.now)
        book = tuple(
            BookPosition(
                adapter="sim",
                position=Position(
                    instrument=self.specs[k].instrument,
                    quantity=p.quantity,
                    avg_price=p.avg_price,
                    mark_price=self.marks.get(k, p.avg_price),
                    product=self.products.get(k, ProductType.CASH),
                    updated_at=self.now,
                ),
                spec=self.specs[k],
                mark_price=self.marks.get(k, p.avg_price),
                strategy_id=p.strategy_id or None,
                stop_price=self.stops[k].trigger if k in self.stops else None,
            )
            for k, p in self.portfolio.positions.items()
            if p.quantity != 0
        )
        pending = tuple(
            PendingOrder(
                "sim",
                Order(
                    request=w.request,
                    status=OrderStatus.ACKNOWLEDGED,
                    filled_quantity=ZERO,
                    created_at=self.now,
                    updated_at=self.now,
                ),
                w.spec,
            )
            for w in self.working
            if w.kind == "entry" and w.request.limit_price is not None
        )
        return RiskContext(
            now=self.now,
            trading_day=pack.local_date(spec.instrument.exchange, self.now),
            mode=Mode.BACKTEST,
            adapter="sim",
            accounts=(self._account(),),
            spec=spec,
            market=MarketState(
                as_of=self.now,
                last_price=bar.open,
                prev_close=self.marks.get(key),
                best_bid=quote.bid,
                best_ask=quote.ask,
            ),
            quote=quote,
            freshness=self.guard.evaluate(quote, self.now),
            fx=self.fx,
            events=self.config.events or StaticEventCalendar([]),
            product=product,
            book=book,
            pending=pending,
            atr=atr(self.hist[key], self.config.atr_period),
            adv=self._adv(key),
            volatility_percentile=self._vol_percentile(key),
            clock_check=ClockCheck(True, Decimal(0), "backtest", Decimal(500), "simulated clock"),
            clock_checked_at=self.now,
            margin_estimator=lambda req: self._margin_estimate(spec, req, bar),
            brokerage_profile=self.config.brokerage_profile,
        )

    def _margin_estimate(self, spec: InstrumentSpec, req: OrderRequest, bar: Bar) -> Money:
        price = req.limit_price or bar.open
        notional = spec.notional(price, req.quantity)
        return Money(amount=notional.amount * self.config.margin_rate, currency=notional.currency)

    # ------------------------------------------------------------------ order intake
    def submit_signal(self, signal: Signal, bar: Bar) -> None:
        spec = self.specs[signal.instrument.key]
        universe = self.config.universe
        if universe is not None:
            day = self.pack(spec).local_date(spec.instrument.exchange, self.now)
            if not universe.contains(spec.key, day):
                self.rejections[
                    "not a member of the point-in-time universe on the signal date"
                ] += 1
                return
        product = self.product_for(spec)
        decision = self.system.engine.evaluate(signal, self.risk_context(spec, bar, product))
        if not decision.approved or decision.approved_order is None:
            self.rejections[f"{decision.rejected_by}: {decision.reason[:90]}"] += 1
            return
        approved = self.system.require_approval(decision.approved_order, self.now)  # the chokepoint
        self.approved += 1
        self.products[spec.key] = product
        request = approved.request
        entry = _Working(
            next(self._wid),
            "entry",
            request,
            spec,
            request.quantity,
            self.bar_index[spec.key],
            signal.strategy_id,
            reference_price=self.marks.get(spec.key),
            approved=approved,
        )
        self.working.append(entry)

    def submit_exit(self, action: ExitSignal, bar: Bar) -> None:
        spec = self.specs[action.instrument_key]
        pos = self.portfolio.positions.get(spec.key)
        if pos is None or pos.quantity == 0:
            return
        qty = (
            abs(pos.quantity)
            if action.quantity is None
            else min(abs(pos.quantity), action.quantity)
        )
        side = Side.SELL if pos.quantity > 0 else Side.BUY
        request = OrderRequest(
            client_order_id=new_client_order_id(Mode.BACKTEST),
            mode=Mode.BACKTEST,
            instrument=spec.instrument,
            side=side,
            order_type=OrderType.MARKET,
            quantity=qty,
            product=self.products.get(spec.key, ProductType.CASH),
            reduce_only=True,
            strategy_id=action.strategy_id,
            strategy_version="exit",
            account_id="sim",
            created_at=self.now,
        )
        decision = self.system.engine.evaluate_exit(
            request, self.risk_context(spec, bar, request.product)
        )
        if not decision.approved or decision.approved_order is None:
            self.rejections[f"exit {decision.rejected_by}: {decision.reason[:80]}"] += 1
            return
        self.system.require_approval(decision.approved_order, self.now)
        self.working.append(
            _Working(
                next(self._wid),
                "exit",
                request,
                spec,
                qty,
                self.bar_index[spec.key],
                action.strategy_id,
                reference_price=self.marks.get(spec.key),
            )
        )

    # ------------------------------------------------------------------ matching
    def match_bar(self, key: str, bar: Bar) -> None:
        spec = self.specs[key]
        step = spec.quantity_step
        fresh: set[int] = set()
        for passno in (1, 2):
            order = ("stop", "target", "exit", "entry") if passno == 1 else ("stop", "target")
            for kind in order:
                for w in [w for w in self.working if w.spec.key == key and w.kind == kind]:
                    if passno == 2 and w.wid not in fresh:
                        continue
                    if w not in self.working:  # cancelled meanwhile (OCO)
                        continue
                    if w.kind != "entry" and not self._still_reduces(w):
                        continue
                    result = self._try_fill(w, bar, step)
                    if result is not None:
                        before = {x.wid for x in self.working}
                        self._execute(w, result, bar)
                        fresh |= {x.wid for x in self.working} - before

    def _still_reduces(self, w: _Working) -> bool:
        """Reduce-only discipline: an exit/stop/target may only shrink the position that exists
        *now*.  If another order already closed it (a stop gapped through, then a queued exit
        arrives), the leftover order is cancelled; it must never open the opposite position."""
        pos = self.portfolio.positions.get(w.spec.key)
        held = pos.quantity if pos else ZERO
        closing = Side.SELL if held > 0 else Side.BUY
        if held == 0 or w.request.side is not closing:
            self.working.remove(w)
            for book in (self.stops, self.targets):
                if book.get(w.spec.key) is w:
                    del book[w.spec.key]
            return False
        w.remaining = min(w.remaining, abs(held))
        return True

    def _try_fill(self, w: _Working, bar: Bar, step: Decimal) -> FillResult | None:
        side = w.request.side
        if w.kind == "stop":
            assert w.trigger is not None
            return self.model.stop(side, w.trigger, w.remaining, bar, step)
        if w.kind == "target":
            assert w.trigger is not None
            return self.model.target(side, w.trigger, w.remaining, bar, step)
        if w.request.order_type is OrderType.LIMIT and w.request.limit_price is not None:
            return self.model.limit(side, w.request.limit_price, w.remaining, bar, step)
        return self.model.market(side, w.remaining, bar, step)

    @staticmethod
    def _reference(w: _Working, bar: Bar) -> Decimal | None:
        """Price against which slippage is measured: the open for market/limit entries and
        exits (the best a zero-cost trader could do at that moment), the trigger for stops."""
        if w.kind == "stop":
            return w.trigger
        if w.kind == "target":
            return None
        return bar.open

    def _on_tick(self, spec: InstrumentSpec, price: Decimal, side: Side) -> Decimal:
        """Executions happen on the tick grid; round against the trader (buys up, sells down)."""
        table = self.tick_table(spec)
        if table is None:
            return price
        return table.round(price, RoundDirection.UP if side is Side.BUY else RoundDirection.DOWN)

    def _fee(
        self, spec: InstrumentSpec, side: Side, qty: Decimal, price: Decimal, product: ProductType
    ) -> tuple[Decimal, bool]:
        try:
            fee = (
                self.pack(spec)
                .estimate_fees(
                    spec,
                    side,
                    qty,
                    price,
                    self.now.date(),
                    product=product,
                    brokerage_profile=self.config.brokerage_profile,
                )
                .total
            )
        except (LookupError, FeeRulesMissingError):
            # Fee schedules are point-in-time data.  Outside the dated rules, charge a flat
            # approximation (and say so in the result) rather than silently assuming zero.
            notional = spec.notional(price, qty)
            base = self.fx.convert(notional, self.config.base_currency).amount
            return base * self.config.fallback_fee_bps / Decimal(10_000), True
        return self.fx.convert(fee, self.config.base_currency).amount, False

    def _execute(self, w: _Working, result: FillResult, bar: Bar) -> None:
        spec, key = w.spec, w.spec.key
        qty = min(result.quantity, w.remaining)
        side = w.request.side
        price = self._on_tick(spec, result.price, side)
        product = self.products.get(key, w.request.product)
        fee, missing = self._fee(spec, side, qty, price, product)
        reason = {"entry": "signal", "exit": "exit_signal", "stop": "stop", "target": "target"}[
            w.kind
        ]
        self.portfolio.apply_fill(
            spec,
            side,
            qty,
            price,
            fee,
            self.now,
            strategy_id=w.strategy_id,
            reference_price=self._reference(w, bar),
            exit_reason=reason,
            missing_fee_data=missing,
        )
        self.fills.append(SimFill(self.now, key, side, qty, price, fee, w.kind, result.reason))
        w.remaining -= qty
        if w.remaining <= 0:
            self.working.remove(w)
            if w.kind == "stop":
                self.stops.pop(key, None)
            if w.kind == "target":
                self.targets.pop(key, None)
        pos = self.portfolio.positions.get(key)
        held = pos.quantity if pos else ZERO
        if (
            w.kind == "entry"
            and w.approved is not None
            and held != 0
            and w.approved.stop_price is not None
        ):
            self._protect(w, spec, held)
        if held == 0:  # flat: OCO partners are cancelled
            self._cancel_protection(key)
            self.stop_registry.remove("sim", key)
        elif w.kind in ("stop", "target", "exit"):
            self._resize_protection(key, abs(held))
            self._register_stop(key, held)
        # a fill for a protective order cancels its OCO partner when the position is gone (above)

    def _protect(self, entry: _Working, spec: InstrumentSpec, held: Decimal) -> None:
        """Create or resize the protective stop/target so they cover the *filled* quantity."""
        key = spec.key
        approved = entry.approved
        assert approved is not None and approved.stop_price is not None
        closing = Side.SELL if held > 0 else Side.BUY
        qty = abs(held)
        stop = self.stops.get(key)
        if stop is None:
            req = entry.request.model_copy(
                update={
                    "side": closing,
                    "order_type": OrderType.STOP,
                    "limit_price": None,
                    "stop_price": approved.stop_price,
                    "reduce_only": True,
                }
            )
            stop = _Working(
                next(self._wid),
                "stop",
                req,
                spec,
                qty,
                self.bar_index[key],
                entry.strategy_id,
                trigger=approved.stop_price,
                group=key,
            )
            self.working.append(stop)
            self.stops[key] = stop
        else:
            stop.remaining = qty
        if approved.target_price is not None:
            target = self.targets.get(key)
            if target is None:
                req = entry.request.model_copy(
                    update={
                        "side": closing,
                        "order_type": OrderType.LIMIT,
                        "limit_price": approved.target_price,
                        "stop_price": None,
                        "reduce_only": True,
                    }
                )
                target = _Working(
                    next(self._wid),
                    "target",
                    req,
                    spec,
                    qty,
                    self.bar_index[key],
                    entry.strategy_id,
                    trigger=approved.target_price,
                    group=key,
                )
                self.working.append(target)
                self.targets[key] = target
            else:
                target.remaining = qty
        self._register_stop(key, held)

    def _resize_protection(self, key: str, qty: Decimal) -> None:
        for book in (self.stops, self.targets):
            order = book.get(key)
            if order is not None:
                order.remaining = qty

    def _cancel_protection(self, key: str) -> None:
        for book in (self.stops, self.targets):
            order = book.pop(key, None)
            if order is not None and order in self.working:
                self.working.remove(order)

    def _register_stop(self, key: str, held: Decimal) -> None:
        stop = self.stops.get(key)
        if stop is None or held == 0:
            return
        side = Side.BUY if held > 0 else Side.SELL
        assert stop.trigger is not None
        self.stop_registry.upsert(
            StopRecord(
                "sim", key, side, stop.trigger, abs(held), StopKind.SYNTHETIC, None, self.now
            )
        )

    def audit_stops(self) -> None:
        positions = [("sim", k, p.quantity) for k, p in self.portfolio.positions.items()]
        for audit in self.stop_registry.audit(positions, self.now):
            if (
                audit.action in (StopAction.ALERT, StopAction.FLATTEN)
                and audit.unprotected_quantity > 0
            ):
                self.unprotected += 1

    def expire_working(self, key: str) -> None:
        for w in list(self.working):
            if (
                w.spec.key == key
                and w.kind == "entry"
                and self.bar_index[key] - w.created_index >= self.config.max_working_bars
            ):
                self.working.remove(w)

    # ------------------------------------------------------------------ strategies
    def run_strategies(self, key: str) -> None:
        trading = self.config.trading_start is None or self.now >= self.config.trading_start
        for strategy in self.strategies:
            try:
                for action in strategy.on_bar(self.ctx, key):
                    if not trading:
                        continue
                    if isinstance(
                        action, SpreadSignal
                    ):  # no option data here: a spread is never simulated
                        self.warnings.append(
                            f"{strategy.id}: option spreads cannot be backtested; ignored"
                        )
                        continue
                    k = (
                        action.instrument.key
                        if isinstance(action, Signal)
                        else action.instrument_key
                    )
                    if k not in self.specs:
                        self.warnings.append(
                            f"{strategy.id} emitted an action for unknown instrument {k}"
                        )
                        continue
                    self.pending.append(action)
            except Exception as exc:  # a broken strategy must not corrupt the run
                self.warnings.append(f"strategy {strategy.id} raised {type(exc).__name__}: {exc}")
        # trailing stops: tighten only, effective from the next bar
        for strategy in self.strategies:
            for k, stop in list(self.stops.items()):
                held = self.portfolio.positions.get(k)
                if held is None or held.quantity == 0 or k != key:
                    continue
                new = strategy.update_stop(self.ctx, k)
                if new is None or stop.trigger is None:
                    continue
                tighter = new > stop.trigger if held.quantity > 0 else new < stop.trigger
                if tighter:
                    stop.trigger = new
                    self._register_stop(k, held.quantity)

    def drain_pending(self, key: str, bar: Bar) -> None:
        keep: list[StrategyAction] = []
        for action in self.pending:
            if isinstance(action, SpreadSignal):
                continue  # never queued (see above); dropped rather than simulated
            k = action.instrument.key if isinstance(action, Signal) else action.instrument_key
            if k != key:
                keep.append(action)
            elif isinstance(action, Signal):
                self.submit_signal(action, bar)
            else:
                self.submit_exit(action, bar)
        self.pending = keep


@dataclass
class BacktestEngine:
    registry: RulePackRegistry
    specs: dict[str, InstrumentSpec]
    strategy_factories: Sequence[Callable[[], Strategy]]
    config: BacktestConfig = field(default_factory=BacktestConfig)

    @classmethod
    def create(
        cls,
        registry: RulePackRegistry,
        specs: Sequence[InstrumentSpec],
        strategy_factories: Sequence[Callable[[], Strategy]],
        config: BacktestConfig | None = None,
    ) -> BacktestEngine:
        return cls(
            registry, {s.key: s for s in specs}, strategy_factories, config or BacktestConfig()
        )

    def run(self, bars: Mapping[str, Sequence[Bar]]) -> BacktestResult:
        strategies = [f() for f in self.strategy_factories]
        run = _Run(self, strategies)
        events: list[tuple[datetime, int, str, Bar]] = []
        for key, series in bars.items():
            if key not in self.specs:
                raise ValueError(f"bars supplied for {key} but no instrument spec")
            ordered = sorted(series, key=lambda b: b.exchange_ts)
            for b in ordered:
                if b.instrument_key != key:
                    raise ValueError(f"bar for {b.instrument_key} filed under {key}")
                events.append((b.end_ts, 0, key, b))  # close before open at the same instant
                events.append((b.exchange_ts, 1, key, b))
        if not events:
            raise ValueError("no bars to run")
        events.sort(key=lambda e: (e[0], e[1], e[2]))
        start, end = events[0][0], events[-1][0]
        run.set_now(start)
        run.seed_fx(start)
        bars_processed = 0
        i = 0
        while i < len(events):
            when, kind, key, bar = events[i]
            run.set_now(when)
            if kind == 1:  # OPEN: execute last close's decisions, then match resting orders
                run.drain_pending(key, bar)
                run.match_bar(key, bar)
                i += 1
                continue
            group: list[tuple[str, Bar]] = []  # every bar that completes at this instant
            while i < len(events) and events[i][0] == when and events[i][1] == 0:
                group.append((events[i][2], events[i][3]))
                i += 1
            bars_processed += len(group)
            self._on_closes(run, when, group)
        if self.config.close_at_end:
            self._mark_out(run)
        curve = self._dedupe(run.equity_curve)
        if self.config.close_at_end and curve:
            curve[-1] = (curve[-1][0], run.current_equity())
        warnings = list(run.warnings)
        if run.portfolio.costs.fills_without_fee_data:
            warnings.append(
                f"{run.portfolio.costs.fills_without_fee_data} fills had no fee data for "
                "their date/market: a flat approximation was charged, so actual costs may differ"
            )
        if not run.fills:
            warnings.append("no trades were executed")
        warnings.append(self._universe_note(bars))
        return BacktestResult(
            equity_curve=curve,
            trades=list(run.portfolio.trades),
            fills=run.fills,
            decisions_approved=run.approved,
            rejections=run.rejections,
            costs=run.portfolio.costs,
            warnings=warnings,
            start_equity=self.config.start_equity,
            base_currency=self.config.base_currency,
            start=start,
            end=end,
            bars_processed=bars_processed,
            unprotected_events=run.unprotected,
            strategy_ids=[s.id for s in strategies],
            params={s.id: {k: str(v) for k, v in s.params.items()} for s in strategies},
            bars_in_market=run.in_market,
        )

    def _on_closes(self, run: _Run, when: datetime, group: Sequence[tuple[str, Bar]]) -> None:
        """Bars completing at ``when``: all are appended *before* any strategy runs, so a
        cross-sectional strategy sees the same moment for every instrument regardless of order."""
        for key, bar in group:
            run.bar_index[key] += 1
            run.hist[key].append(bar)
            run.marks[key] = bar.close
            run.portfolio.mark(key, bar.high, bar.low)
            pos = run.portfolio.positions.get(key)
            if pos is not None and pos.quantity != 0:
                run.in_market += 1
            run.expire_working(key)
        run.audit_stops()
        if self.config.trading_start is None or when >= self.config.trading_start:
            first = not run.equity_curve
            run.equity_curve.append(
                (
                    when,
                    self.config.start_equity if first and not run.fills else run.current_equity(),
                )
            )
        for key, _ in group:
            run.run_strategies(key)

    def _universe_note(self, bars: Mapping[str, Sequence[Bar]]) -> str:
        universe = self.config.universe
        if universe is None:
            return (
                "Survivorship: no point-in-time universe was supplied; the instrument list is "
                "today's view and delisted names are missing, which flatters stock-selection "
                "strategies"
            )
        outside = sorted(set(bars) - universe.instrument_keys)
        note = f"Point-in-time universe '{universe.name}' used"
        if universe.source:
            note += f" (source: {universe.source})"
        if outside:
            note += f"; {len(outside)} instrument(s) with bars were never members"
        return note

    @staticmethod
    def _dedupe(curve: list[tuple[datetime, Decimal]]) -> list[tuple[datetime, Decimal]]:
        out: list[tuple[datetime, Decimal]] = []
        for ts, value in curve:
            if out and out[-1][0] == ts:
                out[-1] = (ts, value)
            else:
                out.append((ts, value))
        return out

    @staticmethod
    def _mark_out(run: _Run) -> None:
        """Close what is still open at the last close so every trade is accounted for."""
        for key, pos in list(run.portfolio.positions.items()):
            if pos.quantity == 0:
                continue
            spec = run.specs[key]
            price = run.marks.get(key, pos.avg_price)
            side = Side.SELL if pos.quantity > 0 else Side.BUY
            qty = abs(pos.quantity)
            fee, missing = run._fee(spec, side, qty, price, run.products.get(key, ProductType.CASH))
            run.portfolio.apply_fill(
                spec,
                side,
                qty,
                price,
                fee,
                run.now,
                strategy_id=pos.strategy_id,
                reference_price=None,
                exit_reason="end_of_data",
                missing_fee_data=missing,
            )
            run.fills.append(
                SimFill(run.now, key, side, qty, price, fee, "end_of_data", "mark-out")
            )
            run._cancel_protection(key)

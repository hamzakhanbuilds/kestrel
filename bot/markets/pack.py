"""The ``RulePack`` interface and its data-driven implementation.

Flow for every order (SPEC §4.2): ``normalize`` (round price to tick in the safe direction and
quantity *down* to lot), then ``validate`` (fail closed: any violation blocks the order).  The
Risk Engine calls ``validate`` before approving and the OMS again before sending.

Precedence for numbers: the daily instrument master (``InstrumentSpec``) > the pack's dated data
files.  Nothing about lots, ticks, bands or sessions is a code constant (bug class #6).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from bot.core.decimals import ceil_to_multiple, floor_to_multiple, is_multiple_of
from bot.core.enums import AssetClass, OrderType, ProductType, Side
from bot.core.instruments import InstrumentSpec, PriceBand
from bot.core.orders import OrderRequest
from bot.core.ticks import TickTable
from bot.markets.fees import FeeBreakdown, FeeContext, FeeSchedule
from bot.markets.loader import LoadedPackData
from bot.markets.schedule import BaselineFactory, Coverage, SessionSchedule, SessionWindow
from bot.markets.schema import ExchangeRules, MisRules, ShortSaleRule
from bot.markets.types import (
    CircuitLock,
    MarketState,
    NormalizationError,
    SessionState,
    Violation,
    ViolationCode,
)

__all__ = ["DataDrivenRulePack", "RulePack"]

_HUNDRED = Decimal(100)


class RulePack(ABC):
    """Per-market rules.  One pack covers one or more exchanges."""

    pack_id: str

    @property
    @abstractmethod
    def exchanges(self) -> frozenset[str]: ...

    @abstractmethod
    def session_state(
        self, exchange: str, asset_class: AssetClass, at: datetime
    ) -> tuple[SessionState, SessionWindow | None]: ...

    @abstractmethod
    def is_trading_day(self, exchange: str, asset_class: AssetClass, day: date) -> bool | None: ...

    @abstractmethod
    def settlement_date(
        self, exchange: str, asset_class: AssetClass, trade_date: date
    ) -> date | None: ...

    @abstractmethod
    def tick_table(self, spec: InstrumentSpec) -> TickTable | None: ...

    @abstractmethod
    def lot_size(self, spec: InstrumentSpec) -> Decimal: ...

    @abstractmethod
    def price_band(self, spec: InstrumentSpec, state: MarketState) -> PriceBand | None: ...

    @abstractmethod
    def supported_order_types(self, exchange: str) -> frozenset[OrderType]: ...

    @abstractmethod
    def max_order_quantity(self, spec: InstrumentSpec) -> Decimal | None: ...

    @abstractmethod
    def short_sale_rule(self, exchange: str, asset_class: AssetClass) -> ShortSaleRule: ...

    @abstractmethod
    def estimate_fees(
        self,
        spec: InstrumentSpec,
        side: Side,
        quantity: Decimal,
        price: Decimal,
        on: date,
        *,
        product: ProductType | None = None,
        brokerage_profile: str | None = None,
    ) -> FeeBreakdown: ...

    @abstractmethod
    def validate(
        self, request: OrderRequest, spec: InstrumentSpec, state: MarketState
    ) -> list[Violation]:
        """All reasons the order must not be sent.  Empty list = acceptable."""

    @abstractmethod
    def validate_presend(self, request: OrderRequest, spec: InstrumentSpec) -> list[Violation]:
        """The structural rules checked again immediately before an order is sent (SPEC §4.2):
        exchange, instrument, order type, quantity (lot, minimum, freeze) and the price grid.
        Session and band are judged at approval time, against the market state then."""

    @abstractmethod
    def normalize(self, request: OrderRequest, spec: InstrumentSpec) -> OrderRequest:
        """Round price to tick (safe direction) and quantity down to lot.  May raise
        :class:`NormalizationError` (e.g. quantity rounds to zero)."""

    @abstractmethod
    def clamp_to_band(
        self, request: OrderRequest, spec: InstrumentSpec, state: MarketState
    ) -> OrderRequest:
        """Pull a limit price inside the price band, but only in the direction that is safe."""


class DataDrivenRulePack(RulePack):
    """A rule pack whose behaviour comes entirely from its data files."""

    def __init__(
        self, loaded: LoadedPackData, baseline_factory: BaselineFactory | None = None
    ) -> None:
        self.loaded = loaded
        self.data = loaded.data
        self.pack_id = loaded.data.pack
        self._fees: FeeSchedule | None = loaded.fees
        self._schedules: dict[str, list[tuple[SessionSchedule, frozenset[AssetClass] | None]]] = {}
        for code, rules in self.data.exchanges.items():
            entries: list[tuple[SessionSchedule, frozenset[AssetClass] | None]] = []
            for definition in rules.schedules:
                baseline = (
                    baseline_factory(definition.baseline_calendar)
                    if baseline_factory and definition.baseline_calendar
                    else None
                )
                entries.append(
                    (SessionSchedule(definition, rules.timezone, baseline), definition.applies_to)
                )
            self._schedules[code] = entries

    # ------------------------------------------------------------------ metadata
    @property
    def exchanges(self) -> frozenset[str]:
        return frozenset(self.data.exchanges)

    @property
    def data_version(self) -> str:
        return f"{self.pack_id}@{self.data.effective_from}#{self.loaded.content_hash[:12]}"

    def exchange_rules(self, exchange: str) -> ExchangeRules:
        return self.data.exchanges[exchange]

    def schedule_for(self, exchange: str, asset_class: AssetClass) -> SessionSchedule | None:
        for schedule, applies_to in self._schedules.get(exchange, []):
            if applies_to is None or asset_class in applies_to:
                return schedule
        return None

    # ------------------------------------------------------------------ sessions / calendar
    def session_state(
        self, exchange: str, asset_class: AssetClass, at: datetime
    ) -> tuple[SessionState, SessionWindow | None]:
        schedule = self.schedule_for(exchange, asset_class)
        if schedule is None:
            return SessionState.UNKNOWN, None
        return schedule.state_at(at)

    def is_trading_day(self, exchange: str, asset_class: AssetClass, day: date) -> bool | None:
        schedule = self.schedule_for(exchange, asset_class)
        return None if schedule is None else schedule.is_trading_day(day)

    def local_date(self, exchange: str, at: datetime) -> date:
        """The calendar date at ``at`` in the exchange's local time zone."""
        return at.astimezone(ZoneInfo(self.exchange_rules(exchange).timezone)).date()

    def minutes_to_mis_square_off(
        self, exchange: str, broker: str | None, at: datetime
    ) -> Decimal | None:
        """Minutes until the broker's intraday (MIS) auto square-off today; negative once past.
        ``None`` when the exchange has no MIS rules."""
        cutoff = self.mis_square_off(exchange, broker)
        if cutoff is None:
            return None
        tz = ZoneInfo(self.exchange_rules(exchange).timezone)
        local = at.astimezone(tz)
        deadline = datetime.combine(local.date(), cutoff, tzinfo=tz)
        return Decimal((deadline - local).total_seconds()) / Decimal(60)

    def calendar_coverage(self, exchange: str, asset_class: AssetClass, day: date) -> Coverage:
        schedule = self.schedule_for(exchange, asset_class)
        return Coverage.NONE if schedule is None else schedule.coverage(day)

    def settlement_date(
        self, exchange: str, asset_class: AssetClass, trade_date: date
    ) -> date | None:
        """Trade date plus N *trading* days; ``None`` if the calendar is unknown."""
        days = self.exchange_rules(exchange).settlement_days.get(asset_class)
        if days is None:
            return None
        schedule = self.schedule_for(exchange, asset_class)
        if schedule is None:
            return None
        current = trade_date
        remaining = days
        for _ in range(days * 10 + 14):
            if remaining == 0:
                return current
            current += timedelta(days=1)
            trading = schedule.is_trading_day(current)
            if trading is None:
                return None
            if trading:
                remaining -= 1
        return None

    # ------------------------------------------------------------------ numbers
    def tick_table(self, spec: InstrumentSpec) -> TickTable | None:
        if spec.tick_table is not None:
            return spec.tick_table
        return self.exchange_rules(spec.instrument.exchange).tick_table_default(
            spec.instrument.asset_class
        )

    def lot_size(self, spec: InstrumentSpec) -> Decimal:
        return spec.quantity_step

    def max_order_quantity(self, spec: InstrumentSpec) -> Decimal | None:
        return spec.freeze_quantity

    def supported_order_types(self, exchange: str) -> frozenset[OrderType]:
        return self.exchange_rules(exchange).order_types

    def short_sale_rule(self, exchange: str, asset_class: AssetClass) -> ShortSaleRule:
        rules = self.exchange_rules(exchange)
        return rules.short_sale.get(asset_class, rules.default_short_sale)

    def price_band(self, spec: InstrumentSpec, state: MarketState) -> PriceBand | None:
        """Intersection of every band we know: instrument master, live/dynamic, daily circuit."""
        bands: list[PriceBand] = []
        if spec.price_band is not None:
            bands.append(spec.price_band)
        if state.price_band is not None:
            bands.append(state.price_band)
        rules = self.exchange_rules(spec.instrument.exchange)
        if spec.circuit_pct is None and rules.daily_price_limit_table and state.prev_close:
            amount = rules.daily_limit_for(state.prev_close)
            if amount is not None:
                lower, upper = state.prev_close - amount, state.prev_close + amount
                table = self.tick_table(spec)
                if table is not None:
                    lower, upper = _ceil_tick(table, lower), _floor_tick(table, upper)
                bands.append(PriceBand(lower=max(lower, Decimal(0)), upper=upper))
        circuit = spec.circuit_pct
        if circuit is None and not rules.daily_price_limit_table:
            circuit = self.exchange_rules(
                spec.instrument.exchange
            ).daily_price_limit_pct  # the venue's own daily limit
        if circuit is not None and state.prev_close is not None:
            pct = circuit / _HUNDRED
            lower = state.prev_close * (1 - pct)
            upper = state.prev_close * (1 + pct)
            table = self.tick_table(spec)
            if table is not None:  # only prices on the tick grid *inside* the band are valid
                lower = _ceil_tick(table, lower)
                upper = _floor_tick(table, upper)
            bands.append(PriceBand(lower=lower, upper=upper))
        if not bands:
            return None
        lowers = [b.lower for b in bands if b.lower is not None]
        uppers = [b.upper for b in bands if b.upper is not None]
        return PriceBand(
            lower=max(lowers) if lowers else None, upper=min(uppers) if uppers else None
        )

    def day_trading_allowed(self, exchange: str) -> bool:
        """``False`` where a position bought today cannot be sold today."""
        return self.exchange_rules(exchange).day_trading == "allowed"

    def mis_square_off(self, exchange: str, broker: str | None) -> time | None:
        mis = self.exchange_rules(exchange).mis
        if mis is None:
            return None
        if broker is not None and broker in mis.broker_square_off:
            return mis.broker_square_off[broker]
        return mis.default_square_off

    # ------------------------------------------------------------------ fees
    def segment_for(self, spec: InstrumentSpec, product: ProductType | None) -> str:
        """Fee segment key; packs with product/segment-specific fees override this."""
        return spec.instrument.asset_class.value.lower()

    def fees_covered_until(self, day: date) -> date | None:
        """Last day this pack's fee data covers (``None``: open-ended).  Raises ``LookupError`` if
        the pack has no fee data, ``FeeRulesMissingError`` if none applies on ``day``: orders are
        then refused, because their costs cannot be computed."""
        if self._fees is None:
            raise LookupError(f"pack '{self.pack_id}' has no fee data")
        return self._fees.covered_until(day)

    def estimate_fees(
        self,
        spec: InstrumentSpec,
        side: Side,
        quantity: Decimal,
        price: Decimal,
        on: date,
        *,
        product: ProductType | None = None,
        brokerage_profile: str | None = None,
    ) -> FeeBreakdown:
        if self._fees is None:
            raise LookupError(f"pack '{self.pack_id}' has no fee data")
        ctx = FeeContext(
            segment=self.segment_for(spec, product),
            exchange=spec.instrument.exchange,
            side=side,
            quantity=quantity,
            price=price,
            multiplier=spec.multiplier,
            price_divisor=spec.price_divisor,
            brokerage_profile=brokerage_profile,
        )
        return self._fees.compute(ctx, on)

    # ------------------------------------------------------------------ validate
    def validate(
        self, request: OrderRequest, spec: InstrumentSpec, state: MarketState
    ) -> list[Violation]:
        instrument = request.instrument
        if instrument.exchange not in self.exchanges:
            return [
                Violation(
                    ViolationCode.UNKNOWN_EXCHANGE,
                    f"rule pack '{self.pack_id}' has no rules for exchange {instrument.exchange}",
                )
            ]
        if spec.instrument.key != instrument.key:
            return [
                Violation(
                    ViolationCode.INSTRUMENT_MISMATCH,
                    f"order is for {instrument.key} but spec is for {spec.instrument.key}",
                )
            ]
        rules = self.exchange_rules(instrument.exchange)
        violations: list[Violation] = []
        violations += self._check_tradable(spec, state, request)
        violations += self._check_session(request, rules, state)
        violations += self._check_order_type(request, rules)
        violations += self._check_product(request, rules)
        violations += self._check_quantity(request, spec)
        violations += self._check_prices(request, spec, state)
        violations += self._check_short(request, spec, rules)
        violations += self._check_mis(request, rules, state)
        violations += self._check_short_sale_test(request, spec, state)
        violations += self.extra_violations(request, spec, state)
        return violations

    def extra_violations(
        self, request: OrderRequest, spec: InstrumentSpec, state: MarketState
    ) -> list[Violation]:
        """Hook for market-specific rules (overridden by India/US packs)."""
        return []

    def short_sale_test_active(self, spec: InstrumentSpec, state: MarketState) -> bool:
        """Whether the venue's short-sale price test applies now: flagged by the caller
        (``ssr_active``, e.g. carried over from yesterday) or triggered by today's fall."""
        if state.ssr_active:
            return True
        rules = self.exchange_rules(spec.instrument.exchange)
        pct = rules.short_sale_trigger_pct
        if pct is None or state.prev_close is None or state.last_price is None:
            return False
        return state.last_price <= state.prev_close * (1 - pct / _HUNDRED)

    def _check_short_sale_test(
        self, request: OrderRequest, spec: InstrumentSpec, state: MarketState
    ) -> list[Violation]:
        if request.side is not Side.SELL or request.reduce_only:
            return []
        if not self.short_sale_test_active(spec, state):
            return []
        rules = self.exchange_rules(spec.instrument.exchange)
        if request.order_type is not OrderType.LIMIT or request.limit_price is None:
            return [
                Violation(
                    ViolationCode.SHORT_SALE_RESTRICTED,
                    f"{spec.key} is under a short-sale price test: short sales must be "
                    "limit orders priced above the best bid",
                )
            ]
        floor = state.best_bid
        if rules.short_sale_price_test == "above_last" and state.last_price is not None:
            floor = state.last_price if floor is None else max(floor, state.last_price)
        if floor is None:
            return [
                Violation(
                    ViolationCode.MISSING_MARKET_DATA,
                    f"{spec.key} is under a short-sale price test and the best bid is unknown",
                )
            ]
        if request.limit_price <= floor:
            return [
                Violation(
                    ViolationCode.SHORT_SALE_RESTRICTED,
                    f"short-sale price test: limit {request.limit_price} must be above {floor}",
                )
            ]
        return []

    def validate_presend(self, request: OrderRequest, spec: InstrumentSpec) -> list[Violation]:
        instrument = request.instrument
        if instrument.exchange not in self.exchanges:
            return [
                Violation(
                    ViolationCode.UNKNOWN_EXCHANGE,
                    f"rule pack '{self.pack_id}' has no rules for exchange {instrument.exchange}",
                )
            ]
        if spec.instrument.key != instrument.key:
            return [
                Violation(
                    ViolationCode.INSTRUMENT_MISMATCH,
                    f"order is for {instrument.key} but spec is for {spec.instrument.key}",
                )
            ]
        rules = self.exchange_rules(instrument.exchange)
        return [
            *self._check_order_type(request, rules),
            *self._check_quantity(request, spec),
            *self._check_price_grid(request, spec),
        ]

    def _check_tradable(
        self, spec: InstrumentSpec, state: MarketState, request: OrderRequest
    ) -> list[Violation]:
        out: list[Violation] = []
        if not spec.is_tradable:
            out.append(Violation(ViolationCode.NOT_TRADABLE, f"{spec.key} is flagged not tradable"))
        if state.halted:
            out.append(Violation(ViolationCode.HALTED, f"{spec.key} is halted"))
        if (state.circuit_lock is CircuitLock.UPPER and request.side is Side.BUY) or (
            state.circuit_lock is CircuitLock.LOWER and request.side is Side.SELL
        ):
            out.append(
                Violation(
                    ViolationCode.CIRCUIT_LOCK,
                    f"{spec.key} is locked at its {state.circuit_lock.value} circuit; "
                    f"a {request.side.value} cannot execute",
                )
            )
        return out

    def _check_session(
        self, request: OrderRequest, rules: ExchangeRules, state: MarketState
    ) -> list[Violation]:
        instrument = request.instrument
        session, window = self.session_state(
            instrument.exchange, instrument.asset_class, state.as_of
        )
        if session is SessionState.UNKNOWN:
            return [
                Violation(
                    ViolationCode.CALENDAR_UNKNOWN,
                    f"trading calendar for {instrument.exchange} is not known for "
                    f"{state.as_of.date()}; refusing to trade",
                )
            ]
        if not session.accepts_orders:
            return [
                Violation(
                    ViolationCode.SESSION_CLOSED,
                    f"{instrument.exchange} is closed at {state.as_of}",
                )
            ]
        allowed = window.order_types if window is not None else None
        if allowed is not None and request.order_type not in allowed:
            return [
                Violation(
                    ViolationCode.ORDER_TYPE_NOT_ALLOWED_IN_SESSION,
                    f"{request.order_type.value} orders are not accepted in the "
                    f"{window.name if window else session.value} session",
                )
            ]
        return []

    def _check_order_type(self, request: OrderRequest, rules: ExchangeRules) -> list[Violation]:
        if request.order_type not in rules.order_types:
            return [
                Violation(
                    ViolationCode.ORDER_TYPE_NOT_SUPPORTED,
                    f"{request.order_type.value} is not supported on {request.instrument.exchange}",
                )
            ]
        return []

    def _check_product(self, request: OrderRequest, rules: ExchangeRules) -> list[Violation]:
        allowed = rules.allowed_products.get(request.instrument.asset_class)
        if allowed is not None and request.product not in allowed:
            names = ", ".join(sorted(p.value for p in allowed))
            return [
                Violation(
                    ViolationCode.PRODUCT_NOT_ALLOWED,
                    f"product {request.product.value} is not allowed for "
                    f"{request.instrument.asset_class.value} here (allowed: {names})",
                )
            ]
        return []

    def _check_quantity(self, request: OrderRequest, spec: InstrumentSpec) -> list[Violation]:
        out: list[Violation] = []
        qty = request.quantity
        step = spec.quantity_step
        if qty != qty.to_integral_value() and not spec.allows_fractional:
            out.append(
                Violation(
                    ViolationCode.FRACTIONAL_NOT_ALLOWED,
                    f"{spec.key} does not allow fractional quantities (got {qty})",
                )
            )
        if not is_multiple_of(qty, step):
            out.append(
                Violation(
                    ViolationCode.LOT_SIZE,
                    f"quantity {qty} is not a multiple of the lot/step {step}",
                    "quantity",
                    {"step": str(step), "rounded_down": str(floor_to_multiple(qty, step))},
                )
            )
        if spec.min_quantity is not None and qty < spec.min_quantity:
            out.append(
                Violation(
                    ViolationCode.MIN_QUANTITY,
                    f"quantity {qty} is below the minimum {spec.min_quantity}",
                )
            )
        freeze = self.max_order_quantity(spec)
        if freeze is not None and qty > freeze:
            out.append(
                Violation(
                    ViolationCode.FREEZE_QUANTITY,
                    f"quantity {qty} exceeds the freeze/max order quantity {freeze}; slice it",
                    "quantity",
                    {"freeze_quantity": str(freeze)},
                )
            )
        return out

    def _check_prices(
        self, request: OrderRequest, spec: InstrumentSpec, state: MarketState
    ) -> list[Violation]:
        out = self._check_price_grid(request, spec)
        if request.limit_price is not None and request.order_type in (
            OrderType.LIMIT,
            OrderType.STOP_LIMIT,
        ):
            band = self.price_band(spec, state)
            if band is not None and not band.contains(request.limit_price):
                out.append(
                    Violation(
                        ViolationCode.PRICE_BAND,
                        f"limit price {request.limit_price} is outside the allowed band "
                        f"[{band.lower}, {band.upper}]",
                        "limit_price",
                    )
                )
        return out

    def _check_price_grid(self, request: OrderRequest, spec: InstrumentSpec) -> list[Violation]:
        """Prices positive (unless the instrument allows negatives) and on the tick grid."""
        out: list[Violation] = []
        table = self.tick_table(spec)
        for name, price in (
            ("limit_price", request.limit_price),
            ("stop_price", request.stop_price),
        ):
            if price is None:
                continue
            if price == 0:
                out.append(Violation(ViolationCode.NON_POSITIVE_PRICE, f"{name} is zero", name))
                continue
            if price < 0 and not spec.allows_negative_price:
                out.append(
                    Violation(
                        ViolationCode.NEGATIVE_PRICE_NOT_ALLOWED,
                        f"{name} {price} is negative but {spec.key} does not allow negative prices",
                        name,
                    )
                )
                continue
            if table is None:
                out.append(
                    Violation(
                        ViolationCode.NO_TICK_SIZE,
                        f"no tick size known for {spec.key}; refresh the instrument master",
                        name,
                    )
                )
            elif not table.is_valid(price):
                out.append(
                    Violation(
                        ViolationCode.TICK_SIZE,
                        f"{name} {price} is not a multiple of the tick {table.tick_for(price)}",
                        name,
                        {"tick": str(table.tick_for(price))},
                    )
                )
        return out

    def _check_short(
        self, request: OrderRequest, spec: InstrumentSpec, rules: ExchangeRules
    ) -> list[Violation]:
        if request.side is not Side.SELL or request.reduce_only:
            return []
        instrument = request.instrument
        rule = self.short_sale_rule(instrument.exchange, instrument.asset_class)
        out: list[Violation] = []
        if rule is ShortSaleRule.NOT_ALLOWED:
            out.append(
                Violation(
                    ViolationCode.SHORT_NOT_ALLOWED,
                    f"short selling {instrument.asset_class.value} is not allowed on "
                    f"{instrument.exchange}",
                )
            )
        elif rule is ShortSaleRule.INTRADAY_ONLY and request.product is not ProductType.MIS:
            out.append(
                Violation(
                    ViolationCode.SHORT_NOT_ALLOWED,
                    "only intraday (MIS) short sales are allowed; "
                    "a delivery sell must reduce an existing position",
                )
            )
        if not spec.allows_short:
            out.append(
                Violation(
                    ViolationCode.SHORT_NOT_ALLOWED, f"{spec.key} is not flagged as shortable"
                )
            )
        return out

    def _check_mis(
        self, request: OrderRequest, rules: ExchangeRules, state: MarketState
    ) -> list[Violation]:
        mis: MisRules | None = rules.mis
        if mis is None or request.product is not ProductType.MIS or request.reduce_only:
            return []
        cutoff = self.mis_square_off(request.instrument.exchange, state.broker)
        if cutoff is None:
            return []
        local = state.as_of.astimezone(ZoneInfo(rules.timezone))
        limit = datetime.combine(local.date(), cutoff, tzinfo=local.tzinfo) - timedelta(
            minutes=mis.buffer_minutes
        )
        if local >= limit:
            return [
                Violation(
                    ViolationCode.MIS_CUTOFF,
                    f"intraday entries stop at {limit.time():%H:%M} "
                    f"({mis.buffer_minutes} min before the {cutoff:%H:%M} auto square-off)",
                )
            ]
        return []

    # ------------------------------------------------------------------ normalize / clamp
    def normalize(self, request: OrderRequest, spec: InstrumentSpec) -> OrderRequest:
        updates: dict[str, Decimal] = {}
        step = spec.quantity_step
        quantity = floor_to_multiple(request.quantity, step)  # never round quantity up
        if quantity <= 0 or (spec.min_quantity is not None and quantity < spec.min_quantity):
            raise NormalizationError(
                [
                    Violation(
                        ViolationCode.LOT_SIZE,
                        f"quantity {request.quantity} rounds down to {quantity} with step {step}; "
                        "below the minimum tradable quantity",
                        "quantity",
                    )
                ]
            )
        if quantity != request.quantity:
            updates["quantity"] = quantity
        table = self.tick_table(spec)
        if table is not None:
            for name in ("limit_price", "stop_price"):
                value: Decimal | None = getattr(request, name)
                if value is not None and value > 0:
                    rounded = table.round_for_side(value, request.side)
                    if rounded != value:
                        updates[name] = rounded
        return _copy(request, updates)

    def clamp_price(
        self, price: Decimal, side: Side, spec: InstrumentSpec, state: MarketState
    ) -> Decimal:
        """Pull a limit price inside the price band, only in the safe direction.

        A buyer pays less and a seller asks more; a price on the other side of the band
        (a buy *below* the lower limit) is left alone for validation to refuse.
        """
        band = self.price_band(spec, state)
        if band is None:
            return price
        table = self.tick_table(spec)
        if side is Side.BUY and band.upper is not None and price > band.upper:
            return _floor_tick(table, band.upper) if table else band.upper
        if side is Side.SELL and band.lower is not None and price < band.lower:
            return _ceil_tick(table, band.lower) if table else band.lower
        return price

    def clamp_to_band(
        self, request: OrderRequest, spec: InstrumentSpec, state: MarketState
    ) -> OrderRequest:
        price = request.limit_price
        if price is None:
            return request
        clamped = self.clamp_price(price, request.side, spec, state)
        return request if clamped == price else _copy(request, {"limit_price": clamped})


def _copy(request: OrderRequest, updates: dict[str, Decimal]) -> OrderRequest:
    if not updates:
        return request
    return OrderRequest.model_validate({**request.model_dump(), **updates})


def _floor_tick(table: TickTable, price: Decimal) -> Decimal:
    tick = table.tick_for(price)
    return floor_to_multiple(price, tick)


def _ceil_tick(table: TickTable, price: Decimal) -> Decimal:
    tick = table.tick_for(price)
    return ceil_to_multiple(price, tick)

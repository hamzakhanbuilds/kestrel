"""A fully wired Risk Engine on a clean, approvable baseline.

Each test changes one thing and asserts on the outcome.  Defaults: PAPER mode (no ramp-up), USD
base, AAPL on Nasdaq at 11:00 New York, 100k equity, Balanced limits, seller ceilings at product
maximums.  The baseline BUY 189.35 / stop 180.35 sizes to 55 shares (0.5 % risk = 500 USD / 9).
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

from bot.core.clock import ClockCheck, FixedClock
from bot.core.config import load_config
from bot.core.enums import AssetClass, Mode, OrderType, ProductType, Side
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.journal import Journal
from bot.core.market import Quote
from bot.core.money import Money
from bot.core.orders import AccountSummary, Order, OrderRequest, Position, Signal
from bot.core.ticks import TickTable
from bot.data.events import StaticEventCalendar
from bot.data.freshness import FreshnessGuard
from bot.data.fx import FXRate, FXService
from bot.markets import MarketState, RulePackRegistry
from bot.risk.ceilings import SellerCeilings
from bot.risk.context import (
    AccountSnapshot,
    BookPosition,
    FlattenContext,
    PendingOrder,
    RiskContext,
)
from bot.risk.decision import Decision
from bot.risk.keys import StaticKeyProvider
from bot.risk.limits import RiskLimits, profile_limits
from bot.risk.signing import write_signed_limits
from bot.risk.state import MemoryStateStore, StateStore
from bot.risk.system import RiskSystem
from bot.risk.tokens import MemoryNonceStore

NOW = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)  # Thursday, 11:00 New York
DAY = date(2026, 10, 1)
LIMITS_KEY = b"L" * 32
TOKEN_KEY = b"T" * 32
ADAPTER = "alpaca"


def aapl(**updates: Any) -> InstrumentSpec:
    spec = InstrumentSpec(
        instrument=Instrument(
            symbol="AAPL", exchange="XNAS", asset_class=AssetClass.EQUITY, currency="USD"
        ),
        lot_size=D(1),
        allows_short=True,
    )
    return spec.model_copy(update=updates) if updates else spec


def nse_equity() -> InstrumentSpec:
    return InstrumentSpec(
        instrument=Instrument(
            symbol="RELIANCE", exchange="XNSE", asset_class=AssetClass.EQUITY, currency="INR"
        ),
        lot_size=D(1),
        tick_table=TickTable.flat("0.05"),
        circuit_pct=D(20),
        allows_short=True,
    )


def quote_for(
    spec: InstrumentSpec, last: str = "189.35", at: datetime = NOW, spread: str = "0.01"
) -> Quote:
    px = D(last)
    return Quote(
        instrument_key=spec.key,
        bid=px - D(spread),
        ask=px + D(spread),
        last=px,
        exchange_ts=at - timedelta(seconds=1),
        receive_ts=at - timedelta(seconds=1),
    )


class ScriptedJournal:
    """Decision journal stand-in that can be told to fail (chaos tests)."""

    def __init__(self, inner: Journal) -> None:
        self.inner = inner
        self.fail = False

    def append(self, event: Any) -> Any:
        if self.fail:
            raise OSError("disk full")
        return self.inner.append(event)


@dataclass
class Harness:
    tmp: Path
    registry: RulePackRegistry
    mode: Mode = Mode.PAPER
    limits: RiskLimits = field(default_factory=lambda: profile_limits("balanced"))
    ceilings: SellerCeilings = field(default_factory=SellerCeilings.product_maximums)
    store: StateStore = field(default_factory=MemoryStateStore)
    base: str = "USD"

    def __post_init__(self) -> None:
        self.clock = FixedClock(NOW)
        self.limits_keys = StaticKeyProvider(LIMITS_KEY)
        self.token_keys = StaticKeyProvider(TOKEN_KEY)
        self.limits_path = self.tmp / "risk_limits.yaml"
        write_signed_limits(self.limits, self.limits_path, self.limits_keys, self.ceilings)
        config = load_config(env={}, overrides={"data_dir": str(self.tmp / "data")})
        self.journal = Journal.open(config, self.mode)
        self.decision_journal = ScriptedJournal(self.journal)
        self.nonces = MemoryNonceStore()
        self._counter = 0
        self.system = RiskSystem.create(
            mode=self.mode,
            base_currency=self.base,
            limits_path=self.limits_path,
            ceilings=self.ceilings,
            limits_keys=self.limits_keys,
            token_keys=self.token_keys,
            registry=self.registry,
            journal=self.journal,
            state_store=self.store,
            nonce_store=self.nonces,
            decision_journal=self.decision_journal,
            client_order_id_factory=self._cid,
        )
        self.system.heartbeats.register("feed", max_silence=timedelta(seconds=10))
        self.system.heartbeats.register(
            f"broker:{ADAPTER}", max_silence=timedelta(seconds=10), adapter=ADAPTER
        )
        self.system.heartbeats.register(
            "broker:zerodha", max_silence=timedelta(seconds=10), adapter="zerodha"
        )
        self.beat(NOW)
        self.fx = FXService(self.base, max_age=timedelta(seconds=60), clock=self.clock)
        self.fx.set_rate(FXRate("USD", "INR", D("83.25"), NOW, "test"))
        self.fx.set_rate(FXRate("EUR", "USD", D("1.08"), NOW, "test"))
        self.guard = FreshnessGuard(timedelta(seconds=5))

    def _cid(self, mode: Mode) -> str:
        self._counter += 1
        return f"{mode.id_prefix}{self._counter:026d}"

    @property
    def engine(self) -> Any:
        return self.system.engine

    def beat(self, at: datetime) -> None:
        for name in self.system.heartbeats.components:
            self.system.heartbeats.beat(name, at)

    def at(self, when: datetime) -> None:
        """Move the clock (and keep heartbeats/FX fresh)."""
        self.clock.set(when)
        self.beat(when)
        for base, quote, rate in (("USD", "INR", "83.25"), ("EUR", "USD", "1.08")):
            self.fx.set_rate(FXRate(base, quote, D(rate), when, "test"))

    def rewrite_limits(self, limits: RiskLimits) -> None:
        write_signed_limits(limits, self.limits_path, self.limits_keys, self.ceilings)

    # ------------------------------------------------------------------ builders
    def account(self, equity: str = "100000", **kw: Any) -> AccountSnapshot:
        ccy = kw.pop("currency", "USD")
        summary = AccountSummary(
            account_id="acct",
            broker=kw.pop("adapter", ADAPTER),
            equity=Money.of(equity, ccy),
            cash=Money.of(kw.pop("cash", equity), ccy),
            margin_used=Money.of(kw.pop("margin_used", "0"), ccy),
            margin_available=Money.of(kw.pop("margin_available", equity), ccy),
            unsettled_cash=Money.of(kw["unsettled"], ccy) if "unsettled" in kw else None,
            buying_power=Money.of(kw["buying_power"], ccy) if "buying_power" in kw else None,
            as_of=self.clock.now(),
        )
        return AccountSnapshot(
            adapter=summary.broker,
            summary=summary,
            reconciled=kw.get("reconciled", True),
            snapshot_at=kw.get("snapshot_at", self.clock.now()),
        )

    def signal(self, spec: InstrumentSpec | None = None, **kw: Any) -> Signal:
        spec = spec or aapl()
        base: dict[str, Any] = dict(
            instrument=spec.instrument,
            side=Side.BUY,
            entry_type=OrderType.LIMIT,
            entry_price=D("189.35"),
            stop_price=D("180.35"),
            target_price=D("210"),
            strategy_id="trend",
            strategy_version="1.0",
            reason="test",
            created_at=self.clock.now(),
        )
        base.update(kw)
        return Signal(**base)

    def ctx(self, spec: InstrumentSpec | None = None, **kw: Any) -> RiskContext:
        spec = spec or aapl()
        now = self.clock.now()
        quote = kw.pop("quote", quote_for(spec, at=now))
        base: dict[str, Any] = dict(
            now=now,
            trading_day=kw.pop("trading_day", now.date()),
            mode=self.mode,
            adapter=ADAPTER,
            accounts=(self.account(),),
            spec=spec,
            market=MarketState(as_of=now),
            quote=quote,
            freshness=self.guard.evaluate(quote, now) if quote is not None else None,
            fx=self.fx,
            events=StaticEventCalendar([]),
            product=ProductType.CASH,
            atr=D(3),
            adv=D(50_000_000),
            volatility_percentile=D(50),
            clock_check=ClockCheck(True, D(3), "time", D(500), "ok"),
            clock_checked_at=now,
        )
        base.update(kw)
        return RiskContext(**base)

    def evaluate(self, signal: Signal | None = None, ctx: RiskContext | None = None) -> Decision:
        return self.engine.evaluate(signal or self.signal(), ctx or self.ctx())

    # ------------------------------------------------------------------ book helpers
    def position(self, spec: InstrumentSpec, qty: str, mark: str, **kw: Any) -> BookPosition:
        pos = Position(
            instrument=spec.instrument,
            quantity=D(qty),
            avg_price=D(mark),
            product=kw.pop("product", ProductType.CASH),
            updated_at=self.clock.now(),
        )
        return BookPosition(
            adapter=kw.pop("adapter", ADAPTER), position=pos, spec=spec, mark_price=D(mark), **kw
        )

    def pending(
        self,
        spec: InstrumentSpec,
        side: Side,
        qty: str,
        price: str,
        *,
        reduce_only: bool = False,
        product: ProductType = ProductType.CASH,
    ) -> PendingOrder:
        req = OrderRequest(
            client_order_id=self._cid(self.mode),
            mode=self.mode,
            instrument=spec.instrument,
            side=side,
            order_type=OrderType.LIMIT,
            quantity=D(qty),
            limit_price=D(price),
            product=product,
            reduce_only=reduce_only,
            strategy_id="trend",
            strategy_version="1.0",
            created_at=self.clock.now(),
        )
        order = Order(request=req, created_at=self.clock.now(), updated_at=self.clock.now())
        return PendingOrder(adapter=ADAPTER, order=order, spec=spec)

    def exit_request(
        self,
        spec: InstrumentSpec,
        side: Side,
        qty: str,
        *,
        order_type: OrderType = OrderType.MARKET,
        limit: str | None = None,
        reduce_only: bool = True,
    ) -> OrderRequest:
        return OrderRequest(
            client_order_id=self._cid(self.mode),
            mode=self.mode,
            instrument=spec.instrument,
            side=side,
            order_type=order_type,
            quantity=D(qty),
            limit_price=D(limit) if limit else None,
            reduce_only=reduce_only,
            strategy_id="trend",
            strategy_version="1.0",
            account_id=ADAPTER,
            created_at=self.clock.now(),
        )

    def flatten_ctx(self, spec: InstrumentSpec, qty: str, **kw: Any) -> FlattenContext:
        base: dict[str, Any] = dict(
            now=self.clock.now(),
            mode=self.mode,
            adapter=ADAPTER,
            spec=spec,
            market=MarketState(as_of=self.clock.now()),
            position_quantity=D(qty),
        )
        base.update(kw)
        return FlattenContext(**base)


def replace(obj: Any, **changes: Any) -> Any:
    return dataclasses.replace(obj, **changes)

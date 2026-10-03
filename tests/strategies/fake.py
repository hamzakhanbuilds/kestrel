"""A hand-driven StrategyContext for unit-testing strategy logic without the engine."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from bot.core.decimals import RoundDirection
from bot.core.enums import AssetClass, Timeframe
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar
from bot.core.money import Money
from bot.strategies.base import OPEN_MARKET, MarketView

T0 = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)


def spec_for(symbol: str, *, short: bool = True, exchange: str = "XNAS") -> InstrumentSpec:
    return InstrumentSpec(
        instrument=Instrument(
            symbol=symbol, exchange=exchange, asset_class=AssetClass.EQUITY, currency="USD"
        ),
        lot_size=D(1),
        allows_short=short,
    )


def make_bars(
    key: str,
    closes: Sequence[float | str],
    *,
    timeframe: Timeframe = Timeframe.D1,
    start: datetime = T0,
    spread: str = "0.5",
    step: timedelta | None = None,
) -> list[Bar]:
    """Bars whose close path is given; high/low bracket open and close by ``spread``."""
    step = step or timeframe.duration
    out: list[Bar] = []
    prev = D(str(closes[0]))
    for i, c in enumerate(closes):
        close = D(str(c))
        open_ = prev
        ts = start + step * i
        out.append(
            Bar(
                instrument_key=key,
                timeframe=timeframe,
                open=open_,
                high=max(open_, close) + D(spread),
                low=min(open_, close) - D(spread),
                close=close,
                volume=D(1_000_000),
                exchange_ts=ts,
                receive_ts=ts + step,
            )
        )
        prev = close
    return out


class FakeContext:
    def __init__(
        self,
        series: dict[str, list[Bar]],
        specs: dict[str, InstrumentSpec] | None = None,
        positions: dict[str, D] | None = None,
        stops: dict[str, D] | None = None,
    ) -> None:
        self.series = series
        self._specs = specs or {}
        self.positions = positions or {}
        self.stops = stops or {}
        self.markets: dict[str, MarketView] = {}
        self.upto: dict[str, int] = {k: len(v) for k, v in series.items()}

    @property
    def now(self) -> datetime:
        return max(self.series[k][n - 1].end_ts for k, n in self.upto.items() if n)

    def bars(self, instrument_key: str, n: int | None = None) -> Sequence[Bar]:
        window = self.series[instrument_key][: self.upto[instrument_key]]
        return window if n is None else window[-n:]

    def spec(self, instrument_key: str) -> InstrumentSpec:
        return self._specs.get(instrument_key) or spec_for(
            instrument_key.rsplit(":", maxsplit=1)[-1]
        )

    def position(self, instrument_key: str) -> D:
        return self.positions.get(instrument_key, D(0))

    def market(self, instrument_key: str) -> MarketView:
        return self.markets.get(instrument_key, OPEN_MARKET)

    def open_stop(self, instrument_key: str) -> D | None:
        return self.stops.get(instrument_key)

    def equity(self) -> Money:
        return Money(amount=D(100_000), currency="USD")

    def round_price(self, instrument_key: str, price: D, direction: RoundDirection) -> D:
        rounding = "ROUND_FLOOR" if direction is RoundDirection.DOWN else "ROUND_CEILING"
        return price.quantize(D("0.01"), rounding=rounding)

    def at(self, n: int, key: str | None = None) -> FakeContext:
        """Reveal only the first ``n`` bars (of every series, or just ``key``)."""
        for k in self.series:
            if key is None or k == key:
                self.upto[k] = n
        return self

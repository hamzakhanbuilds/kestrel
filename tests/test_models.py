"""Core domain models: validation, UTC-only timestamps (bug #5), mode-namespaced IDs (bug #28)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from bot.core.enums import AssetClass, Mode, OrderStatus, OrderType, Side, Timeframe
from bot.core.ids import mode_from_client_order_id, new_client_order_id, new_ulid
from bot.core.instruments import Instrument, InstrumentSpec, is_valid_isin
from bot.core.market import Bar, Quote
from bot.core.money import Money
from bot.core.orders import AccountSummary, Fill, Order, OrderRequest, Position, Signal
from bot.core.types import require_utc
from tests import samples

T0 = datetime(2026, 10, 1, 4, 30, tzinfo=UTC)
AAPL = Instrument(symbol="AAPL", exchange="XNAS", asset_class=AssetClass.EQUITY, currency="USD")


def signal(**kw: object) -> Signal:
    base: dict[str, object] = dict(
        instrument=AAPL, side=Side.BUY, entry_type=OrderType.LIMIT, entry_price=D("100"),
        stop_price=D("95"), target_price=D("110"), strategy_id="s", strategy_version="1",
        reason="test", created_at=T0,
    )  # fmt: skip
    base.update(kw)
    return Signal(**base)  # type: ignore[arg-type]


class TestTimestamps:
    def test_naive_datetime_rejected(self) -> None:
        with pytest.raises(ValueError):
            require_utc(datetime(2026, 1, 1))  # noqa: DTZ001
        with pytest.raises(ValidationError):
            Quote(instrument_key="X:Y", last=D(1), exchange_ts=datetime(2026, 1, 1), receive_ts=T0)  # noqa: DTZ001

    def test_offsets_normalised_to_utc(self) -> None:
        ist = timezone(timedelta(hours=5, minutes=30))
        quote = Quote(
            instrument_key="XNSE:X", last=D(1),
            exchange_ts=datetime(2026, 10, 1, 10, 0, tzinfo=ist), receive_ts=T0,
        )  # fmt: skip
        assert quote.exchange_ts == datetime(2026, 10, 1, 4, 30, tzinfo=UTC)
        assert quote.exchange_ts.utcoffset() == timedelta(0)


class TestSignal:
    def test_stop_is_required(self) -> None:
        with pytest.raises(ValidationError):
            Signal(  # type: ignore[call-arg]
                instrument=AAPL, side=Side.BUY, strategy_id="s", strategy_version="1",
                reason="x", created_at=T0,
            )  # fmt: skip

    def test_valid_long_and_short(self) -> None:
        assert signal().stop_price == D("95")
        short = signal(
            side=Side.SELL, entry_price=D("100"), stop_price=D("105"), target_price=D("90")
        )
        assert short.side is Side.SELL

    @pytest.mark.parametrize(
        "kw",
        [
            {"stop_price": D("101")},  # long stop above entry
            {"stop_price": D("100")},  # stop at entry
            {"target_price": D("99")},  # long target below entry
            {"side": Side.SELL},  # short with long-style prices
            {"entry_price": None},  # LIMIT without price
            {"confidence": D("1.5")},
            {"strategy_id": " "},
            {"entry_type": OrderType.STOP},
        ],
    )
    def test_inconsistent_signals_rejected(self, kw: dict[str, object]) -> None:
        with pytest.raises(ValidationError):
            signal(**kw)


class TestOrderRequest:
    def test_prefix_must_match_mode(self) -> None:
        with pytest.raises(ValidationError, match="namespace"):
            OrderRequest(
                client_order_id=new_client_order_id(Mode.PAPER), mode=Mode.LIVE, instrument=AAPL,
                side=Side.BUY, order_type=OrderType.MARKET, quantity=D(1),
                strategy_id="s", strategy_version="1", created_at=T0,
            )  # fmt: skip

    @pytest.mark.parametrize(
        ("order_type", "kw"),
        [
            (OrderType.LIMIT, {}),
            (OrderType.STOP, {}),
            (OrderType.STOP_LIMIT, {"limit_price": D(1)}),
            (OrderType.MARKET, {"limit_price": D(1)}),
            (OrderType.TRAILING_STOP, {}),
            (OrderType.LIMIT, {"limit_price": D(1), "stop_price": D(1)}),
        ],
    )
    def test_price_fields_must_match_type(self, order_type: OrderType, kw: dict[str, D]) -> None:
        with pytest.raises(ValidationError):
            OrderRequest(
                client_order_id=new_client_order_id(Mode.LIVE), mode=Mode.LIVE, instrument=AAPL,
                side=Side.BUY, order_type=order_type, quantity=D(1),
                strategy_id="s", strategy_version="1", created_at=T0, **kw,
            )  # fmt: skip

    @pytest.mark.parametrize("qty", ["0", "-1"])
    def test_quantity_must_be_positive(self, qty: str) -> None:
        with pytest.raises(ValidationError):
            samples.order(samples.nasdaq_equity(), quantity=qty)

    def test_float_price_rejected(self) -> None:
        with pytest.raises(ValidationError):
            OrderRequest(
                client_order_id=new_client_order_id(Mode.LIVE), mode=Mode.LIVE, instrument=AAPL,
                side=Side.BUY, order_type=OrderType.LIMIT, quantity=D(1), limit_price=189.35,  # type: ignore[arg-type]
                strategy_id="s", strategy_version="1", created_at=T0,
            )  # fmt: skip


class TestIds:
    def test_namespaces(self) -> None:
        for mode, prefix in [
            (Mode.LIVE, "L-"),
            (Mode.PAPER, "P-"),
            (Mode.BACKTEST, "B-"),
            (Mode.SHADOW, "S-"),
        ]:
            cid = new_client_order_id(mode)
            assert cid.startswith(prefix)
            assert len(cid) == 28
            assert mode_from_client_order_id(cid) is mode

    def test_unique_and_time_sortable(self) -> None:
        ids = [new_ulid(timestamp_ms=1_000 + i) for i in range(50)]
        assert ids == sorted(ids)
        assert len({new_client_order_id(Mode.LIVE) for _ in range(1000)}) == 1000

    def test_live_is_default_mode(self) -> None:
        assert Mode.default() is Mode.LIVE
        assert Mode.LIVE.uses_real_capital and not Mode.PAPER.uses_real_capital
        assert not Mode.SHADOW.may_send_orders


class TestInstrument:
    def test_derivative_fields_enforced(self) -> None:
        with pytest.raises(ValidationError):
            Instrument(symbol="X", exchange="XNSE", asset_class=AssetClass.OPTION, currency="INR")
        with pytest.raises(ValidationError):
            Instrument(
                symbol="X", exchange="XNSE", asset_class=AssetClass.EQUITY, currency="INR",
                expiry=date(2026, 1, 1),
            )  # fmt: skip

    def test_key(self) -> None:
        assert samples.nse_equity().key == "XNSE:RELIANCE"

    def test_isin_luhn(self) -> None:
        assert is_valid_isin("INE002A01018")
        assert is_valid_isin("US4592001014")
        assert not is_valid_isin("INE002A01019")
        with pytest.raises(ValidationError):
            InstrumentSpec(instrument=AAPL, isin="INE002A01019")

    def test_notional_handles_multiplier_and_pence(self) -> None:
        es = samples.cme_es()
        assert es.notional(D("5000"), D(2)) == Money.of(500_000, "USD")
        lse = InstrumentSpec(
            instrument=Instrument(symbol="VOD", exchange="XLON", asset_class=AssetClass.EQUITY, currency="GBP"),
            price_divisor=D(100),
        )  # fmt: skip
        assert lse.notional(D("72.5"), D(1000)) == Money.of(
            725, "GBP"
        )  # 72.5 pence x 1000 = GBP 725

    def test_freeze_below_lot_rejected(self) -> None:
        with pytest.raises(ValidationError):
            InstrumentSpec(instrument=AAPL, lot_size=D(100), freeze_quantity=D(50))


class TestMarketData:
    def test_quote_needs_a_price(self) -> None:
        with pytest.raises(ValidationError):
            Quote(instrument_key="X:Y", exchange_ts=T0, receive_ts=T0)

    def test_quote_helpers(self) -> None:
        q = Quote(instrument_key="X:Y", bid=D("10"), ask=D("10.2"), exchange_ts=T0, receive_ts=T0)
        assert q.mid == D("10.1") and not q.is_crossed and q.reference_price == D("10.1")

    def test_bar_ohlc_and_end_ts(self) -> None:
        bar = Bar(
            instrument_key="X:Y", timeframe=Timeframe.M5, open=D(10), high=D(12), low=D(9),
            close=D(11), volume=D(100), exchange_ts=T0, receive_ts=T0,
        )  # fmt: skip
        assert bar.end_ts == T0 + timedelta(minutes=5)
        with pytest.raises(ValidationError):
            Bar(
                instrument_key="X:Y", timeframe=Timeframe.M5, open=D(10), high=D(9), low=D(9),
                close=D(9), exchange_ts=T0, receive_ts=T0,
            )  # fmt: skip

    def test_negative_prices_allowed_in_data_containers(self) -> None:
        # Some futures trade below zero; acceptance for *orders* is a market-rules decision (#23).
        q = Quote(instrument_key="XNYM:CL", last=D("-37.63"), exchange_ts=T0, receive_ts=T0)
        assert q.last == D("-37.63")


class TestOrderState:
    def make(self, **kw: object) -> Order:
        req = samples.order(samples.nasdaq_equity(), quantity="10", limit_price="100")
        return Order(request=req, created_at=T0, updated_at=T0, **kw)  # type: ignore[arg-type]

    def test_defaults_to_pending_risk(self) -> None:
        assert self.make().status is OrderStatus.PENDING_RISK

    def test_fill_consistency(self) -> None:
        with pytest.raises(ValidationError):
            self.make(status=OrderStatus.FILLED, filled_quantity=D(5), avg_fill_price=D(100))
        with pytest.raises(ValidationError):
            self.make(filled_quantity=D(11), avg_fill_price=D(100))
        with pytest.raises(ValidationError):
            self.make(filled_quantity=D(5))  # no avg price
        with pytest.raises(ValidationError):
            self.make(
                status=OrderStatus.PARTIALLY_FILLED, filled_quantity=D(10), avg_fill_price=D(1)
            )

    def test_with_update_revalidates(self) -> None:
        order = self.make()
        done = order.with_update(
            status=OrderStatus.FILLED, filled_quantity=D(10), avg_fill_price=D(100)
        )
        assert done.remaining_quantity == 0 and done.status.is_terminal
        with pytest.raises(ValidationError):
            order.with_update(status=OrderStatus.FILLED)

    def test_status_helpers(self) -> None:
        assert OrderStatus.UNKNOWN.is_working and not OrderStatus.UNKNOWN.is_terminal
        assert OrderStatus.FILLED.is_terminal and not OrderStatus.FILLED.is_working


class TestFillPositionAccount:
    def test_fill_needs_order_reference(self) -> None:
        with pytest.raises(ValidationError):
            Fill(fill_id="1", broker="b", instrument_key="X:Y", side=Side.BUY, quantity=D(1),
                 price=D(1), exchange_ts=T0, receive_ts=T0)  # fmt: skip

    def test_position_pnl_currency_must_match_instrument(self) -> None:
        with pytest.raises(ValidationError):
            Position(instrument=AAPL, quantity=D(1), avg_price=D(1),
                     unrealized_pnl=Money.of(1, "INR"), updated_at=T0)  # fmt: skip
        pos = Position(instrument=AAPL, quantity=D(-5), avg_price=D(1), updated_at=T0)
        assert pos.side is Side.SELL and not pos.is_flat

    def test_account_single_currency(self) -> None:
        kw = dict(account_id="a", broker="b", as_of=T0)
        ok = AccountSummary(equity=Money.of(100, "INR"), cash=Money.of(50, "INR"),
                            margin_used=Money.of(0, "INR"), margin_available=Money.of(50, "INR"), **kw)  # type: ignore[arg-type]  # fmt: skip
        assert ok.currency == "INR"
        with pytest.raises(ValidationError):
            AccountSummary(equity=Money.of(100, "INR"), cash=Money.of(50, "USD"),
                           margin_used=Money.of(0, "INR"), margin_available=Money.of(50, "INR"), **kw)  # type: ignore[arg-type]  # fmt: skip

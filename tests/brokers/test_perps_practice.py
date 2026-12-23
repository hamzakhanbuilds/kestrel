"""Practice crypto futures: live public prices, pretend money, through the AI desk and the Risk Engine."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import ccxt.async_support
import pytest

from bot.brokers.base import AdapterError
from bot.brokers.perps import PerpPracticeBroker
from bot.brokers.registry import default_registry
from bot.core.clock import ClockCheck, FixedClock
from bot.core.enums import Mode, OrderType, Side, TimeInForce
from bot.core.ids import new_client_order_id
from bot.core.orders import OrderRequest
from bot.interfaces.auth import MemoryTotpSecrets
from bot.interfaces.hamza import STRATEGY_ID
from bot.risk.keys import StaticKeyProvider
from bot.runtime.app import build_app
from tests.ai.fakes import FakeLlm
from tests.runtime.test_feeds_app import paper_config

NOW = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)
BTC = "CRYPTO:BTC/USDT-PERP"


class FakeFutures:
    """The public calls of a CCXT futures exchange."""

    precisionMode = 4  # TICK_SIZE  # noqa: N815
    has = {"fetchBidsAsks": True}

    def __init__(self) -> None:
        self.price = 100_000
        self.rate = "0.0001"
        self.funding_at = NOW + timedelta(hours=1)
        market = {
            "symbol": "BTC/USDT:USDT", "base": "BTC", "quote": "USDT", "settle": "USDT",
            "swap": True, "linear": True, "active": True, "contractSize": "1",
            "precision": {"price": "0.1", "amount": "0.001"}, "limits": {"amount": {"min": "0.001"}},
        }  # fmt: skip
        spot = {**market, "symbol": "BTC/USDT", "swap": False, "linear": False}
        self.markets = {"BTC/USDT:USDT": market, "BTC/USDT": spot}

    async def load_markets(self) -> None: ...

    async def close(self) -> None: ...

    async def fetch_ohlcv(self, symbol: str, tf: str, since: int, limit: int) -> list[list[Any]]:
        step = 3_600_000
        first = (since // step + 1) * step
        rows = []
        for i, ts in enumerate(range(first, first + limit * step, step)):
            if ts >= int(NOW.timestamp() * 1000):
                break
            mid = self.price + (i % 3) * 200
            rows.append([ts, mid, mid + 500, mid - 500, mid, "5000"])
        return rows

    async def fetch_tickers(self, symbols: list[str]) -> dict[str, Any]:
        return {
            s: {"last": str(self.price), "timestamp": int(NOW.timestamp() * 1000)} for s in symbols
        }

    async def fetch_bids_asks(self, symbols: list[str]) -> dict[str, Any]:
        return {s: {"bid": str(self.price - 1), "ask": str(self.price + 1)} for s in symbols}

    async def fetch_funding_rate(self, symbol: str) -> dict[str, Any]:
        return {
            "fundingRate": self.rate,
            "fundingTimestamp": int(self.funding_at.timestamp() * 1000),
        }


async def make(path: Path | str = "") -> tuple[PerpPracticeBroker, FakeFutures, FixedClock]:
    fake, clock = FakeFutures(), FixedClock(NOW)
    broker = PerpPracticeBroker(
        exchange=fake, clock=clock, state_file=str(path), poll_seconds=0.001, slippage=D(0)
    )
    await broker.connect()
    return broker, fake, clock


async def tick(broker: PerpPracticeBroker) -> None:
    for quote in await broker._quotes_for([BTC]):
        broker.set_quote(quote)


def order(broker: PerpPracticeBroker, side: Side, otype: OrderType, **over: Any) -> OrderRequest:
    base: dict[str, Any] = {
        "client_order_id": new_client_order_id(Mode.PAPER), "mode": Mode.PAPER,
        "instrument": broker.specs[BTC].instrument, "side": side, "order_type": otype,
        "quantity": D("0.01"), "time_in_force": TimeInForce.GTC,
        "strategy_id": "t", "strategy_version": "1", "created_at": NOW,
    }  # fmt: skip
    return OrderRequest(**{**base, **over})


async def test_only_usdt_perpetuals_are_offered() -> None:
    broker, _, _ = await make()
    assert list(broker.specs) == [BTC] and broker.specs[BTC].allows_short


async def test_a_short_pays_fees_and_is_paid_positive_funding() -> None:
    broker, fake, clock = await make()
    await tick(broker)
    await broker.place_order(order(broker, Side.SELL, OrderType.MARKET))
    sold = D("0.01") * 99_999
    fee = sold * broker.fee_rate
    assert broker.cash == D(10_000) + sold - fee
    assert (await broker.positions())[0].quantity == D("-0.01")
    await broker._apply_funding()  # learns when the next payment is
    clock.set(fake.funding_at)
    await broker._apply_funding()
    assert broker.cash == D(10_000) + sold - fee + D("0.01") * 100_000 * D("0.0001")


async def test_a_restart_keeps_the_position_and_its_stop(tmp_path: Path) -> None:
    path = tmp_path / "practice.json"
    broker, fake, _ = await make(path)
    await tick(broker)
    await broker.place_order(order(broker, Side.BUY, OrderType.MARKET))
    stop = order(broker, Side.SELL, OrderType.STOP, stop_price=D(95_000))
    await broker.place_order(stop)

    again, fake2, _ = await make(path)
    assert again.cash == broker.cash and (await again.positions())[0].quantity == D("0.01")
    assert len(await again.executions_since(NOW)) == 1
    fake2.price = 94_000
    await tick(again)
    assert not await again.positions()
    with pytest.raises(AdapterError, match="duplicate"):
        await again.place_order(stop)


def test_a_damaged_account_file_stops_the_start(tmp_path: Path) -> None:
    (tmp_path / "practice.json").write_text("{")
    with pytest.raises(AdapterError, match="cannot read"):
        PerpPracticeBroker(state_file=str(tmp_path / "practice.json"))


def test_it_cannot_be_used_with_real_money() -> None:
    with pytest.raises(AdapterError, match="LIVE"):
        default_registry().create_for_mode("perps_practice", Mode.LIVE)


@pytest.mark.parametrize(
    ("side", "stop", "target"), [("buy", 96_000, 108_000), ("sell", 104_000, 92_000)]
)
async def test_the_ai_desk_trades_it_through_the_risk_engine(
    tmp_path: Path,
    registry: Any,
    monkeypatch: pytest.MonkeyPatch,
    side: str,
    stop: int,
    target: int,
) -> None:
    fake = FakeFutures()
    monkeypatch.setattr(ccxt.async_support, "binanceusdm", lambda options: fake)
    idea = json.dumps(
        {"action": "propose", "reason": "test", "side": side,
         "entry": 100_002 if side == "buy" else 99_998, "stop": stop, "target": target}
    )  # fmt: skip
    config = paper_config(
        tmp_path,
        brokers=[{"name": "futures-practice", "adapter": "perps_practice", "instruments": [BTC]}],
        ai={"enabled": True, "hamza": {"instruments": [BTC], "account": "futures-practice"}},
    )

    def build() -> Any:
        built = build_app(
            config, clock=FixedClock(NOW), rule_registry=registry, llm_client=FakeLlm(idea),
            limits_keys=StaticKeyProvider(b"L" * 32), token_keys=StaticKeyProvider(b"T" * 32),
            totp_secrets=MemoryTotpSecrets(), ntp=lambda servers, drift: ClockCheck(True, D(2), "t", D(500), "ok"),
        )  # fmt: skip
        built.warmup_seconds, built.bar_poll_seconds = 3.0, 0.05
        return built

    app = build()
    result = await app.start()
    try:
        assert result.trading and result.recovery_ready, result
        app.plane.hamza.on(by="owner", source="dashboard")
        await app.plane.hamza.tick()
        for _ in range(100):
            await asyncio.sleep(0.05)
            if app.plane.positions() and app.plane.positions()[0].stop_price is not None:
                break
        assert app.plane.positions(), [e["text"] for e in app.plane.hamza.state()["feed"]]
        held = app.plane.positions()[0]
        assert held.stop_price == stop
        value = abs(held.quantity) * 100_000
        assert 0 < value <= 10_000  # never more than the practice account holds
    finally:
        await app.stop()
    saved = json.loads((tmp_path / "data" / "practice-futures-practice.json").read_text())
    assert saved["positions"][BTC][0].startswith("-") == (side == "sell")

    again = build()  # a restart finds the position and its stop, and the stop still closes it
    result = await again.start()
    try:
        assert result.trading and result.recovery_ready, result
        assert again.plane.positions()[0].stop_price == stop
        fake.price = stop - 100 if side == "buy" else stop + 100
        for _ in range(200):
            await asyncio.sleep(0.05)
            if not again.plane.positions() and again.plane.journal.trades(strategy_id=STRATEGY_ID):
                break
        assert not again.plane.positions()
        closed = again.plane.journal.trades(strategy_id=STRATEGY_ID)
        assert len(closed) == 1 and closed[0].costs.amount > 0  # the fees are in the record
        assert (closed[0].exit_price < closed[0].actual_entry_price) == (side == "buy")
    finally:
        await again.stop()

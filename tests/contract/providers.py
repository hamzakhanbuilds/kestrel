"""Providers of contract environments.  Real brokers are added next to their adapters and are
skipped (never failed) when their paper/sandbox credentials are not in the environment."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from bot.brokers.paper import PaperBroker
from bot.core.clock import FixedClock
from bot.core.enums import AssetClass, Mode, ProductType, Timeframe
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar, Quote
from bot.core.ticks import TickTable
from tests.contract.env import ContractEnv

Provider = Callable[[], Awaitable[ContractEnv]]


def require_env(*names: str) -> dict[str, str]:
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        pytest.skip(f"no paper/sandbox credentials in the environment ({', '.join(missing)})")
    return {n: os.environ[n] for n in names}


async def paper_provider() -> ContractEnv:
    now = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)
    spec = InstrumentSpec(
        instrument=Instrument(
            symbol="AAPL", exchange="XNAS", asset_class=AssetClass.EQUITY, currency="USD"
        ),
        tick_table=TickTable.flat("0.01"),
        allows_short=True,
    )
    broker = PaperBroker(clock=FixedClock(now), specs={spec.key: spec})

    def quote(last: str) -> Quote:
        px = D(last)
        return Quote(
            instrument_key=spec.key,
            bid=px - D("0.01"),
            ask=px + D("0.01"),
            last=px,
            exchange_ts=now,
            receive_ts=now,
        )

    async def prepare() -> None:
        broker.set_quote(quote("189.35"))
        broker.history_bars[spec.key] = [  # recorded daily bars for the history contract test
            Bar(
                instrument_key=spec.key,
                timeframe=Timeframe.D1,
                open=D("188") + i,
                high=D("191") + i,
                low=D("187") + i,
                close=D("189") + i,
                volume=D(1000),
                exchange_ts=now - timedelta(days=10 - i),
                receive_ts=now,
            )
            for i in range(5)
        ]

    async def force_disconnect() -> None:
        await broker.disconnect()

    return ContractEnv(
        now=now,
        name="paper",
        adapter=broker,
        spec=spec,
        reference_price=D("189.35"),
        quantity=D(10),
        mode=Mode.PAPER,
        prepare=prepare,
        force_disconnect=force_disconnect,
    )


async def zerodha_fake_provider() -> ContractEnv:
    """Kite adapter against a stateful fake of the documented REST API.

    Zerodha has no sandbox or paper environment, so the real API is deliberately *not* contract
    tested with live orders; the internal PaperBroker is Zerodha's PAPER mode.
    """
    from bot.brokers.ratelimit import RateLimiter, RateSpec
    from bot.brokers.zerodha import KiteAdapter
    from bot.core.enums import ProductType
    from bot.core.secrets import Secret
    from tests.brokers.fakes.kite import ACCESS_TOKEN, API_KEY, FakeKite

    fake = FakeKite()
    now = datetime(2026, 10, 1, 4, 30, tzinfo=UTC)  # 10:00 IST
    fast = RateLimiter({"default": RateSpec(D(10_000), 10_000)})
    adapter = KiteAdapter(
        API_KEY,
        access_token=Secret(ACCESS_TOKEN),
        token_issued_at=now,
        transport=fake.transport,
        clock=FixedClock(now),
        limiter=fast,
        poll_interval=__import__("datetime").timedelta(milliseconds=1),
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "XNSE:RELIANCE")

    async def force_disconnect() -> None:
        await adapter.disconnect()

    return ContractEnv(
        now=now,
        name="zerodha(fake)",
        adapter=adapter,
        spec=spec,
        reference_price=D("2500.00"),
        quantity=D(10),
        mode=Mode.PAPER,
        product=ProductType.CNC,
        force_disconnect=force_disconnect,
    )


async def alpaca_fake_provider() -> ContractEnv:
    from bot.brokers.alpaca import AlpacaAdapter
    from bot.brokers.ratelimit import RateLimiter, RateSpec
    from bot.core.secrets import Secret
    from tests.brokers.fakes.alpaca import KEY_ID, SECRET, FakeAlpaca

    fake = FakeAlpaca()
    now = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)
    adapter = AlpacaAdapter(
        KEY_ID,
        Secret(SECRET),
        paper=True,
        transport=fake.transport,
        clock=FixedClock(now),
        limiter=RateLimiter({"default": RateSpec(D(10_000), 10_000)}),
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "XNAS:AAPL")

    async def force_disconnect() -> None:
        await adapter.disconnect()

    return ContractEnv(
        now=now,
        name="alpaca(fake)",
        adapter=adapter,
        spec=spec,
        reference_price=D("189.35"),
        quantity=D(10),
        mode=Mode.PAPER,
        force_disconnect=force_disconnect,
    )


async def alpaca_paper_provider() -> ContractEnv:
    """The real Alpaca PAPER account: runs only when its credentials are in the environment."""
    from bot.brokers.alpaca import AlpacaAdapter
    from bot.core.secrets import Secret

    creds = require_env("ALPACA_PAPER_KEY_ID", "ALPACA_PAPER_SECRET_KEY")
    adapter = AlpacaAdapter(
        creds["ALPACA_PAPER_KEY_ID"], Secret(creds["ALPACA_PAPER_SECRET_KEY"]), paper=True
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "XNAS:AAPL")
    snap = await adapter._data.request(
        "GET", "/v2/stocks/snapshots", params={"symbols": "AAPL", "feed": "iex"}
    )  # noqa: SLF001
    price = D(str(snap["AAPL"]["latestTrade"]["p"]))
    return ContractEnv(
        name="alpaca(paper)",
        adapter=adapter,
        spec=spec,
        reference_price=price,
        quantity=D(1),
        mode=Mode.PAPER,
        can_force_fill=await adapter.is_market_open(),
        force_disconnect=adapter.disconnect,
    )


async def ibkr_fake_provider() -> ContractEnv:
    from bot.brokers.ibkr import IbkrAdapter
    from tests.brokers.fakes.ib import FakeIB

    ib = FakeIB()
    inst = Instrument(symbol="AAPL", exchange="XNAS", asset_class=AssetClass.EQUITY, currency="USD")
    adapter = IbkrAdapter(
        ib=ib, clock=FixedClock(datetime(2026, 10, 1, 15, 0, tzinfo=UTC)), universe=[inst]
    )
    await adapter.connect()
    spec = (await adapter.instrument_master())[0]

    async def force_disconnect() -> None:
        ib.disconnect()

    # the fake fills marketable orders at 189.35, so quote around it
    return ContractEnv(
        name="ibkr(fake)",
        adapter=adapter,
        spec=spec,
        reference_price=D("189.35"),
        quantity=D(10),
        mode=Mode.PAPER,
        force_disconnect=force_disconnect,
    )


async def ibkr_paper_provider() -> ContractEnv:
    """A real IB Gateway/TWS **paper** session on localhost (IBKR_PAPER_PORT, default off)."""
    from bot.brokers.ibkr import IbkrAdapter

    creds = require_env("IBKR_PAPER_PORT")
    inst = Instrument(symbol="AAPL", exchange="XNAS", asset_class=AssetClass.EQUITY, currency="USD")
    adapter = IbkrAdapter(
        port=int(creds["IBKR_PAPER_PORT"]), paper=True, client_id=77, universe=[inst]
    )
    await adapter.connect()
    spec = (await adapter.instrument_master())[0]
    end = datetime.now(UTC)
    from bot.core.enums import Timeframe

    bars = await adapter.history(
        inst, Timeframe.D1, end - __import__("datetime").timedelta(days=10), end
    )
    return ContractEnv(
        name="ibkr(paper)",
        adapter=adapter,
        spec=spec,
        reference_price=bars[-1].close,
        quantity=D(1),
        mode=Mode.PAPER,
        can_force_fill=False,
        force_disconnect=adapter.disconnect,
    )


async def ccxt_fake_provider() -> ContractEnv:
    from bot.brokers.ccxt import CcxtAdapter
    from tests.brokers.fakes.ccxt import FakeCcxtExchange

    fake = FakeCcxtExchange()
    now = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)
    adapter = CcxtAdapter(
        "fakex",
        exchange=fake,
        paper=True,
        clock=FixedClock(now),
        symbols=["BTC/USDT"],
        poll_seconds=0.001,
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "CRYPTO:BTC/USDT")

    async def force_disconnect() -> None:
        await adapter.disconnect()

    return ContractEnv(
        now=now,
        name="ccxt(fake)",
        adapter=adapter,
        spec=spec,
        reference_price=D("60000.50"),
        quantity=D("0.01"),
        mode=Mode.PAPER,
        force_disconnect=force_disconnect,
    )


async def ccxt_binance_testnet_provider() -> ContractEnv:
    """Binance spot testnet through CCXT: runs only when its testnet credentials are present."""
    from bot.brokers.ccxt import CcxtAdapter
    from bot.core.secrets import Secret

    creds = require_env("BINANCE_TESTNET_KEY", "BINANCE_TESTNET_SECRET")
    adapter = CcxtAdapter(
        "binance",
        api_key=creds["BINANCE_TESTNET_KEY"],
        secret=Secret(creds["BINANCE_TESTNET_SECRET"]),
        paper=True,
        symbols=["BTC/USDT"],
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "CRYPTO:BTC/USDT")
    ticker = await adapter._call("fetch_ticker", "BTC/USDT")  # noqa: SLF001
    price = D(str(ticker["last"]))
    return ContractEnv(
        name="ccxt(binance-testnet)",
        adapter=adapter,
        spec=spec,
        reference_price=price,
        quantity=spec.min_quantity or D("0.001"),
        mode=Mode.PAPER,
        force_disconnect=adapter.disconnect,
    )


async def oanda_fake_provider() -> ContractEnv:
    from bot.brokers.oanda import OandaAdapter
    from bot.brokers.ratelimit import RateLimiter, RateSpec
    from bot.core.secrets import Secret
    from tests.brokers.fakes.oanda import ACCOUNT, TOKEN, FakeOanda

    fake = FakeOanda()
    now = datetime(2026, 10, 1, 22, 0, tzinfo=UTC)
    adapter = OandaAdapter(
        ACCOUNT,
        Secret(TOKEN),
        paper=True,
        transport=fake.transport,
        clock=FixedClock(now),
        limiter=RateLimiter({"default": RateSpec(D(10_000), 10_000)}),
        poll_seconds=0.001,
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "FOREX:EUR/USD")

    async def force_disconnect() -> None:
        await adapter.disconnect()

    return ContractEnv(
        now=now,
        name="oanda(fake)",
        adapter=adapter,
        spec=spec,
        reference_price=D("1.08505"),
        quantity=D(1000),
        mode=Mode.PAPER,
        force_disconnect=force_disconnect,
    )


async def oanda_practice_provider() -> ContractEnv:
    """The real OANDA practice account: runs only when its credentials are in the environment."""
    from bot.brokers.oanda import OandaAdapter
    from bot.core.secrets import Secret

    creds = require_env("OANDA_PRACTICE_ACCOUNT", "OANDA_PRACTICE_TOKEN")
    adapter = OandaAdapter(
        creds["OANDA_PRACTICE_ACCOUNT"], Secret(creds["OANDA_PRACTICE_TOKEN"]), paper=True
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "FOREX:EUR/USD")
    quote = await anext(adapter.stream_quotes([spec.instrument]))
    assert quote.bid is not None
    return ContractEnv(
        name="oanda(practice)",
        adapter=adapter,
        spec=spec,
        reference_price=quote.bid,
        quantity=D(1),
        mode=Mode.PAPER,
        can_force_fill=False,
        force_disconnect=adapter.disconnect,
    )


async def tradier_fake_provider() -> ContractEnv:
    from bot.brokers.ratelimit import RateLimiter, RateSpec
    from bot.brokers.tradier import TradierAdapter
    from bot.core.secrets import Secret
    from tests.brokers.fakes.tradier import ACCOUNT, TOKEN, FakeTradier

    fake = FakeTradier()
    now = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)
    adapter = TradierAdapter(
        ACCOUNT,
        Secret(TOKEN),
        symbols=["AAPL", "SPY"],
        paper=True,
        transport=fake.transport,
        clock=FixedClock(now),
        poll_seconds=0.001,
        limiter=RateLimiter(
            {"default": RateSpec(D(10_000), 10_000), "orders": RateSpec(D(10_000), 10_000)}
        ),
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "XNAS:AAPL")

    async def force_disconnect() -> None:
        await adapter.disconnect()

    return ContractEnv(
        now=now,
        name="tradier(fake)",
        adapter=adapter,
        spec=spec,
        reference_price=D("189.32"),
        quantity=D(10),
        mode=Mode.PAPER,
        force_disconnect=force_disconnect,
    )


async def tradier_sandbox_provider() -> ContractEnv:
    """The real Tradier sandbox: runs only when its credentials are in the environment."""
    from bot.brokers.tradier import TradierAdapter
    from bot.core.secrets import Secret

    creds = require_env("TRADIER_SANDBOX_ACCOUNT", "TRADIER_SANDBOX_TOKEN")
    adapter = TradierAdapter(
        creds["TRADIER_SANDBOX_ACCOUNT"],
        Secret(creds["TRADIER_SANDBOX_TOKEN"]),
        symbols=["AAPL"],
        paper=True,
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "XNAS:AAPL")
    quote = await anext(adapter.stream_quotes([spec.instrument]))
    return ContractEnv(
        name="tradier(sandbox)",
        adapter=adapter,
        spec=spec,
        reference_price=quote.last or D("190"),
        quantity=D(1),
        mode=Mode.PAPER,
        can_force_fill=False,
        force_disconnect=adapter.disconnect,
    )


async def upstox_fake_provider() -> ContractEnv:
    from bot.brokers.ratelimit import RateLimiter, RateSpec
    from bot.brokers.upstox import UpstoxAdapter
    from bot.core.secrets import Secret
    from tests.brokers.fakes.upstox import TOKEN, FakeUpstox

    fake = FakeUpstox()
    now = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)  # 19:30 IST
    adapter = UpstoxAdapter(
        Secret(TOKEN),
        token_issued_at=now - timedelta(hours=1),
        transport=fake.transport,
        clock=FixedClock(now),
        limiter=RateLimiter(
            {"default": RateSpec(D(10_000), 10_000), "orders": RateSpec(D(10_000), 10_000)}
        ),
        poll_seconds=0.001,
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "XNSE:RELIANCE")

    async def force_disconnect() -> None:
        await adapter.disconnect()

    return ContractEnv(
        now=now,
        name="upstox(fake)",
        adapter=adapter,
        spec=spec,
        reference_price=D("2500.00"),
        quantity=D(10),
        mode=Mode.PAPER,
        product=ProductType.CNC,
        force_disconnect=force_disconnect,
    )


async def angelone_fake_provider() -> ContractEnv:
    from bot.brokers.angelone import AngelOneAdapter
    from bot.brokers.ratelimit import RateLimiter, RateSpec
    from bot.core.secrets import Secret
    from tests.brokers.fakes.angelone import IP, PRIVATE_KEY, FakeAngelOne, make_jwt

    now = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)  # 19:30 IST
    token = make_jwt(now + timedelta(hours=8))
    fake = FakeAngelOne(token)
    adapter = AngelOneAdapter(
        PRIVATE_KEY,
        Secret(token),
        client_code="A1234",
        local_ip=IP[0],
        public_ip=IP[1],
        mac_address=IP[2],
        transport=fake.transport,
        clock=FixedClock(now),
        limiter=RateLimiter(
            {"default": RateSpec(D(10_000), 10_000), "orders": RateSpec(D(10_000), 10_000)}
        ),
        poll_seconds=0.001,
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "XNSE:RELIANCE")

    async def force_disconnect() -> None:
        await adapter.disconnect()

    return ContractEnv(
        now=now,
        name="angelone(fake)",
        adapter=adapter,
        spec=spec,
        reference_price=D("2500.00"),
        quantity=D(10),
        mode=Mode.PAPER,
        product=ProductType.CNC,
        force_disconnect=force_disconnect,
    )


async def fyers_fake_provider() -> ContractEnv:
    from bot.brokers.fyers import FyersAdapter
    from bot.brokers.ratelimit import RateLimiter, RateSpec
    from bot.core.secrets import Secret
    from tests.brokers.fakes.fyers import APP_ID, TOKEN, FakeFyers

    fake = FakeFyers()
    now = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)
    adapter = FyersAdapter(
        APP_ID,
        Secret(TOKEN),
        token_issued_at=now - timedelta(hours=1),
        transport=fake.transport,
        clock=FixedClock(now),
        limiter=RateLimiter(
            {"default": RateSpec(D(10_000), 10_000), "orders": RateSpec(D(10_000), 10_000)}
        ),
        poll_seconds=0.001,
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "XNSE:RELIANCE")

    async def force_disconnect() -> None:
        await adapter.disconnect()

    return ContractEnv(
        now=now,
        name="fyers(fake)",
        adapter=adapter,
        spec=spec,
        reference_price=D("2500.00"),
        quantity=D(10),
        mode=Mode.PAPER,
        product=ProductType.CNC,
        force_disconnect=force_disconnect,
    )


async def dhan_fake_provider() -> ContractEnv:
    from bot.brokers.dhan import DhanAdapter
    from bot.brokers.ratelimit import RateLimiter, RateSpec
    from bot.core.secrets import Secret
    from tests.brokers.fakes.angelone import make_jwt
    from tests.brokers.fakes.dhan import CLIENT_ID, FakeDhan

    now = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)
    token = make_jwt(now + timedelta(hours=20))
    fake = FakeDhan(token)
    adapter = DhanAdapter(
        CLIENT_ID,
        Secret(token),
        transport=fake.transport,
        clock=FixedClock(now),
        limiter=RateLimiter(
            {
                "default": RateSpec(D(10_000), 10_000),
                "orders": RateSpec(D(10_000), 10_000),
                "quotes": RateSpec(D(10_000), 10_000),
            }
        ),
        poll_seconds=0.001,
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "XNSE:RELIANCE")

    async def force_disconnect() -> None:
        await adapter.disconnect()

    return ContractEnv(
        now=now,
        name="dhan(fake)",
        adapter=adapter,
        spec=spec,
        reference_price=D("2500.00"),
        quantity=D(10),
        mode=Mode.PAPER,
        product=ProductType.CNC,
        force_disconnect=force_disconnect,
    )


async def breeze_fake_provider() -> ContractEnv:
    from bot.brokers.breeze import BreezeAdapter
    from bot.brokers.ratelimit import RateLimiter, RateSpec
    from bot.core.secrets import Secret
    from tests.brokers.fakes.breeze import APP_KEY, SECRET, SESSION, FakeBreeze

    fake = FakeBreeze()
    now = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)
    adapter = BreezeAdapter(
        APP_KEY,
        Secret(SECRET),
        Secret(SESSION),
        token_issued_at=now - timedelta(hours=1),
        transport=fake.transport,
        clock=FixedClock(now),
        limiter=RateLimiter(
            {"default": RateSpec(D(10_000), 10_000), "orders": RateSpec(D(10_000), 10_000)}
        ),
        poll_seconds=0.001,
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "XNSE:RELIANCE")

    async def force_disconnect() -> None:
        await adapter.disconnect()

    return ContractEnv(
        now=now,
        name="breeze(fake)",
        adapter=adapter,
        spec=spec,
        reference_price=D("2500.00"),
        quantity=D(10),
        mode=Mode.PAPER,
        product=ProductType.CNC,
        force_disconnect=force_disconnect,
    )


async def kotakneo_fake_provider() -> ContractEnv:
    import tempfile
    from pathlib import Path

    from bot.brokers.kotakneo import KotakNeoAdapter
    from bot.brokers.ratelimit import RateLimiter, RateSpec
    from bot.core.secrets import Secret
    from tests.brokers.fakes.kotakneo import BASE, CONSUMER, SID, TRADE_TOKEN, FakeKotak

    fake = FakeKotak()
    now = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)
    adapter = KotakNeoAdapter(
        Secret(CONSUMER),
        Secret(TRADE_TOKEN),
        sid=SID,
        base_url=BASE,
        ucc="UCC1",
        state_file=Path(tempfile.mkdtemp()) / "kotak-state.json",
        token_issued_at=now - timedelta(hours=1),
        transport=fake.transport,
        clock=FixedClock(now),
        limiter=RateLimiter(
            {"default": RateSpec(D(10_000), 10_000), "orders": RateSpec(D(10_000), 10_000)}
        ),
        poll_seconds=0.001,
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "XNSE:RELIANCE")

    async def force_disconnect() -> None:
        await adapter.disconnect()

    return ContractEnv(
        now=now,
        name="kotakneo(fake)",
        adapter=adapter,
        spec=spec,
        reference_price=D("2500.00"),
        quantity=D(10),
        mode=Mode.PAPER,
        product=ProductType.CNC,
        force_disconnect=force_disconnect,
    )


async def tradovate_fake_provider() -> ContractEnv:
    from bot.brokers.ratelimit import RateLimiter, RateSpec
    from bot.brokers.tradovate import TradovateAdapter
    from bot.core.secrets import Secret
    from tests.brokers.fakes.tradovate import NOW, FakeTradovate, attach_market_data

    fake = FakeTradovate()
    md_connect = attach_market_data(fake)
    adapter = TradovateAdapter(
        Secret(fake.token),
        token_expires_at=NOW + timedelta(minutes=70),
        symbols={"ESZ6": "XCME"},
        paper=True,
        transport=fake.transport,
        clock=FixedClock(NOW),
        limiter=RateLimiter(
            {
                "default": RateSpec(D(10_000), 10_000),
                "orders": RateSpec(D(10_000), 10_000),
                "auth": RateSpec(D(10_000), 10_000),
            }
        ),
        poll_seconds=0.001,
        md_connect=md_connect,
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "XCME:ESZ6")

    async def force_disconnect() -> None:
        await adapter.disconnect()

    return ContractEnv(
        name="tradovate(fake)",
        adapter=adapter,
        spec=spec,
        reference_price=D("5500.00"),
        quantity=D(2),
        mode=Mode.PAPER,
        product=ProductType.MARGIN,
        force_disconnect=force_disconnect,
    )


async def saxo_fake_provider() -> ContractEnv:
    from bot.brokers.ratelimit import RateLimiter, RateSpec
    from bot.brokers.saxo import SaxoAdapter, SaxoSymbol
    from bot.core.secrets import Secret
    from tests.brokers.fakes.saxo import ASSET, TOKEN, UIC, FakeSaxo

    fake = FakeSaxo()
    now = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)
    adapter = SaxoAdapter(
        Secret(TOKEN),
        token_expires_at=now + timedelta(hours=20),
        symbols=[SaxoSymbol(UIC, ASSET, "AAPL", "XNAS", "USD", tick_size=D("0.01"))],
        paper=True,
        transport=fake.transport,
        clock=FixedClock(now),
        limiter=RateLimiter(
            {"default": RateSpec(D(10_000), 10_000), "orders": RateSpec(D(10_000), 10_000)}
        ),
        poll_seconds=0.001,
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "XNAS:AAPL")

    async def force_disconnect() -> None:
        await adapter.disconnect()

    return ContractEnv(
        now=now,
        name="saxo(fake)",
        adapter=adapter,
        spec=spec,
        reference_price=D("190.00"),
        quantity=D(10),
        mode=Mode.PAPER,
        product=ProductType.MARGIN,
        force_disconnect=force_disconnect,
    )


async def schwab_fake_provider() -> ContractEnv:
    import tempfile
    from pathlib import Path

    from bot.brokers.ratelimit import RateLimiter, RateSpec
    from bot.brokers.schwab import SchwabAdapter
    from bot.core.secrets import Secret
    from tests.brokers.fakes.schwab import TOKEN, FakeSchwab

    fake = FakeSchwab()
    now = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)
    adapter = SchwabAdapter(
        Secret(TOKEN),
        token_expires_at=now + timedelta(minutes=25),
        symbols={"AAPL": "XNAS"},
        account_number="12345678",
        state_file=Path(tempfile.mkdtemp()) / "schwab-state.json",
        transport=fake.transport,
        clock=FixedClock(now),
        limiter=RateLimiter(
            {"default": RateSpec(D(10_000), 10_000), "orders": RateSpec(D(10_000), 10_000)}
        ),
        poll_seconds=0.001,
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "XNAS:AAPL")

    async def force_disconnect() -> None:
        await adapter.disconnect()

    return ContractEnv(
        now=now,
        name="schwab(fake)",
        adapter=adapter,
        spec=spec,
        reference_price=D("190.00"),
        quantity=D(10),
        mode=Mode.PAPER,
        product=ProductType.MARGIN,
        force_disconnect=force_disconnect,
    )


async def ctrader_fake_provider() -> ContractEnv:
    from bot.brokers.ctrader import CtraderAdapter
    from bot.brokers.ratelimit import RateLimiter, RateSpec
    from bot.core.secrets import Secret
    from tests.brokers.fakes.ctrader import CLIENT_ID, CTID, SECRET, TOKEN, FakeCtraderConnection

    now = datetime(2026, 9, 21, 14, 0, tzinfo=UTC)
    conn = FakeCtraderConnection()
    adapter = CtraderAdapter(
        conn,
        client_id=CLIENT_ID,
        client_secret=Secret(SECRET),
        access_token=Secret(TOKEN),
        ctid_account_id=CTID,
        token_expires_at=now + timedelta(days=20),
        clock=FixedClock(now),
        limiter=RateLimiter(
            {"default": RateSpec(D(10_000), 10_000), "history": RateSpec(D(10_000), 10_000)}
        ),
        poll_seconds=0.001,
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "FOREX:EURUSD")

    async def force_disconnect() -> None:
        await adapter.disconnect()

    return ContractEnv(
        now=now,
        name="ctrader(fake)",
        adapter=adapter,
        spec=spec,
        reference_price=D("1.08500"),
        quantity=D(10_000),
        mode=Mode.PAPER,
        product=ProductType.MARGIN,
        force_disconnect=force_disconnect,
    )


async def mt5_fake_provider() -> ContractEnv:
    from bot.brokers.mt5 import Mt5Adapter
    from tests.brokers.fakes.mt5 import MAGIC, FakeMt5Bridge

    now = datetime(2026, 9, 21, 14, 0, tzinfo=UTC)
    bridge = FakeMt5Bridge()
    adapter = Mt5Adapter(
        bridge,
        magic=MAGIC,
        symbols={"EURUSD": "EURUSD"},
        clock=FixedClock(now),
        poll_seconds=0.001,
    )
    await adapter.connect()
    spec = next(s for s in await adapter.instrument_master() if s.key == "FOREX:EURUSD")

    async def force_disconnect() -> None:
        bridge.connected = False
        await adapter.disconnect()
        bridge.connected = True

    return ContractEnv(
        now=now,
        name="mt5(fake)",
        adapter=adapter,
        spec=spec,
        reference_price=D("1.08500"),
        quantity=D(10_000),
        mode=Mode.PAPER,
        product=ProductType.MARGIN,
        force_disconnect=force_disconnect,
    )


PROVIDERS: dict[str, Provider] = {
    "ibkr_fake": ibkr_fake_provider,
    "ibkr_paper": ibkr_paper_provider,
    "paper": paper_provider,
    "zerodha_fake": zerodha_fake_provider,
    "alpaca_fake": alpaca_fake_provider,
    "alpaca_paper": alpaca_paper_provider,
    "ccxt_fake": ccxt_fake_provider,
    "oanda_fake": oanda_fake_provider,
    "tradier_fake": tradier_fake_provider,
    "upstox_fake": upstox_fake_provider,
    "angelone_fake": angelone_fake_provider,
    "fyers_fake": fyers_fake_provider,
    "dhan_fake": dhan_fake_provider,
    "breeze_fake": breeze_fake_provider,
    "kotakneo_fake": kotakneo_fake_provider,
    "tradovate_fake": tradovate_fake_provider,
    "saxo_fake": saxo_fake_provider,
    "schwab_fake": schwab_fake_provider,
    "ctrader_fake": ctrader_fake_provider,
    "mt5_fake": mt5_fake_provider,
    "tradier_sandbox": tradier_sandbox_provider,
    "oanda_practice": oanda_practice_provider,
    "ccxt_binance_testnet": ccxt_binance_testnet_provider,
}

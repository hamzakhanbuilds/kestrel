"""The adapter registry and its mode-safety rules (bug class #28)."""

from __future__ import annotations

import pytest

from bot.brokers.base import AdapterError, BrokerAdapter
from bot.brokers.registry import AdapterRegistry, default_registry
from bot.core.enums import Mode
from bot.core.secrets import Secret
from tests.brokers.fakes.ib import FakeIB


def test_builtin_names_and_protocol() -> None:
    registry = default_registry()
    assert registry.names == [
        "alpaca",
        "angelone",
        "breeze",
        "ccxt",
        "ctrader",
        "dhan",
        "fyers",
        "ibkr",
        "kotakneo",
        "mt5",
        "oanda",
        "paper",
        "perps_practice",
        "saxo",
        "schwab",
        "tradier",
        "tradovate",
        "upstox",
        "zerodha",
    ]
    assert isinstance(registry.create("paper"), BrokerAdapter)
    assert isinstance(registry.create("alpaca", key_id="k", secret=Secret("s")), BrokerAdapter)
    assert isinstance(registry.create("ibkr", ib=FakeIB()), BrokerAdapter)
    assert isinstance(registry.create("zerodha", api_key="k"), BrokerAdapter)


def test_unknown_and_duplicate() -> None:
    registry = default_registry()
    with pytest.raises(AdapterError, match="available"):
        registry.create("nope")
    with pytest.raises(ValueError):
        registry.register("paper", lambda: None)  # type: ignore[arg-type, return-value]
    assert isinstance(AdapterRegistry().names, list)


def test_modes_cannot_reach_live_money() -> None:
    registry = default_registry()
    paper_alpaca = registry.create_for_mode("alpaca", Mode.PAPER, key_id="k", secret=Secret("s"))
    assert paper_alpaca.paper is True  # type: ignore[attr-defined]
    live_alpaca = registry.create_for_mode("alpaca", Mode.LIVE, key_id="k", secret=Secret("s"))
    assert live_alpaca.paper is False  # type: ignore[attr-defined]
    with pytest.raises(AdapterError, match="inconsistent"):
        registry.create_for_mode("alpaca", Mode.PAPER, key_id="k", secret=Secret("s"), paper=False)
    with pytest.raises(AdapterError, match="inconsistent"):
        registry.create_for_mode("alpaca", Mode.LIVE, key_id="k", secret=Secret("s"), paper=True)
    with pytest.raises(AdapterError, match="live-money"):
        registry.create_for_mode("zerodha", Mode.PAPER, api_key="k")  # Zerodha has no sandbox
    with pytest.raises(AdapterError, match="LIVE mode"):
        registry.create_for_mode("paper", Mode.LIVE)
    assert registry.create_for_mode("paper", Mode.SHADOW).name == "paper"
    assert registry.create_for_mode("zerodha", Mode.LIVE, api_key="k").name == "zerodha"


def test_ccxt_live_adapter_cannot_run_in_paper_mode() -> None:
    from bot.brokers.base import AdapterError
    from tests.brokers.fakes.ccxt import FakeCcxtExchange

    registry = default_registry()
    with pytest.raises(AdapterError, match="inconsistent"):
        registry.create_for_mode("ccxt", Mode.PAPER, exchange=FakeCcxtExchange(), paper=False)
    ok = registry.create_for_mode("ccxt", Mode.PAPER, exchange=FakeCcxtExchange())
    assert ok.name == "ccxt:binance"

"""Adapter registry: the one place that knows which broker names exist and how to build them.

    registry = default_registry()
    adapter = registry.create("alpaca", key_id=..., secret=Secret(...), paper=True)

Factories are imported lazily so that, for example, ``ib_async`` is only loaded when IBKR is used.
Mode safety: ``create_for_mode`` refuses to build a *live* adapter for a PAPER/BACKTEST/SHADOW mode
(and the paper simulator for LIVE), so a mode mix-up cannot reach real money (bug class #28).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from bot.brokers.base import AdapterError, BrokerAdapter
from bot.core.enums import Mode
from bot.core.extras import missing_extra

__all__ = ["ADAPTER_CLASSES", "AdapterRegistry", "default_registry"]

# name -> (module, class) of each built-in adapter, for tools that read constructors
ADAPTER_CLASSES: dict[str, tuple[str, str]] = {
    "paper": ("bot.brokers.paper", "PaperBroker"),
    "zerodha": ("bot.brokers.zerodha", "KiteAdapter"),
    "alpaca": ("bot.brokers.alpaca", "AlpacaAdapter"),
    "ibkr": ("bot.brokers.ibkr", "IbkrAdapter"),
    "ccxt": ("bot.brokers.ccxt", "CcxtAdapter"),
    "perps_practice": ("bot.brokers.perps", "PerpPracticeBroker"),
    "oanda": ("bot.brokers.oanda", "OandaAdapter"),
    "tradier": ("bot.brokers.tradier", "TradierAdapter"),
    "upstox": ("bot.brokers.upstox", "UpstoxAdapter"),
    "angelone": ("bot.brokers.angelone", "AngelOneAdapter"),
    "fyers": ("bot.brokers.fyers", "FyersAdapter"),
    "dhan": ("bot.brokers.dhan", "DhanAdapter"),
    "breeze": ("bot.brokers.breeze", "BreezeAdapter"),
    "kotakneo": ("bot.brokers.kotakneo", "KotakNeoAdapter"),
    "tradovate": ("bot.brokers.tradovate", "TradovateAdapter"),
    "saxo": ("bot.brokers.saxo", "SaxoAdapter"),
    "schwab": ("bot.brokers.schwab", "SchwabAdapter"),
    "ctrader": ("bot.brokers.ctrader", "CtraderAdapter"),
    "mt5": ("bot.brokers.mt5", "Mt5Adapter"),
}

Factory = Callable[..., BrokerAdapter]


class AdapterRegistry:
    def __init__(self) -> None:
        self._factories: dict[str, Factory] = {}

    def register(self, name: str, factory: Factory) -> None:
        if name in self._factories:
            raise ValueError(f"adapter {name!r} is already registered")
        self._factories[name] = factory

    def adapter_class(self, name: str) -> type | None:
        """The adapter's class (imported lazily); ``None`` for a custom factory."""
        location = ADAPTER_CLASSES.get(name)
        if location is None or name not in self._factories:
            return None
        import importlib

        found = getattr(importlib.import_module(location[0]), location[1])
        return found if isinstance(found, type) else None

    @property
    def names(self) -> list[str]:
        return sorted(self._factories)

    def create(self, name: str, **kwargs: Any) -> BrokerAdapter:
        try:
            factory = self._factories[name]
        except KeyError:
            raise AdapterError(
                f"unknown broker {name!r}; available: {', '.join(self.names)}"
            ) from None
        return factory(**kwargs)

    def create_for_mode(self, name: str, mode: Mode, **kwargs: Any) -> BrokerAdapter:
        """Build ``name`` for ``mode`` and verify the environment matches the mode."""
        if name in ("paper", "perps_practice"):  # simulators: there is nothing real behind them
            if mode is Mode.LIVE:
                raise AdapterError("the paper simulator cannot be used in LIVE mode")
        elif "paper" in self._paper_flag(name):
            kwargs.setdefault("paper", mode is not Mode.LIVE)
            if kwargs["paper"] == (mode is Mode.LIVE):
                raise AdapterError(
                    f"{name}: paper={kwargs['paper']} is inconsistent with mode {mode.value}"
                )
        adapter = self.create(name, **kwargs)
        if mode is not Mode.LIVE and not _is_paper(adapter):
            raise AdapterError(
                f"{name} is a live-money adapter and may not run in {mode.value} mode"
            )
        return adapter

    @staticmethod
    def _paper_flag(name: str) -> list[str]:
        return (
            ["paper"]
            if name
            in ("alpaca", "ibkr", "ccxt", "oanda", "tradier", "tradovate", "saxo", "ctrader", "mt5")
            else []
        )


def _is_paper(adapter: BrokerAdapter) -> bool:
    paper = getattr(adapter, "paper", None)
    if paper is not None:
        return bool(paper)
    return adapter.name == "paper"  # brokers without a sandbox (Zerodha) have no paper environment


def default_registry() -> AdapterRegistry:
    registry = AdapterRegistry()

    def paper(**kw: Any) -> BrokerAdapter:
        from bot.brokers.paper import PaperBroker

        return PaperBroker(**kw)

    def zerodha(**kw: Any) -> BrokerAdapter:
        from bot.brokers.zerodha import KiteAdapter

        return KiteAdapter(**kw)

    def alpaca(**kw: Any) -> BrokerAdapter:
        from bot.brokers.alpaca import AlpacaAdapter

        return AlpacaAdapter(**kw)

    def ibkr(**kw: Any) -> BrokerAdapter:
        try:
            from bot.brokers.ibkr import IbkrAdapter
        except ModuleNotFoundError as exc:
            raise AdapterError(missing_extra("ibkr", "Interactive Brokers support")) from exc

        return IbkrAdapter(**kw)

    def ccxt(**kw: Any) -> BrokerAdapter:
        from bot.brokers.ccxt import CcxtAdapter

        return CcxtAdapter(**kw)

    def perps_practice(**kw: Any) -> BrokerAdapter:
        from bot.brokers.perps import PerpPracticeBroker

        return PerpPracticeBroker(**kw)

    def oanda(**kw: Any) -> BrokerAdapter:
        from bot.brokers.oanda import OandaAdapter

        return OandaAdapter(**kw)

    def tradier(**kw: Any) -> BrokerAdapter:
        from bot.brokers.tradier import TradierAdapter

        return TradierAdapter(**kw)

    def upstox(**kw: Any) -> BrokerAdapter:
        from bot.brokers.upstox import UpstoxAdapter

        return UpstoxAdapter(**kw)

    def angelone(**kw: Any) -> BrokerAdapter:
        from bot.brokers.angelone import AngelOneAdapter

        return AngelOneAdapter(**kw)

    def fyers(**kw: Any) -> BrokerAdapter:
        from bot.brokers.fyers import FyersAdapter

        return FyersAdapter(**kw)

    def dhan(**kw: Any) -> BrokerAdapter:
        from bot.brokers.dhan import DhanAdapter

        return DhanAdapter(**kw)

    def breeze(**kw: Any) -> BrokerAdapter:
        from bot.brokers.breeze import BreezeAdapter

        return BreezeAdapter(**kw)

    def kotakneo(**kw: Any) -> BrokerAdapter:
        from bot.brokers.kotakneo import KotakNeoAdapter

        return KotakNeoAdapter(**kw)

    def tradovate(**kw: Any) -> BrokerAdapter:
        from bot.brokers.tradovate import TradovateAdapter

        return TradovateAdapter(**kw)

    def saxo(**kw: Any) -> BrokerAdapter:
        from bot.brokers.saxo import SaxoAdapter

        return SaxoAdapter(**kw)

    def schwab(**kw: Any) -> BrokerAdapter:
        from bot.brokers.schwab import SchwabAdapter

        return SchwabAdapter(**kw)

    def ctrader(**kw: Any) -> BrokerAdapter:
        from bot.brokers.ctrader import CtraderAdapter

        return CtraderAdapter(**kw)

    def mt5(**kw: Any) -> BrokerAdapter:
        from bot.brokers.mt5 import Mt5Adapter

        return Mt5Adapter(**kw)

    for name, factory in (
        ("paper", paper),
        ("zerodha", zerodha),
        ("alpaca", alpaca),
        ("ibkr", ibkr),
        ("ccxt", ccxt),
        ("perps_practice", perps_practice),
        ("oanda", oanda),
        ("tradier", tradier),
        ("upstox", upstox),
        ("angelone", angelone),
        ("fyers", fyers),
        ("dhan", dhan),
        ("breeze", breeze),
        ("kotakneo", kotakneo),
        ("tradovate", tradovate),
        ("saxo", saxo),
        ("schwab", schwab),
        ("ctrader", ctrader),
        ("mt5", mt5),
    ):
        registry.register(name, factory)
    return registry

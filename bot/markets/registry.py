"""Builds and indexes rule packs; the single entry point for "which rules apply here?"."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from bot.core.instruments import InstrumentSpec
from bot.core.orders import OrderRequest
from bot.markets.india import IndiaRulePack
from bot.markets.loader import available_packs, load_pack_data
from bot.markets.pack import DataDrivenRulePack, RulePack
from bot.markets.schedule import BaselineFactory
from bot.markets.types import MarketState, Violation, ViolationCode
from bot.markets.us import USRulePack

__all__ = ["RulePackRegistry", "build_registry"]

_PACK_CLASSES: dict[str, type[DataDrivenRulePack]] = {
    "india": IndiaRulePack,
    "us": USRulePack,
}


class RulePackRegistry:
    def __init__(self, packs: list[DataDrivenRulePack]) -> None:
        self._by_exchange: dict[str, DataDrivenRulePack] = {}
        self._packs = {p.pack_id: p for p in packs}
        for pack in packs:
            for exchange in pack.exchanges:
                if exchange in self._by_exchange:
                    raise ValueError(f"exchange {exchange} is defined by two rule packs")
                self._by_exchange[exchange] = pack

    @property
    def packs(self) -> dict[str, DataDrivenRulePack]:
        return dict(self._packs)

    def pack_for_exchange(self, exchange: str) -> RulePack | None:
        return self._by_exchange.get(exchange)

    def validate(
        self, request: OrderRequest, spec: InstrumentSpec, state: MarketState
    ) -> list[Violation]:
        """Validate via the right pack; an exchange with no pack is a violation (fail closed)."""
        pack = self.pack_for_exchange(request.instrument.exchange)
        if pack is None:
            return [
                Violation(
                    ViolationCode.UNKNOWN_EXCHANGE,
                    f"no rule pack covers exchange {request.instrument.exchange}",
                )
            ]
        return pack.validate(request, spec, state)


def build_registry(
    as_of: date,
    rules_dir: Path | None = None,
    baseline_factory: BaselineFactory | None = None,
    packs: list[str] | None = None,
) -> RulePackRegistry:
    """Load every (or the named) pack effective on ``as_of``."""
    names = packs if packs is not None else available_packs(rules_dir)
    built: list[DataDrivenRulePack] = []
    for name in names:
        loaded = load_pack_data(name, as_of, rules_dir)
        pack_class = _PACK_CLASSES.get(name, DataDrivenRulePack)
        built.append(pack_class(loaded, baseline_factory))
    return RulePackRegistry(built)

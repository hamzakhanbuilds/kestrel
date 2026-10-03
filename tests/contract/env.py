"""The contract-suite environment: what a provider must give the suite about one adapter."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from bot.brokers.base import BrokerAdapter
from bot.core.enums import Mode, ProductType
from bot.core.instruments import InstrumentSpec


@dataclass
class ContractEnv:
    """Everything the suite needs to exercise one adapter against its paper/sandbox account."""

    name: str
    adapter: BrokerAdapter
    spec: InstrumentSpec  # an instrument that is tradable in the paper account right now
    reference_price: Decimal  # a current market price for ``spec`` on the venue
    quantity: Decimal  # smallest sensible order size
    mode: Mode = Mode.PAPER
    product: ProductType = ProductType.CASH
    far_offset: Decimal = Decimal("0.30")  # far-from-market limit = price x (1 -/+ offset)
    can_force_fill: bool = True  # False when the paper market is closed right now
    now: datetime | None = (
        None  # the provider's clock (fakes run at a fixed time); None = wall clock
    )
    # hooks (optional): a simulator can be driven; a real sandbox cannot
    prepare: Callable[[], Awaitable[None]] | None = None
    force_disconnect: Callable[[], Awaitable[None]] | None = None
    cleanup: Callable[[], Awaitable[None]] | None = None
    placed: list[str] = field(default_factory=list)  # broker ids to cancel at teardown

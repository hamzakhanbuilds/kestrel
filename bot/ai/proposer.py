"""Trade ideas for the Hamza desk.  Advisory only: the output is validated data (a side, three
prices and a reason).  This module cannot size, send or approve anything."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from bot.ai.config import Role
from bot.ai.gateway import AiGateway
from bot.ai.prompts import PROPOSE_SYSTEM
from bot.ai.safety import wrap_untrusted
from bot.ai.schemas import ProposalOutput, parse_output
from bot.core.market import Bar

__all__ = ["ProposalInput", "TradeProposer"]

MAX_BARS = 40


@dataclass(frozen=True)
class ProposalInput:
    instrument_key: str
    bid: Decimal
    ask: Decimal
    last: Decimal
    bars: Sequence[Bar]

    def as_text(self) -> str:
        rows = "\n".join(
            f"{b.exchange_ts:%Y-%m-%d %H:%M} o={b.open} h={b.high} l={b.low} c={b.close} "
            f"v={b.volume}"
            for b in self.bars[-MAX_BARS:]
        )
        return (
            f"instrument: {self.instrument_key}\n"
            f"bid={self.bid} ask={self.ask} last={self.last}\n"
            f"bars, oldest first:\n{rows}"
        )


class TradeProposer:
    def __init__(self, gateway: AiGateway, *, timeout: float = 90.0) -> None:
        self.gateway, self.timeout = gateway, timeout
        self.last_model = gateway.config.model_for(Role.PROPOSER)  # who made the last decision

    async def propose(self, inp: ProposalInput, *, lessons: str = "") -> ProposalOutput:
        """Raises the gateway's errors or ``MalformedOutput``: both mean "no idea"."""
        result = await self.gateway.call(
            Role.PROPOSER,
            PROPOSE_SYSTEM,
            wrap_untrusted(inp.as_text(), "market-data", max_chars=8000) + lessons,
            max_tokens=8000,  # thinking counts against this
            timeout=self.timeout,
        )
        self.last_model = result.model or self.gateway.config.model_for(Role.PROPOSER)
        return parse_output(ProposalOutput, result.text)

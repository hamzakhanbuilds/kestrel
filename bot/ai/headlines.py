"""Headline tagging (Haiku): sentiment and relevance per headline.

Output is *data* for the dashboard/learning loop.  Instruments the model names are checked against
the instrument master and dropped if unknown (hallucinated tickers never survive); nothing here can
cause an order.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from bot.ai.client import LlmError
from bot.ai.config import Role
from bot.ai.gateway import AiGateway
from bot.ai.prompts import HEADLINE_SYSTEM
from bot.ai.safety import wrap_untrusted
from bot.ai.schemas import HeadlineTag, HeadlineTags, MalformedOutput, parse_output

__all__ = ["HeadlineTagger"]


class HeadlineTagger:
    def __init__(self, gateway: AiGateway) -> None:
        self.gateway = gateway

    async def tag(
        self, headlines: Sequence[str], known_instruments: frozenset[str]
    ) -> list[HeadlineTag]:
        if not headlines:
            return []
        numbered = "\n".join(
            f"{i}: {wrap_untrusted(h, 'headline', max_chars=240)}"
            for i, h in enumerate(headlines[:40])
        )
        prompt = (
            "Instruments: "
            + ", ".join(sorted(known_instruments)[:60])
            + "\nHeadlines:\n"
            + numbered
        )
        try:
            res = await self.gateway.call(
                Role.HEADLINE_TAGGER, HEADLINE_SYSTEM, prompt, max_tokens=900, timeout=20
            )
            parsed = parse_output(HeadlineTags, res.text)
        except (MalformedOutput, LlmError, RuntimeError):
            return []
        count = min(len(headlines), 40)
        out: list[HeadlineTag] = []
        for tag in parsed.tags:
            if tag.index >= count:
                continue  # an index we never sent
            out.append(
                HeadlineTag(
                    index=tag.index,
                    sentiment=tag.sentiment,
                    relevance=min(Decimal(1), tag.relevance),
                    instruments=[k for k in tag.instruments if k in known_instruments],
                )
            )  # fmt: skip
        return out

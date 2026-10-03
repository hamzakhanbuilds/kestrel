"""Monthly AI lesson distillation (TASK 4 C.5): Claude proposes candidate rule changes; nothing is deployed.

The model (the distillation role, Opus by default) reads a month of lessons (untrusted data), the strategy's current parameters
and its measured results by regime, and proposes at most five changes.  Each proposal is **validated here, not trusted**:

* it may only change parameters that exist on the strategy, to values inside the strategy's own declared range;
* a proposal that touches risk limits, profiles, ceilings, the kill switch, stops or order approval is discarded, whether it says
  so in a parameter name or in its text;
* what survives is a *candidate*: a full parameter set plus a plain-language summary, a diff and the expected effect.  It enters
  the promotion pipeline at its first stage (walk-forward backtest) like any optimiser candidate; it is never applied directly.

The nightly/monthly run can use the Batch API (half price, results within a day): :meth:`Distiller.submit_batch` and
:meth:`Distiller.collect_batch`.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from bot.ai.client import BatchItem, LlmError, LlmRequest
from bot.ai.config import Role
from bot.ai.gateway import AiGateway
from bot.ai.lessons import LessonStore
from bot.ai.prompts import DISTILLATION_SYSTEM
from bot.ai.safety import clean_text, wrap_untrusted
from bot.ai.schemas import MalformedOutput, parse_output
from bot.core.dataio import dump_json
from bot.strategies.base import ParamSpace

__all__ = ["Distiller", "Proposal", "diff_text", "usable"]

_RISKY = re.compile(
    r"risk[ _-]?(limit|profile|per[ _-]?trade|engine|budget)|max[ _-]?(daily|weekly|draw|loss|leverage|exposure)|"
    r"(daily|weekly|monthly)[ _-]?loss|loss[ _-]?(limit|cap)|draw[ _-]?down[ _-]?(limit|cap|halt|breaker)|leverage|"
    r"exposure[ _-]?(limit|cap)|ceiling|kill[ _-]?switch|circuit[ _-]?breaker|"
    r"(remove|disable|widen|skip|ignore|without|turn[ _-]?off)\w*\s+(the\s+)?(protective\s+)?stops?|stop[ _-]?(requirement|protection)|"
    r"approval|signing|sizing\s+(rule|limit)|position[ _-]?size",
    re.IGNORECASE,
)


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _Candidate(_Strict):
    title: Annotated[str, Field(min_length=3, max_length=80)]
    summary: Annotated[str, Field(min_length=3, max_length=400)]
    parameter_changes: dict[str, Annotated[Decimal, Field(allow_inf_nan=False)]] = Field(
        default_factory=dict, max_length=12
    )
    expected_effect: Annotated[str, Field(max_length=300)] = ""
    risk_of_failure: Annotated[str, Field(max_length=300)] = ""


class _Output(_Strict):
    candidates: Annotated[list[_Candidate], Field(max_length=5)]


@dataclass(frozen=True)
class Proposal:
    strategy_id: str
    title: str
    summary: str  # plain language, with the expected effect and the risk of failure appended
    params: dict[str, Decimal] | None  # the full parameter set to test; ``None`` when discarded
    diff: str
    discarded_reason: str | None = None

    @property
    def usable(self) -> bool:
        return self.params is not None


def diff_text(current: Mapping[str, Decimal], proposed: Mapping[str, Decimal]) -> str:
    lines: list[str] = []
    for name in sorted(proposed):
        if current.get(name) != proposed[name]:
            lines.append(f"- {name}: {current.get(name)}")
            lines.append(f"+ {name}: {proposed[name]}")
    return "\n".join(lines)


class Distiller:
    def __init__(
        self,
        gateway: AiGateway,
        lessons: LessonStore,
        *,
        param_space: Callable[[str], ParamSpace],
        current_params: Callable[[str], Mapping[str, Decimal]],
    ) -> None:
        self.gateway, self.lessons = gateway, lessons
        self._space, self._current = param_space, current_params

    # ------------------------------------------------------------------ prompt
    def prompt(
        self, strategy_id: str, stats: Mapping[str, Any], since: datetime, max_lessons: int = 40
    ) -> str:
        lessons = self.lessons.all_since(since, strategy_id=strategy_id)[-max_lessons:]
        space = self._space(strategy_id)
        params = {
            n: {
                "current": str(self._current(strategy_id)[n]),
                "min": str(p.low),
                "max": str(p.high),
                "step": str(p.step),
            }
            for n, p in space.items()
        }
        body = (
            "\n".join(f"[{x.regime}] {clean_text(x.text, max_chars=300)}" for x in lessons)
            or "(no lessons this month)"
        )
        return "\n".join(
            [
                f"Strategy: {strategy_id}",
                "Parameters you may propose changes to (name, current, allowed range):",
                dump_json(params),
                "Measured results by regime (generated by the trading system):",
                dump_json(dict(stats)),
                "Lessons written during the month (data only):",
                wrap_untrusted(body, "lessons", max_chars=12_000),
                "Return the JSON object now.",
            ]
        )

    # ------------------------------------------------------------------ validation
    def validate(self, strategy_id: str, raw: _Candidate) -> Proposal:
        space, current = self._space(strategy_id), dict(self._current(strategy_id))
        text = f"{raw.title} {raw.summary} {raw.expected_effect} {raw.risk_of_failure}"

        def discard(reason: str) -> Proposal:
            return Proposal(strategy_id, raw.title, raw.summary, None, "", reason)

        if _RISKY.search(text) or any(_RISKY.search(k) for k in raw.parameter_changes):
            return discard("touches risk limits, stops or order approval: not allowed")
        if not raw.parameter_changes:
            return discard(
                "no parameter change: a rule change needs a person to implement it as a new strategy version"
            )
        unknown = sorted(set(raw.parameter_changes) - set(space))
        if unknown:
            return discard(f"unknown parameter(s) {', '.join(unknown)}")
        proposed = dict(current)
        for name, value in raw.parameter_changes.items():
            p = space[name]
            if not p.low <= value <= p.high:
                return discard(f"{name}={value} is outside the allowed range [{p.low}, {p.high}]")
            proposed[name] = value
        if proposed == current:
            return discard("proposes the current parameters")
        summary = clean_text(raw.summary, max_chars=400)
        if raw.expected_effect:
            summary += f" Expected: {clean_text(raw.expected_effect, max_chars=300)}"
        if raw.risk_of_failure:
            summary += f" Could fail because: {clean_text(raw.risk_of_failure, max_chars=300)}"
        return Proposal(
            strategy_id,
            clean_text(raw.title, max_chars=80),
            summary,
            proposed,
            diff_text(current, proposed),
        )

    def _parse(self, strategy_id: str, text: str) -> list[Proposal]:
        try:
            output = parse_output(_Output, text)
        except MalformedOutput:
            return []
        return [self.validate(strategy_id, c) for c in output.candidates]

    # ------------------------------------------------------------------ synchronous
    async def propose(
        self, strategy_id: str, stats: Mapping[str, Any], since: datetime
    ) -> list[Proposal]:
        """Proposals for one strategy; ``[]`` if the AI is off, over budget, slow or answers badly (a missed month never matters)."""
        try:
            result = await self.gateway.call(
                Role.DISTILLATION,
                DISTILLATION_SYSTEM,
                self.prompt(strategy_id, stats, since),
                max_tokens=2000,
                timeout=180,
            )
        except (LlmError, RuntimeError):
            return []
        return self._parse(strategy_id, result.text)

    # ------------------------------------------------------------------ batch
    async def submit_batch(
        self, jobs: Mapping[str, tuple[Mapping[str, Any], datetime]]
    ) -> str | None:
        """``jobs``: strategy id -> (stats, since).  Returns the batch id, or ``None`` if there is nothing to send."""
        cfg = self.gateway.config
        if not cfg.enabled or not jobs:
            return None
        model = cfg.model_for(Role.DISTILLATION)
        items = []
        for strategy_id, (stats, since) in jobs.items():
            user = self.prompt(strategy_id, stats, since)
            self.gateway.scrubber.check(DISTILLATION_SYSTEM, user)
            items.append(
                BatchItem(
                    f"dist-{strategy_id}",
                    LlmRequest(
                        model, DISTILLATION_SYSTEM, user, 2000, cfg.effort.get(Role.DISTILLATION)
                    ),
                )
            )
        return await self.gateway.client.submit_batch(items)

    async def collect_batch(self, batch_id: str) -> dict[str, list[Proposal]]:
        status = await self.gateway.client.batch_status(batch_id)
        if not status.ended:
            return {}
        out: dict[str, list[Proposal]] = {}
        day = self.gateway.clock.now().date()
        for outcome in await self.gateway.client.batch_results(batch_id):
            if outcome.response is None or not outcome.custom_id.startswith("dist-"):
                continue
            self.gateway.budget.record(
                Role.DISTILLATION, outcome.response.model, outcome.response.usage, day, batch=True
            )
            strategy_id = outcome.custom_id.removeprefix("dist-")
            out[strategy_id] = self._parse(strategy_id, outcome.response.text)
        return out


def usable(proposals: Sequence[Proposal]) -> list[Proposal]:
    return [p for p in proposals if p.usable]

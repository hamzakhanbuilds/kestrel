"""Strict parsing of model output.  Anything that is not exactly the expected shape is
*malformed* (bug class #29): extra keys (a hallucinated ticker or quantity) are rejected, strings
are bounded and cleaned, numbers are ``Decimal`` and finite.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from bot.ai.safety import clean_text
from bot.core.dataio import parse_json

__all__ = [
    "CommandOutput",
    "HeadlineTag",
    "HeadlineTags",
    "LessonOutput",
    "MalformedOutput",
    "ProposalOutput",
    "ReviewDecision",
    "ReviewOutput",
    "extract_json_object",
    "parse_output",
]


class MalformedOutput(ValueError):
    pass


def extract_json_object(text: str) -> dict[str, Any]:
    """The single JSON object in ``text`` (code fences and surrounding prose tolerated)."""
    stripped = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text.strip())
    start, end = stripped.find("{"), stripped.rfind("}")
    if start < 0 or end <= start:
        raise MalformedOutput("no JSON object in the output")
    try:
        data = parse_json(stripped[start : end + 1])
    except (ValueError, json.JSONDecodeError) as exc:
        raise MalformedOutput(f"invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise MalformedOutput("the JSON value is not an object")
    return data


def parse_output[T: BaseModel](model: type[T], text: str) -> T:
    try:
        return model.model_validate(extract_json_object(text))
    except ValidationError as exc:
        raise MalformedOutput(
            f"{model.__name__}: {exc.errors()[0]['msg']} at {exc.errors()[0]['loc']}"
        ) from exc


def _text(limit: int) -> Any:
    def clean(v: Any) -> Any:
        if not isinstance(v, str):
            raise ValueError("must be a string")
        return clean_text(v, max_chars=limit)

    return Annotated[str, BeforeValidator(clean), Field(min_length=1, max_length=limit)]


class ReviewDecision(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"
    REDUCE = "reduce"


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=False)


class ReviewOutput(_Strict):
    decision: ReviewDecision
    confidence: Annotated[Decimal, Field(ge=0, le=1, allow_inf_nan=False)]
    thesis: _text(600)  # type: ignore[valid-type]
    invalidation: _text(400)  # type: ignore[valid-type]


class LessonKind(StrEnum):
    GOOD_PROCESS_GOOD_OUTCOME = "good_process_good_outcome"
    GOOD_PROCESS_BAD_OUTCOME = "good_process_bad_outcome"
    BAD_PROCESS_GOOD_OUTCOME = "bad_process_good_outcome"
    BAD_PROCESS_BAD_OUTCOME = "bad_process_bad_outcome"


class LessonOutput(_Strict):
    lesson: _text(500)  # type: ignore[valid-type]
    assessment: LessonKind
    tags: Annotated[
        list[Annotated[str, Field(pattern=r"^[a-z0-9_\-]{2,24}$")]], Field(max_length=6)
    ]


class CommandOutput(_Strict):
    command: Annotated[str, Field(pattern=r"^[A-Za-z]{3,32}$")]
    args: dict[str, Annotated[str, Field(max_length=64)] | Decimal | int | bool] = Field(
        default_factory=dict
    )
    ok: bool = True


class HeadlineTag(_Strict):
    index: Annotated[int, Field(ge=0, le=200)]
    sentiment: Annotated[str, Field(pattern=r"^(positive|negative|neutral)$")]
    relevance: Annotated[Decimal, Field(ge=0, le=1, allow_inf_nan=False)]
    instruments: Annotated[list[Annotated[str, Field(max_length=40)]], Field(max_length=5)] = Field(
        default_factory=list
    )


class HeadlineTags(_Strict):
    tags: Annotated[list[HeadlineTag], Field(max_length=100)]


class ProposalOutput(_Strict):
    """One trade idea, or a pass. There is no quantity field: sizing belongs to the Risk Engine."""

    action: Annotated[str, Field(pattern=r"^(propose|pass)$")]
    reason: _text(400)  # type: ignore[valid-type]
    side: Annotated[str, Field(pattern=r"^(buy|sell)$")] | None = None
    entry: Annotated[Decimal, Field(gt=0, allow_inf_nan=False)] | None = None
    stop: Annotated[Decimal, Field(gt=0, allow_inf_nan=False)] | None = None
    target: Annotated[Decimal, Field(gt=0, allow_inf_nan=False)] | None = None

    @model_validator(mode="after")
    def _complete_and_coherent(self) -> ProposalOutput:
        if self.action == "pass":
            return self
        if self.side is None or self.entry is None or self.stop is None or self.target is None:
            raise ValueError("a proposal needs side, entry, stop and target")
        sign = 1 if self.side == "buy" else -1
        if (self.entry - self.stop) * sign <= 0 or (self.target - self.entry) * sign <= 0:
            raise ValueError("stop and target are on the wrong side of the entry")
        return self

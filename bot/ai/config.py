"""AI configuration: model routing, budgets and prices live in config, not code (TASK 4 B.2)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

__all__ = ["AiConfig", "ModelPrice", "Role"]


class Role(StrEnum):
    COMMAND_PARSER = "command_parser"
    HEADLINE_TAGGER = "headline_tagger"
    DAILY_SUMMARY = "daily_summary"
    TRADE_REVIEW = "trade_review"
    REFLECTION = "reflection"
    RESEARCH = "research"
    GUIDE = "guide"  # the Easy Mode guide: explanations and chat (Task 8)
    RECAP = "recap"  # the longer "walk me through today" summary (Task 8)
    DISTILLATION = "distillation"
    PROPOSER = "proposer"  # the Hamza desk: suggests a trade, and can never send one

    @property
    def essential(self) -> bool:
        """Essential roles still run when the soft budget is spent (cheap, user-facing)."""
        return self in (Role.COMMAND_PARSER,)


class ModelPrice(BaseModel):
    """USD per million tokens (from the Anthropic pricing page, 2026-10-02; edit in config)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    input: Decimal
    output: Decimal
    cache_write_multiplier: Decimal = Decimal("1.25")  # 5-minute cache write
    cache_read_multiplier: Decimal = Decimal("0.1")
    batch_multiplier: Decimal = Decimal("0.5")


DEFAULT_MODELS: dict[Role, str] = {
    Role.COMMAND_PARSER: "claude-haiku-4-5-20251001",
    Role.HEADLINE_TAGGER: "claude-haiku-4-5-20251001",
    Role.DAILY_SUMMARY: "claude-haiku-4-5-20251001",
    Role.RESEARCH: "claude-haiku-4-5-20251001",
    Role.GUIDE: "claude-haiku-4-5-20251001",
    Role.RECAP: "claude-sonnet-5-5",
    Role.TRADE_REVIEW: "claude-sonnet-5-5",
    Role.REFLECTION: "claude-sonnet-5-5",
    Role.DISTILLATION: "claude-opus-5-5",
    Role.PROPOSER: "claude-opus-5-6",
}
DEFAULT_PRICES: dict[str, ModelPrice] = {
    "claude-haiku-4-5-20251001": ModelPrice(input=Decimal(1), output=Decimal(5)),
    "claude-sonnet-5-5": ModelPrice(input=Decimal(2), output=Decimal(10)),
    "claude-opus-5-5": ModelPrice(
        input=Decimal(4), output=Decimal(20), cache_read_multiplier=Decimal("0.05")
    ),
    "claude-opus-5-6": ModelPrice(
        input=Decimal(4), output=Decimal(20), cache_read_multiplier=Decimal("0.05")
    ),
}
# Effort is sent as ``output_config.effort``; Haiku 4.5 does not support it.
DEFAULT_EFFORT: dict[Role, str | None] = {
    Role.COMMAND_PARSER: None,
    Role.HEADLINE_TAGGER: None,
    Role.DAILY_SUMMARY: None,
    Role.RESEARCH: None,
    Role.GUIDE: None,
    Role.RECAP: "low",
    Role.TRADE_REVIEW: "low",
    Role.REFLECTION: "low",
    Role.DISTILLATION: "medium",
    Role.PROPOSER: "medium",
}


class AiConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = False  # AI is opt-in: the customer supplies a key and turns it on
    models: dict[Role, str] = Field(default_factory=lambda: dict(DEFAULT_MODELS))
    effort: dict[Role, str | None] = Field(default_factory=lambda: dict(DEFAULT_EFFORT))
    prices: dict[str, ModelPrice] = Field(default_factory=lambda: dict(DEFAULT_PRICES))

    # trade reviewer
    review_strategies: frozenset[str] = frozenset()  # opt-in per strategy
    review_timeout: timedelta = timedelta(seconds=10)
    review_max_attempts: int = Field(default=2, ge=1, le=3)  # malformed twice -> skip the trade
    review_max_output_tokens: int = Field(default=1024, ge=256, le=4096)
    reduce_factor: Decimal = Decimal("0.5")  # "reduce" can only lower size
    min_approve_confidence: Decimal = Decimal("0.5")  # below this an approval becomes a reduction
    top_k_lessons: int = Field(default=8, ge=0, le=10)

    # budgets (per UTC day)
    daily_cost_cap_usd: Decimal = Decimal(5)
    daily_token_cap: int = Field(default=2_000_000, ge=1)
    soft_budget_fraction: Decimal = Decimal("0.8")  # past this only essential roles run

    @field_validator("reduce_factor", "min_approve_confidence", "soft_budget_fraction")
    @classmethod
    def _unit_interval(cls, v: Decimal) -> Decimal:
        if not Decimal(0) < v <= Decimal(1):
            raise ValueError("must be in (0, 1]")
        return v

    @field_validator("models")
    @classmethod
    def _models_complete(cls, v: dict[Role, str]) -> dict[Role, str]:
        missing = set(Role) - set(v)
        if missing:
            raise ValueError(f"no model configured for: {sorted(r.value for r in missing)}")
        if any(not name.strip() for name in v.values()):
            raise ValueError("model names must not be empty")
        return v

    def model_for(self, role: Role) -> str:
        return self.models[role]

    def price_for(self, model: str) -> ModelPrice:
        try:
            return self.prices[model]
        except KeyError:
            raise ValueError(f"no price configured for model {model!r}") from None

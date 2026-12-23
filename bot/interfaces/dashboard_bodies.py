"""Request bodies the dashboard's endpoints accept, and how their numbers are read.

Split out of ``bot.interfaces.dashboard``.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from bot.core.enums import Mode


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GoogleAppBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(max_length=200)
    verifier: str = Field(min_length=43, max_length=128)


class SignupBody(_Strict):
    user: str = Field(max_length=64)
    password: str = Field(max_length=256)


class SignupConfirmBody(_Strict):
    user: str = Field(max_length=64)
    code: str = Field(max_length=16)


class LoginBody(_Strict):
    user: str = Field(max_length=64)
    password: str = Field(max_length=256)
    code: str = Field(max_length=8)


class StrategyBody(_Strict):
    strategy_id: str = Field(max_length=64)


class ReasonBody(_Strict):
    reason: str = Field(default="from the dashboard", max_length=200)


class CodeBody(_Strict):
    code: str = Field(max_length=8)


class ScopeBody(_Strict):
    """Which accounts a kill-switch action covers: one account, every account at one broker, or all."""

    scope: Literal["account", "broker", "all"]
    target: str | None = Field(default=None, max_length=40)


class ArmBody(_Strict):
    code: str = Field(max_length=10)


class BrainUseBody(_Strict):
    provider: str = Field(max_length=20)


class IdeaBody(_Strict):
    id: str = Field(max_length=32)


class ApproveBody(IdeaBody):
    code: str = Field(max_length=10)


class BrainBody(_Strict):
    brain: str = Field(max_length=20)


class ChatBody(_Strict):
    text: str = Field(max_length=500)


class TicketBody(_Strict):
    instrument_key: str = Field(max_length=80)
    side: Literal["buy", "sell"]
    limit_price: str = Field(max_length=32)
    stop_price: str = Field(max_length=32)
    target_price: str | None = Field(default=None, max_length=32)
    accounts: list[str] = Field(max_length=40)


class TicketSendBody(_Strict):
    ticket_id: str = Field(max_length=40)
    code: str | None = Field(default=None, max_length=8)
    sequential: bool = False


class AccountEditBody(_Strict):
    display_name: str | None = Field(default=None, max_length=60)
    color: str | None = Field(default=None, max_length=12)
    routing_tags: list[str] | None = Field(default=None, max_length=20)


class AssignBody(_Strict):
    strategy_id: str = Field(max_length=64)
    weight: str | None = Field(default=None, max_length=8)  # empty or 0 removes the assignment


class DisableBody(_Strict):
    confirm_open_positions: bool = False


class KillBody(ScopeBody):
    action: Literal["freeze", "flatten"]
    reason: str = Field(default="from the dashboard", max_length=200)


class RearmScopeBody(ScopeBody, CodeBody):
    pass


class DrawdownBody(CodeBody):
    equity: str = Field(max_length=32)
    currency: str = Field(max_length=8)


class ModeBody(CodeBody):
    target: Mode
    flatten: bool = False
    confirm_open_positions: bool = False


class CloseBody(_Strict):
    adapter: str = Field(max_length=64)
    instrument_key: str = Field(max_length=80)
    fraction: str = Field(default="1", max_length=12)


class RejectBody(_Strict):
    reason: str = Field(min_length=1, max_length=200)


class ResolveBody(_Strict):
    adapter: str = Field(max_length=64)
    instrument_key: str = Field(max_length=80)


class ExportBody(_Strict):
    kind: str = Field(max_length=40)
    fmt: str = Field(default="csv", pattern="^(csv|json)$")


class LimitsBody(CodeBody):
    profile: str | None = Field(default=None, max_length=16)
    overrides: dict[str, Any] = Field(default_factory=dict, max_length=40)


class GuideBody(_Strict):
    question: str = Field(default="", max_length=400)
    kind: Literal["question", "recap"] = "question"
    event_seq: int | None = Field(default=None, ge=1)
    lang: str = Field(default="en", max_length=5)


class BrokerTestBody(CodeBody):
    adapter: str = Field(max_length=32)
    label: str = Field(default="", max_length=32)
    live: bool = False
    credentials: dict[str, str] = Field(default_factory=dict, max_length=20)


class BrokerConnectBody(_Strict):
    pending: str = Field(max_length=64)
    owner_attested: bool = False
    instruments: list[str] = Field(default_factory=list, max_length=200)


class BrainTestBody(CodeBody):
    provider: str = Field(max_length=16)
    model: str = Field(default="", max_length=100)
    base_url: str = Field(default="", max_length=200)
    api_key: str = Field(default="", max_length=4096)
    price: dict[str, str] | None = Field(default=None, max_length=2)


class BrainSaveBody(_Strict):
    pending: str = Field(max_length=64)
    account: str = Field(max_length=32)
    instruments: list[str] = Field(default_factory=list, max_length=20)
    timeframe: str = Field(default="1h", max_length=8)
    accepted_terms: bool = False


class RampBody(CodeBody):
    text: str = Field(max_length=500)


class AlertBody(_Strict):
    kind: str = Field(max_length=24)
    threshold: str = Field(max_length=24)
    instrument_key: str | None = Field(default=None, max_length=80)


class TextBody(_Strict):
    text: str = Field(min_length=1, max_length=500)


class QuestionBody(_Strict):
    question: str = Field(min_length=1, max_length=500)


class TokenBody(_Strict):
    token: str = Field(min_length=1, max_length=64)


class BacktestBody(StrategyBody):
    pass


def _decimal(text: str, what: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise HTTPException(400, f"{what} is not a number") from None
    if not value.is_finite():
        raise HTTPException(400, f"{what} is not a finite number")
    return value

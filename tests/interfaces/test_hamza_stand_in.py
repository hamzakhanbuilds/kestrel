"""OpenRouter stands in for Gemini: only for a trade, once per look, and never picked."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D

import pytest

from bot.ai.budget import MemoryUsageStore, TokenBudget
from bot.ai.client import LlmError, LlmQuota, LlmRequest, LlmResponse, Usage
from bot.ai.config import DEFAULT_MODELS, DEFAULT_PRICES, AiConfig, ModelPrice, Role
from bot.ai.gateway import AiGateway
from bot.ai.openrouter import FREE_ROUTER
from bot.ai.proposer import TradeProposer
from bot.ai.safety import Scrubber
from bot.interfaces.hamza import DeskRules, HamzaDesk
from bot.interfaces.hamza_agent import Brain
from bot.interfaces.service import ControlError
from tests.interfaces.test_hamza import IDEA, desk_for, paper_only, switch_on
from tests.interfaces.test_ticket import Env, env  # noqa: F401


class Model:
    """Answers every time with ``answer``, or raises it."""

    def __init__(self, answer: str | Exception, name: str, cost: str = "0") -> None:
        self.answer, self.name, self.cost, self.calls = answer, name, D(cost), 0

    async def complete(self, request: LlmRequest, *, timeout: float | None = None) -> LlmResponse:
        self.calls += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return LlmResponse(self.answer, self.name, Usage(10, 10), "stop", self.cost)


def brains_for(
    env: Env,  # noqa: F811
    main: Model,
    spare: Model,
    *,
    model: str = FREE_ROUTER,
    paid: bool = False,
) -> HamzaDesk:
    desk, _ = desk_for(env, rules=DeskRules())
    clock = env.plane.clock

    def brain(key: str, llm: Model, name: str, **extra: object) -> Brain:
        free = ModelPrice(input=D(0), output=D(0))
        cfg = AiConfig(
            enabled=True,
            models={**DEFAULT_MODELS, Role.PROPOSER: name},
            prices={**DEFAULT_PRICES, name: free},
        )
        gateway = AiGateway(llm, cfg, TokenBudget(cfg, MemoryUsageStore()), Scrubber(), clock)
        return Brain(key, key.title(), name, 10, TradeProposer(gateway), **extra)  # type: ignore[arg-type]

    desk.brains = {
        "gemini": brain("gemini", main, "gemini-test", fallback="openrouter"),
        "openrouter": brain("openrouter", spare, model, stand_in=True, paid=paid),
    }
    desk.proposer = desk.brains["gemini"].proposer  # type: ignore[assignment]
    desk._count_costs()
    return desk


def feed(desk: HamzaDesk) -> list[str]:
    return [f["text"] for f in desk.state()["feed"]]


async def look(desk: HamzaDesk, env: Env) -> None:  # noqa: F811
    env.plane.clock.advance(timedelta(minutes=11))  # type: ignore[attr-defined]
    await desk.think()


async def test_it_is_never_listed_or_picked_as_the_brain(env: Env) -> None:  # noqa: F811
    paper_only(env)
    desk = brains_for(env, Model(IDEA, "gemini-test"), Model(IDEA, "x"))
    assert [b["key"] for b in desk.state()["brains"]] == ["gemini"]
    with pytest.raises(ControlError):
        desk.set_brain("openrouter", by="owner", source="dashboard")


async def test_a_used_up_quota_asks_the_stand_in_and_leaves_gemini_alone(env: Env) -> None:  # noqa: F811
    paper_only(env)
    main = Model(LlmQuota("used up", daily=True), "gemini-test")
    spare = Model('{"action":"pass","reason":"Quiet."}', "some/model:free")
    desk = brains_for(env, main, spare)
    switch_on(desk)
    await desk.think()
    await look(desk, env)
    assert main.calls == 1 and spare.calls == 2
    assert any("some/model:free" in text for text in feed(desk))  # the model that really answered
    assert desk.report()["ai_by_model"]["some/model:free"]["calls"] == 2


async def test_both_used_up_means_no_retries_and_one_line(env: Env) -> None:  # noqa: F811
    paper_only(env)
    main = Model(LlmQuota("used up", daily=True), "gemini-test")
    spare = Model(LlmQuota("used up", retry_after=7200), "x")
    desk = brains_for(env, main, spare)
    switch_on(desk)
    await desk.think()
    await look(desk, env)
    await look(desk, env)
    assert main.calls == 1 and spare.calls == 1 and env.rig.broker_orders() == []
    assert sum("so no new trades" in text for text in feed(desk)) == 1


async def test_an_error_gets_one_stand_in_and_the_journal_names_it(env: Env) -> None:  # noqa: F811
    paper_only(env)
    main, spare = Model(LlmError("down"), "gemini-test"), Model(IDEA, "other/model:free")
    desk = brains_for(env, main, spare)
    switch_on(desk)
    await desk.think()
    assert main.calls == 1 and spare.calls == 1
    assert desk.journal_entries()[0]["model"] == "other/model:free"


async def test_a_paid_stand_in_stops_at_the_daily_cap(env: Env) -> None:  # noqa: F811
    paper_only(env)
    main = Model(LlmError("down"), "gemini-test")
    spare = Model('{"action":"pass","reason":"Quiet."}', "some/model", cost="6")
    desk = brains_for(env, main, spare, model="some/model", paid=True)
    switch_on(desk)
    await desk.think()
    await look(desk, env)
    assert spare.calls == 1 and desk.report()["ai_cost_usd"] == D(6)


async def test_the_random_router_cannot_be_backtested(env: Env) -> None:  # noqa: F811
    desk = brains_for(env, Model(IDEA, "gemini-test"), Model(IDEA, "x"))
    desk.gate = desk.backtester = object()  # type: ignore[assignment]
    with pytest.raises(ControlError, match="different model each time"):
        desk.start_backtest(by="owner", source="dashboard", stand_in=True)

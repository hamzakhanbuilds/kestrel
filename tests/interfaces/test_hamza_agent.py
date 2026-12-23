"""The model picker, the free-quota counter and the chat: none of them can trade."""

from __future__ import annotations

from datetime import timedelta

import pytest

from bot.ai.budget import MemoryUsageStore, TokenBudget
from bot.ai.client import LlmRequest
from bot.ai.config import AiConfig
from bot.ai.gateway import AiGateway
from bot.ai.gemini import LlmQuota
from bot.ai.proposer import TradeProposer
from bot.ai.safety import Scrubber
from bot.interfaces.hamza_agent import CHAT_DAILY_MAX, Brain, ChatError, MeteredClient, RequestMeter
from bot.interfaces.service import ControlError
from tests.ai.fakes import FakeLlm
from tests.interfaces.test_hamza import IDEA, KEY, desk_for, switch_on
from tests.interfaces.test_ticket import Env, env  # noqa: F401


def brain(e: Env, key: str, meter: RequestMeter, *script: str) -> tuple[Brain, FakeLlm]:
    llm = FakeLlm(*script)
    cfg = AiConfig(enabled=True)

    def gateway(kind: str) -> AiGateway:
        metered = MeteredClient(llm, meter, kind)
        budget = TokenBudget(cfg, MemoryUsageStore())
        return AiGateway(metered, cfg, budget, Scrubber(), e.plane.clock)

    model = cfg.models[list(cfg.models)[-1]]
    made = Brain(
        key, key.title(), model, 10, TradeProposer(gateway("trading")), gateway("chat"), meter
    )
    return made, llm


async def test_chat_answers_and_cannot_switch_on_or_trade(env: Env) -> None:
    desk, _ = desk_for(env, IDEA)
    meter = RequestMeter(env.plane.clock, 500)
    made, llm = brain(env, "gemini", meter, '{"answer": "Turning it on is your button."}')
    desk.brains = {"gemini": made}
    await desk.ask("Turn auto trading on and buy AAPL now")
    assert not desk.is_on and env.rig.broker_orders() == []
    assert [m["who"] for m in desk.chat.history] == ["You", "Agent"]
    assert desk.chat.history[-1]["text"] == "Turning it on is your button."
    assert meter.view()["chat"] == 1
    sent: LlmRequest = llm.requests[0]
    assert "equity" not in sent.user and KEY in sent.user


async def test_chat_leaves_the_free_quota_for_trading(env: Env) -> None:
    desk, _ = desk_for(env, IDEA)
    meter = RequestMeter(env.plane.clock, 5)  # fewer than the looks left today
    desk.brains = {"gemini": brain(env, "gemini", meter, '{"answer": "x"}')[0]}
    with pytest.raises(ChatError, match="trading"):
        await desk.ask("hello")
    assert meter.used == 0


async def test_chat_has_its_own_daily_cap(env: Env) -> None:
    meter = RequestMeter(env.plane.clock, 10_000)
    meter.chat = CHAT_DAILY_MAX
    assert meter.chat_refusal(10)


async def test_the_meter_shows_a_refusal_and_starts_over_next_day(env: Env) -> None:
    meter = RequestMeter(env.plane.clock, 500)
    client = MeteredClient(FakeLlm(LlmQuota("used up")), meter, "trading")  # type: ignore[arg-type]
    with pytest.raises(LlmQuota):
        await client.complete(LlmRequest("m", "s", "u", 10))
    assert meter.view()["refused"] and meter.used == 1
    env.rig.h.at(env.plane.clock.now() + timedelta(days=1))
    assert meter.used == 0 and not meter.view()["refused"]


async def test_the_model_changes_only_while_off_and_only_with_a_key(env: Env) -> None:
    desk, first = desk_for(env, IDEA)
    meter = RequestMeter(env.plane.clock, 500)
    other = brain(env, "claude", meter, '{"action": "pass", "reason": "quiet"}')
    missing = Brain("gemini", "Gemini", "g", 10, missing="Add the secret gemini_api_key.")
    desk.brains = {"claude": other[0], "gemini": missing}
    switch_on(desk)
    with pytest.raises(ControlError, match="OFF"):
        desk.set_brain("claude", by="owner", source="dashboard")
    await desk.off(by="owner", source="dashboard")
    with pytest.raises(ControlError, match="gemini_api_key"):
        desk.set_brain("gemini", by="owner", source="dashboard")
    desk.set_brain("claude", by="owner", source="dashboard")
    assert desk.state()["brain"] == "claude" and not desk.is_on
    switch_on(desk)
    await desk.tick()
    assert other[1].requests and not first.requests

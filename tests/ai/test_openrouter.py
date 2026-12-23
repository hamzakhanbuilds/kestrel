"""The OpenRouter client: what is sent, which model is reported, and what counts as a failure."""

from __future__ import annotations

import json
from decimal import Decimal as D
from typing import Any

import httpx
import pytest

from bot.ai.client import LlmError, LlmQuota, LlmRequest
from bot.ai.openrouter import FREE_ROUTER, OpenRouterClient

ANSWER: dict[str, Any] = {
    "model": "some/model:free",
    "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "cost": 0},
}


def client_for(
    status: int, body: Any, headers: dict[str, str] | None = None
) -> tuple[OpenRouterClient, list[httpx.Request]]:
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, json=body, headers=headers)

    http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    return OpenRouterClient(lambda: "or-key", http=http), sent


def ask(model: str = FREE_ROUTER) -> LlmRequest:
    return LlmRequest(model, "rules", "prices", 100)


async def test_it_reports_the_model_that_really_answered_and_never_pays_for_a_free_one() -> None:
    client, sent = client_for(200, ANSWER)
    out = await client.complete(ask())
    assert out.model == "some/model:free" and out.cost_usd == 0 and out.usage.total == 120
    body = json.loads(sent[0].content)
    assert body["provider"] == {"max_price": {"prompt": 0, "completion": 0}}
    assert sent[0].headers["Authorization"] == "Bearer or-key" and "or-key" not in str(sent[0].url)


@pytest.mark.parametrize(("usage", "cost"), [({"cost": 0.0123}, D("0.0123")), ({}, D("0.00175"))])
async def test_a_paid_answer_is_counted_even_without_a_stated_cost(
    usage: dict[str, Any], cost: D
) -> None:
    body = {**ANSWER, "usage": {"prompt_tokens": 100, "completion_tokens": 50, **usage}}
    client, sent = client_for(200, body)
    assert (await client.complete(ask("some/model"))).cost_usd == cost
    assert "provider" not in json.loads(sent[0].content)


@pytest.mark.parametrize(
    ("status", "body"),
    [(429, {"error": {}}), (402, {"error": {}}), (200, {"error": {"code": 429}})],
)
async def test_a_used_up_limit_is_one_request_and_a_quota_error(status: int, body: Any) -> None:
    client, sent = client_for(status, body, {"Retry-After": "90"})
    with pytest.raises(LlmQuota) as error:
        await client.complete(ask())
    assert len(sent) == 1
    assert error.value.retry_after == (None if status == 402 else 90)


@pytest.mark.parametrize(("status", "body"), [(500, {}), (200, {"choices": []}), (200, [1])])
async def test_a_broken_answer_is_an_error(status: int, body: Any) -> None:
    client, _ = client_for(status, body)
    with pytest.raises(LlmError):
        await client.complete(ask())


async def test_a_cut_off_answer_still_reports_what_it_used() -> None:
    cut = {**ANSWER, "choices": [{"finish_reason": "length", "message": {"content": "{"}}]}
    client, _ = client_for(200, cut)
    with pytest.raises(LlmError) as error:
        await client.complete(ask())
    assert error.value.billed is not None and error.value.billed.usage.total == 120

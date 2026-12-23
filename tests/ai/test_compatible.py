"""The bring-your-own-key clients: the request sent, the price put on each answer, and failures."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import httpx
import pytest

from bot.ai.client import LlmError, LlmQuota, LlmRequest
from bot.ai.compatible import CompatibleClient
from bot.ai.config import ModelPrice
from bot.ai.providers import check_base_url, check_model, read_price
from bot.interfaces.hamza_guard import PricedClient

REQUEST = LlmRequest("some-model", "system", "user", 500)
PRICE = ModelPrice(input=Decimal(2), output=Decimal(10))


def client(
    status: int = 200, finish: str = "stop", seen: list[Any] | None = None, **kw: Any
) -> CompatibleClient:
    def answer(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "bad key sk-echoed"}})
        return httpx.Response(
            200,
            json={
                "model": "some-model-2026",
                "choices": [{"finish_reason": finish, "message": {"content": '{"ok": true}'}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
            },
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    return CompatibleClient(lambda: "k-123456", http=http, **kw)


async def test_openai_and_other_services_get_the_limit_under_their_own_name() -> None:
    seen: list[Any] = []
    await client(seen=seen).complete(REQUEST)
    await client(seen=seen, base_url="http://localhost:11434/v1/").complete(REQUEST)
    first, second = (json.loads(r.content) for r in seen)
    assert str(seen[0].url) == "https://api.openai.com/v1/chat/completions"
    assert first["max_completion_tokens"] == 500 and "max_tokens" not in first
    assert str(seen[1].url) == "http://localhost:11434/v1/chat/completions"
    assert second["max_tokens"] == 500
    assert seen[0].headers["authorization"] == "Bearer k-123456"


async def test_an_unknown_model_name_in_the_answer_still_gets_a_price() -> None:
    answer = await PricedClient(client(), PRICE).complete(REQUEST)
    assert answer.model == "some-model-2026"
    assert answer.cost_usd == Decimal("0.003")


async def test_a_cut_off_answer_fails_but_is_still_charged() -> None:
    with pytest.raises(LlmError) as failed:
        await PricedClient(client(finish="length"), PRICE).complete(REQUEST)
    assert failed.value.billed is not None and failed.value.billed.cost_usd == Decimal("0.003")


@pytest.mark.parametrize(("status", "kind"), [(401, LlmError), (429, LlmQuota)])
async def test_a_refused_call_never_repeats_what_the_service_said(
    status: int, kind: type[LlmError]
) -> None:
    with pytest.raises(kind) as failed:
        await client(status).complete(REQUEST)
    assert "sk-echoed" not in str(failed.value)


@pytest.mark.parametrize(
    "url",
    ["https://api.example.com/v1", "http://localhost:11434/v1", "http://192.168.1.5:8000/v1"],
)
def test_allowed_addresses(url: str) -> None:
    assert check_base_url(url + "/") == url


@pytest.mark.parametrize(
    "url",
    [
        "http://api.example.com/v1",
        "http://8.8.8.8/v1",
        "ftp://localhost/v1",
        "https://user:pw@example.com/v1",
        "https://example.com/v1?key=1",
        "example.com/v1",
    ],
)
def test_refused_addresses(url: str) -> None:
    with pytest.raises(ValueError, match=r"https|address"):
        check_base_url(url)


def test_model_names_and_prices_are_checked() -> None:
    assert check_model(" meta-llama/llama-3:free ") == "meta-llama/llama-3:free"
    for bad in ("", "two words", "../x", "a?b"):
        with pytest.raises(ValueError, match="model name"):
            check_model(bad)
    assert read_price(None) is None
    assert read_price({"input": "0", "output": "0"}) == ModelPrice(
        input=Decimal(0), output=Decimal(0)
    )
    for bad_price in (
        {"input": "1"},
        {"input": "-1", "output": "1"},
        {"input": "x", "output": "1"},
    ):
        with pytest.raises(ValueError, match="price"):
            read_price(bad_price)

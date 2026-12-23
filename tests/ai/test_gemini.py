"""The Gemini client, against a fake HTTP transport: nothing here calls Google."""

from __future__ import annotations

import json

import httpx
import pytest

from bot.ai.client import LlmError, LlmRequest
from bot.ai.gemini import GeminiClient, LlmQuota

ASK = LlmRequest("gemini-3.5-flash-lite", "rules", "prices", 8000, effort="medium")


def client(status: int, body: object, seen: list[httpx.Request] | None = None) -> GeminiClient:
    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(status, json=body)

    return GeminiClient(
        lambda: "k-123", http=httpx.AsyncClient(transport=httpx.MockTransport(handle))
    )


def answer(finish: str = "STOP") -> dict[str, object]:
    parts = [{"text": "thinking", "thought": True}, {"text": '{"action": "pass"}'}]
    return {
        "candidates": [{"content": {"parts": parts}, "finishReason": finish}],
        "usageMetadata": {
            "promptTokenCount": 10,
            "candidatesTokenCount": 3,
            "thoughtsTokenCount": 4,
        },
        "modelVersion": "gemini-3.5-flash-lite",
    }


async def test_it_sends_the_key_in_a_header_and_reads_the_answer() -> None:
    seen: list[httpx.Request] = []
    out = await client(200, answer(), seen).complete(ASK)
    assert out.text == '{"action": "pass"}' and out.model == "gemini-3.5-flash-lite"
    assert (out.usage.input_tokens, out.usage.output_tokens) == (10, 7)
    assert seen[0].headers["x-goog-api-key"] == "k-123" and "k-123" not in str(seen[0].url)
    sent = json.loads(seen[0].content)
    assert sent["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "medium"}


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (429, {}, LlmQuota),
        (500, {}, LlmError),
        (200, {"promptFeedback": {"blockReason": "X"}}, LlmError),
        (200, answer("MAX_TOKENS"), LlmError),
    ],
)
async def test_every_failure_is_an_error(status: int, body: object, error: type[Exception]) -> None:
    with pytest.raises(error):
        await client(status, body).complete(ASK)

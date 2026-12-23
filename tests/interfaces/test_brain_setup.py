"""Choosing your own model from the dashboard: the test that saves nothing, the guarded save, and
the rule that a key never appears in an answer, an error, the journal or config.yaml."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from bot.ai.client import LlmError, LlmRequest, LlmResponse, Usage
from bot.core.secrets import Secret
from bot.interfaces.brain_setup import BrainSetup, SetupError
from tests.interfaces.test_dashboard import build
from tests.interfaces.test_ticket import Env, env  # noqa: F401

KEY = "sk-test-VALUE-9876543210"
CONFIG = {
    "mode": "paper",
    "brokers": [{"name": "binance-paper", "adapter": "ccxt", "instruments": ["BINANCE:BTC/USDT"]}],
}
SAVE = {
    "account": "binance-paper",
    "instruments": ["BINANCE:BTC/USDT"],
    "timeframe": "1h",
    "accepted_terms": True,
}


class Rig:
    def __init__(
        self, tmp: Path, config: dict[str, Any] | None = None, *, live: bool = False
    ) -> None:
        self.path = tmp / "config.yaml"
        self.path.write_text(yaml.safe_dump(config or CONFIG))
        self.secrets: dict[str, str] = {}
        self.sent: list[tuple[str, str | None, str, str]] = []
        self.now = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
        self.fail: str | None = None
        self.answer = '{"ok": true}'
        self.kind = ""
        self.applied = 0
        self.busy = ""
        self.setup = BrainSetup(
            config_path=self.path,
            write_secret=self.secrets.__setitem__,
            read_secret=lambda n: Secret(self.secrets[n]) if n in self.secrets else None,
            now=lambda: self.now,
            client_for=self._client,
            blocked=lambda: self.busy,
            apply=self._applied if live else None,
        )

    def _applied(self) -> None:
        self.applied += 1

    def _client(self, provider: str, key: Secret | None, base_url: str) -> Any:
        rig = self

        class Probe:
            async def complete(
                self, request: LlmRequest, *, timeout: float | None = None
            ) -> LlmResponse:
                rig.sent.append((provider, key.reveal() if key else None, base_url, request.model))
                if rig.fail:
                    raise LlmError(rig.fail, kind=rig.kind)
                return LlmResponse(rig.answer, request.model, Usage(1, 1))

        return Probe()

    async def tested(self, **over: Any) -> dict[str, Any]:
        form = {"user": "owner", "provider": "openai", "model": "some-model", "api_key": KEY}
        return await self.setup.test(**{**form, **over})

    def config(self) -> dict[str, Any]:
        return yaml.safe_load(self.path.read_text())


async def test_a_test_saves_nothing_and_a_save_keeps_the_key_out_of_the_config(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path)
    result = await rig.tested(price={"input": "1", "output": "2"})
    assert result["ok"] and rig.secrets == {} and rig.config() == CONFIG
    assert rig.setup.save(user="owner", pending=result["pending"], **SAVE)["restart_needed"]
    assert rig.secrets == {"openai_api_key": KEY}
    assert KEY not in rig.path.read_text()
    ai = rig.config()["ai"]
    assert ai == {
        "enabled": True,
        "hamza": {
            "brain": "openai",
            "model": "some-model",
            "instruments": ["BINANCE:BTC/USDT"],
            "account": "binance-paper",
            "timeframe": "1h",
            "price_per_million": {"input": "1", "output": "2"},
            "connected": {
                "openai": {
                    "model": "some-model",
                    "price_per_million": {"input": "1", "output": "2"},
                }
            },
        },
    }
    assert rig.config()["mode"] == "paper" and "live" not in ai["hamza"]
    assert KEY not in json.dumps(rig.setup.options())
    with pytest.raises(SetupError, match="expired"):  # one save per test
        rig.setup.save(user="owner", pending=result["pending"], **SAVE)


async def test_a_refused_key_is_never_repeated(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.fail = f"refused {KEY}"
    result = await rig.tested()
    assert not result["ok"] and result["pending"] is None
    assert KEY not in json.dumps(result)


async def test_an_answer_the_desk_cannot_read_is_said(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.answer = "Sure! I am ready."
    result = await rig.tested()
    assert result["ok"] and "may be ignored" in result["detail"]


async def test_a_save_needs_the_same_person_a_fresh_test_and_the_terms(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    token = (await rig.tested())["pending"]
    with pytest.raises(SetupError, match="terms"):
        rig.setup.save(user="owner", pending=token, **{**SAVE, "accepted_terms": False})
    with pytest.raises(SetupError, match="expired"):
        rig.setup.save(user="someone-else", pending=token, **SAVE)
    for wrong in ({"account": "nope"}, {"instruments": []}, {"timeframe": "7s"}):
        with pytest.raises(SetupError):
            rig.setup.save(user="owner", pending=token, **{**SAVE, **wrong})
    rig.now += timedelta(minutes=11)
    with pytest.raises(SetupError, match="expired"):
        rig.setup.save(user="owner", pending=token, **SAVE)
    assert rig.secrets == {} and rig.config() == CONFIG


async def test_a_stored_key_is_not_sent_to_a_new_address(tmp_path: Path) -> None:
    desk = {"brain": "custom", "model": "m", "base_url": "https://first.example/v1"}
    rig = Rig(tmp_path, {**CONFIG, "ai": {"enabled": True, "hamza": desk}})
    rig.secrets["custom_ai_api_key"] = KEY
    form = {"provider": "custom", "api_key": ""}
    await rig.tested(**form, base_url="https://first.example/v1")
    other = await rig.tested(**form, base_url="https://second.example/v1")
    assert [sent[1] for sent in rig.sent] == [KEY, None]
    with pytest.raises(SetupError, match="another address"):
        rig.setup.save(user="owner", pending=other["pending"], **SAVE)


async def test_saving_cannot_point_real_money_at_another_account(tmp_path: Path) -> None:
    desk = {"brain": "gemini", "live": True, "account": "binance-live"}
    rig = Rig(tmp_path, {**CONFIG, "ai": {"enabled": True, "hamza": desk}})
    token = (await rig.tested())["pending"]
    with pytest.raises(SetupError, match="another account"):
        rig.setup.save(user="owner", pending=token, **SAVE)


@pytest.mark.parametrize(
    "over",
    [
        {"provider": "nobody"},
        {"model": "two words"},
        {"api_key": ""},
        {"provider": "custom", "base_url": "http://example.com/v1"},
    ],
)
async def test_a_bad_form_is_refused_before_anything_is_sent(
    tmp_path: Path, over: dict[str, Any]
) -> None:
    rig = Rig(tmp_path)
    with pytest.raises(SetupError):
        await rig.tested(**over)
    assert rig.sent == []


def test_the_dashboard_asks_for_a_sign_in_and_a_code(env: Env, tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    site = build(env.plane, tmp_path, require_https=False, brain_setup=rig.setup)
    body = {"provider": "openai", "model": "m", "api_key": KEY, "code": "000000"}
    assert site.client.get("/api/brain").status_code == 401
    assert site.client.post("/api/brain/test", json=body).status_code == 401
    site.login()
    assert site.client.get("/api/brain").json()["current"]["enabled"] is False
    refused = site.post("/api/brain/test", body)
    assert refused.status_code >= 400 and rig.sent == [] and KEY not in refused.text
    env.plane.clock.advance(timedelta(seconds=31))  # type: ignore[attr-defined]
    tested = site.post("/api/brain/test", {**body, "code": site.code()})
    assert tested.json()["ok"] and KEY not in tested.text
    saved = site.post("/api/brain/save", {"pending": tested.json()["pending"], **SAVE})
    assert saved.json() == {"saved": True, "restart_needed": True}
    events = json.dumps([e.payload for e in env.plane.journal.events(limit=None)], default=str)
    assert KEY not in events
    site.client.close()


# ------------------------------------------------------------------ for someone who is not technical
@pytest.mark.parametrize(
    ("provider", "typed", "why"),
    [
        ("claude", "cd ~/dev/work && keyring set trading-bot anthropic_api_key", "copied command"),
        ("claude", "sk-or-v1-0123456789abcdef0123", "for OpenRouter"),
        ("openai", "sk-" + "ant-api03-0123456789abcdef", "for Anthropic Claude"),
        ("xai", "sk-0123456789abcdef0123456789", "for OpenAI"),
        ("gemini", "hello-this-is-not-a-key-at-all", "starts with AIza or AQ."),
        ("claude", "sk-" + "ant-", "too long or too short"),
    ],
)
async def test_what_is_clearly_not_the_key_is_never_sent(
    tmp_path: Path, provider: str, typed: str, why: str
) -> None:
    rig = Rig(tmp_path)
    with pytest.raises(SetupError, match=why):
        await rig.tested(provider=provider, api_key=typed)
    assert rig.sent == [] and rig.secrets == {}


async def test_no_credit_is_said_plainly_with_the_billing_page(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.fail, rig.kind = "BadRequestError: your credit balance is too low", "billing"
    result = await rig.tested(
        provider="claude", model="", api_key="sk-" + "ant-0123456789abcdefghij"
    )
    assert "no credit" in result["detail"] and "BadRequest" not in result["detail"]
    assert result["link"] == "https://platform.claude.com/settings/billing"


async def connect(rig: Rig, **over: Any) -> dict[str, Any]:
    result = await rig.tested(**over)
    assert result["ok"], result
    return rig.setup.save(user="owner", pending=result["pending"], **SAVE)


async def test_switching_back_needs_no_key_and_no_restart(tmp_path: Path) -> None:
    rig = Rig(tmp_path, live=True)
    assert not (await connect(rig))["restart_needed"]
    await connect(rig, provider="xai", api_key="xai-0123456789abcdefghij", model="grok-x")
    sent = len(rig.sent)
    assert not rig.setup.use(user="owner", provider="openai")["restart_needed"]
    desk = rig.config()["ai"]["hamza"]
    assert (desk["brain"], desk["model"]) == ("openai", "some-model")
    assert set(desk["connected"]) == {"openai", "xai"} and rig.applied == 3
    assert len(rig.sent) == sent  # nothing was asked of anyone
    with pytest.raises(SetupError, match="Connect"):
        rig.setup.use(user="owner", provider="openrouter")


async def test_the_model_cannot_change_while_the_desk_is_on(tmp_path: Path) -> None:
    rig = Rig(tmp_path, live=True)
    await connect(rig)
    token = (await rig.tested(provider="xai", api_key="xai-0123456789abcdefghij"))["pending"]
    before = rig.path.read_text()
    rig.busy = "turn auto trading OFF before changing the model"
    with pytest.raises(SetupError, match="OFF"):
        rig.setup.save(user="owner", pending=token, **SAVE)
    with pytest.raises(SetupError, match="OFF"):
        rig.setup.use(user="owner", provider="openai")
    assert rig.path.read_text() == before and "xai_api_key" not in rig.secrets


async def test_claude_code_needs_no_key_and_carries_the_warning(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    await connect(rig, provider="claude_code", model="", api_key="")
    assert rig.secrets == {} and rig.config()["ai"]["hamza"]["brain"] == "claude_code"
    found = {p["key"]: p for p in rig.setup.options()["providers"]}
    assert "buy or sell securities" in found["claude_code"]["terms"]


async def test_a_model_on_this_computer_is_found_and_connected(tmp_path: Path) -> None:
    rig = Rig(tmp_path)

    async def offered(url: str) -> list[str]:
        return ["llama-small"] if ":11434" in url else []

    rig.setup._local_models = offered  # noqa: SLF001
    (found,) = await rig.setup.local_models()
    assert found["name"] == "Ollama" and found["models"] == ["llama-small"]
    await connect(
        rig, provider="local", model="llama-small", base_url=found["base_url"], api_key=""
    )
    assert rig.config()["ai"]["hamza"]["base_url"] == "http://localhost:11434/v1"


async def test_a_brain_can_be_connected_before_any_broker(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"mode": "paper"}, live=True)
    token = (await rig.tested())["pending"]
    nothing = {"account": "", "instruments": [], "timeframe": "", "accepted_terms": True}
    done = rig.setup.save(user="owner", pending=token, **nothing)
    assert done["needs_broker"] and rig.applied == 0
    ai = rig.config()["ai"]
    assert "enabled" not in ai and "account" not in ai["hamza"]
    now = rig.setup.options()["current"]
    assert now["chosen"] and not now["enabled"]

    broker = {"name": "practice", "instruments": ["BINANCE:BTC/USDT"]}
    rig.path.write_text(yaml.safe_dump({**rig.config(), "brokers": [broker]}))
    assert not rig.setup.use(user="owner", provider=ai["hamza"]["brain"]).get("needs_broker")
    ai = rig.config()["ai"]
    assert ai["enabled"] and ai["hamza"]["account"] == "practice"
    assert ai["hamza"]["instruments"] == ["BINANCE:BTC/USDT"]
    assert rig.applied == 1 and "live" not in ai["hamza"]

"""The Hamza desk: the AI suggests, the real Risk Engine checks, a person approves, PAPER only."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.ai.budget import MemoryUsageStore, TokenBudget
from bot.ai.config import AiConfig
from bot.ai.gateway import AiGateway
from bot.ai.proposer import ProposalInput, TradeProposer
from bot.ai.safety import Scrubber
from bot.core.enums import Mode
from bot.interfaces.hamza import PROPOSAL_TTL, HamzaDesk
from bot.interfaces.service import ControlError
from tests.ai.fakes import FakeLlm
from tests.interfaces.test_dashboard import build
from tests.interfaces.test_ticket import Env, env, make_live  # noqa: F401
from tests.oms.rig import ADAPTER
from tests.runtime.conftest import bar_at

KEY = "XNAS:AAPL"
IDEA = json.dumps(
    {
        "action": "propose",
        "reason": "Held the same level twice.",
        "side": "buy",
        "entry": 189.35,
        "stop": 180.35,
        "target": 210,
    }
)


def desk_for(e: Env, *script: str) -> tuple[HamzaDesk, FakeLlm]:
    llm = FakeLlm(*script)
    config = AiConfig(enabled=True)
    clock = e.plane.clock
    gateway = AiGateway(llm, config, TokenBudget(config, MemoryUsageStore()), Scrubber(), clock)

    async def market(key: str, account: str) -> ProposalInput:
        return ProposalInput(key, D("189.25"), D("189.30"), D("189.28"), [bar_at(1), bar_at(2)])

    desk = HamzaDesk(
        plane=e.plane,
        proposer=TradeProposer(gateway),
        market=market,
        instruments=[KEY],
        account=ADAPTER,
    )
    e.plane.hamza = desk
    return desk, llm


def paper_only(e: Env) -> None:
    if e.plane.current_mode() is not Mode.PAPER:  # pragma: no cover - the fixture is paper
        pytest.skip("needs the paper fixture")


async def test_an_idea_waits_for_a_person_and_nothing_is_sent_until_they_approve(env: Env) -> None:
    paper_only(env)
    desk, llm = desk_for(env, IDEA)
    await desk.think()
    assert llm.requests[0].model == "claude-opus-5-6"
    idea = desk.state()["proposal"]
    assert idea["quantity"] == "55" and D(idea["risk_at_stop"]) > 0  # sized by the Risk Engine
    assert env.rig.broker_orders() == []
    await desk.think()  # one at a time: no second call to the model
    assert len(llm.requests) == 1
    result = await desk.approve(idea["id"], by="owner", source="dashboard")
    assert result["legs"][0]["outcome"] == "filled"
    held = desk.state()["positions"][0]
    assert held["instrument"] == KEY and held["stop_price"] == D("180.35")
    with pytest.raises(ControlError, match="gone"):
        await desk.approve(idea["id"], by="owner", source="dashboard")


@pytest.mark.parametrize(
    "answer",
    [
        '{"action": "pass", "reason": "nothing here"}',
        "buy everything",
        IDEA.replace('"target": 210', '"target": 100'),  # target on the losing side
        IDEA[:-1] + ', "quantity": 1000}',  # the model may not choose a size
    ],
)
async def test_a_pass_or_a_bad_answer_leaves_nothing_to_approve(env: Env, answer: str) -> None:
    paper_only(env)
    desk, _ = desk_for(env, answer)
    await desk.think()
    assert desk.state()["proposal"] is None and env.rig.broker_orders() == []
    assert desk.state()["feed"]


async def test_the_risk_engine_refusal_is_shown_and_cannot_be_approved(env: Env) -> None:
    paper_only(env)
    env.equities = ("10", "10")
    desk, _ = desk_for(env, IDEA)
    await desk.think()
    state = desk.state()
    assert state["proposal"] is None and state["feed"][0]["who"] == "Risk Engine"


async def test_the_risk_engine_checks_again_at_approval(env: Env) -> None:
    paper_only(env)
    desk, _ = desk_for(env, IDEA)
    await desk.think()
    idea = desk.state()["proposal"]
    env.equities = ("10", "10")
    with pytest.raises(ControlError, match="nothing was sent"):
        await desk.approve(idea["id"], by="owner", source="dashboard")
    assert env.rig.broker_orders() == []


async def test_a_live_bot_gets_no_ideas_and_sends_nothing(env: Env) -> None:
    paper_only(env)
    desk, llm = desk_for(env, IDEA)
    await desk.think()
    idea = desk.state()["proposal"]
    make_live(env)
    env.plane.modes._store.load = lambda: SimpleNamespace(mode=Mode.LIVE)  # type: ignore  # noqa: SLF001
    assert env.plane.current_mode() is Mode.LIVE
    with pytest.raises(ControlError, match="live mode"):
        await desk.approve(idea["id"], by="owner", source="dashboard")
    assert env.rig.broker_orders() == []


async def test_the_kill_switch_stops_the_desk(env: Env) -> None:
    paper_only(env)
    desk, llm = desk_for(env, IDEA, IDEA)
    await desk.think()
    idea = desk.state()["proposal"]
    await env.plane.freeze(by="owner", source="dashboard", reason="test")
    with pytest.raises(ControlError, match="kill switch"):
        await desk.approve(idea["id"], by="owner", source="dashboard")
    assert env.rig.broker_orders() == [] and desk.state()["blocked"]


async def test_an_old_idea_expires(env: Env) -> None:
    paper_only(env)
    desk, _ = desk_for(env, IDEA)
    await desk.think()
    idea = desk.state()["proposal"]
    env.rig.h.at(env.rig.h.clock.now() + PROPOSAL_TTL + timedelta(seconds=1))
    with pytest.raises(ControlError, match="expired"):
        await desk.approve(idea["id"], by="owner", source="dashboard")


async def test_the_screen_needs_a_sign_in_and_approve_needs_the_csrf_token(
    env: Env, tmp_path: Path
) -> None:
    paper_only(env)
    desk, _ = desk_for(env, IDEA)
    await desk.think()
    site = build(env.plane, tmp_path)
    assert site.client.get("/hamza").status_code == 200
    assert site.client.get("/api/hamza").status_code == 401
    assert site.client.post("/api/hamza/approve", json={"idea_id": "H-1"}).status_code == 401
    assert site.login().status_code == 200
    body = {"idea_id": site.client.get("/api/hamza").json()["proposal"]["id"]}
    assert site.client.post("/api/hamza/approve", json=body).status_code == 403
    assert env.rig.broker_orders() == []

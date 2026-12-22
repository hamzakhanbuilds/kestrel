"""The Hamza desk: the AI suggests, the real Risk Engine checks, a person approves, PAPER only."""

from __future__ import annotations

import json
from dataclasses import replace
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
from bot.interfaces.hamza import PROPOSAL_TTL, HamzaDesk, live_loss_limit
from bot.interfaces.service import ControlError
from tests.ai.fakes import FakeLlm
from tests.interfaces.conftest import GOOD_CODE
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


# ---------------------------------------------------------------------- live (simulated brokers only)
def live_desk(env: Env, *script: str, limit: str = "2") -> tuple[HamzaDesk, FakeLlm]:
    """The desk with live allowed, the bot in LIVE mode and the accounts recorded as LIVE."""
    desk, llm = desk_for(env, *script)
    desk.live_loss_limit_pct = D(limit)
    make_live(env)
    env.plane.modes._store.load = lambda: SimpleNamespace(mode=Mode.LIVE, changed_at=None)  # type: ignore  # noqa: SLF001
    return desk, llm


async def test_live_stays_off_until_a_person_arms_it(env: Env) -> None:
    desk, llm = live_desk(env, IDEA)
    await desk.think()
    state = desk.state()
    assert llm.requests == [] and state["proposal"] is None
    assert state["armed"] is False and state["can_arm"] is True
    with pytest.raises(ControlError, match="2FA"):
        desk.arm("000000", by="owner", source="dashboard")
    assert desk.state()["armed"] is False
    desk.arm(GOOD_CODE, by="owner", source="dashboard")
    await desk.think()
    assert desk.state()["armed"] is True and desk.state()["proposal"]
    assert env.rig.broker_orders() == []  # armed still means: a person approves each trade


async def test_each_live_trade_needs_the_persons_code(env: Env) -> None:
    desk, _ = live_desk(env, IDEA)
    desk.arm(GOOD_CODE, by="owner", source="dashboard")
    await desk.think()
    idea_id = desk.state()["proposal"]["id"]
    with pytest.raises(ControlError, match="authenticator code"):
        await desk.approve(idea_id, by="owner", source="dashboard")
    assert env.rig.broker_orders() == [] and desk.state()["proposal"]["id"] == idea_id
    with pytest.raises(ControlError, match="authenticator code"):
        await desk.approve(idea_id, by="owner", source="dashboard", code="000000")
    assert env.rig.broker_orders() == [] and desk.state()["proposal"]["id"] == idea_id
    result = await desk.approve(idea_id, by="owner", source="dashboard", code=GOOD_CODE)
    assert result["legs"][0]["outcome"] == "filled" and env.rig.broker_orders()


@pytest.mark.parametrize("how", ["disarm", "kill", "next day"])
async def test_live_goes_back_to_off(env: Env, how: str) -> None:
    desk, _ = live_desk(env, IDEA)
    desk.arm(GOOD_CODE, by="owner", source="dashboard")
    await desk.think()
    idea_id = desk.state()["proposal"]["id"]
    if how == "disarm":
        desk.disarm(by="owner", source="dashboard")
    elif how == "kill":
        await env.plane.freeze(by="owner", source="dashboard", reason="test")
        env.plane.rearm_kill_switch(user="owner", code=GOOD_CODE, source="dashboard")
    else:
        env.rig.h.at(env.rig.h.clock.now() + timedelta(days=1))
    with pytest.raises(ControlError):
        await desk.approve(idea_id, by="owner", source="dashboard", code=GOOD_CODE)
    assert desk.state()["armed"] is False and env.rig.broker_orders() == []


async def test_live_is_refused_while_the_engine_allows_a_bigger_daily_loss(env: Env) -> None:
    desk, _ = live_desk(env, IDEA, limit="1")  # the engine's own limit is 2%
    assert "daily loss limit" in desk.state()["blocked"] and desk.state()["can_arm"] is False
    with pytest.raises(ControlError, match="daily loss limit"):
        desk.arm(GOOD_CODE, by="owner", source="dashboard")


async def test_a_hit_daily_limit_locks_the_desk(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    desk, _ = live_desk(env, IDEA)
    desk.arm(GOOD_CODE, by="owner", source="dashboard")
    await desk.think()
    idea_id = desk.state()["proposal"]["id"]
    real = env.plane.system.breaker_state
    monkeypatch.setattr(
        env.plane.system, "breaker_state", lambda day: replace(real(day), daily_halt=True)
    )
    with pytest.raises(ControlError, match="loss limit"):
        await desk.approve(idea_id, by="owner", source="dashboard", code=GOOD_CODE)
    assert env.rig.broker_orders() == []


async def test_live_without_a_loss_limit_cannot_be_armed(env: Env) -> None:
    desk, _ = live_desk(env, IDEA)
    desk.live_loss_limit_pct = None
    with pytest.raises(ControlError, match="live mode"):
        desk.arm(GOOD_CODE, by="owner", source="dashboard")


def test_the_live_opt_in_has_no_default_loss_limit() -> None:
    assert live_loss_limit({}) is None
    assert live_loss_limit({"account": "a", "live": {"daily_loss_limit_pct": 1}}) == D(1)
    for bad in ({}, {"daily_loss_limit_pct": 0}, {"daily_loss_limit_pct": "lots"}, True):
        with pytest.raises(ValueError, match="daily_loss_limit_pct"):
            live_loss_limit({"account": "a", "live": bad})
    with pytest.raises(ValueError, match="account"):
        live_loss_limit({"live": {"daily_loss_limit_pct": 1}})


async def test_arming_over_the_web_needs_sign_in_and_csrf(env: Env, tmp_path: Path) -> None:
    desk, _ = live_desk(env, IDEA)
    site = build(env.plane, tmp_path)
    body = {"code": GOOD_CODE}
    assert site.client.post("/api/hamza/arm", json=body).status_code == 401
    assert site.login().status_code == 200
    assert site.client.post("/api/hamza/arm", json=body).status_code == 403
    assert desk.state()["armed"] is False

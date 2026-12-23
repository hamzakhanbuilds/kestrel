"""The Hamza desk: the AI trades only while a person has it switched on; the real Risk Engine can veto."""

from __future__ import annotations

import json
import tempfile
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.ai.budget import MemoryUsageStore, TokenBudget
from bot.ai.config import AiConfig, Role
from bot.ai.gateway import AiGateway
from bot.ai.gemini import LlmQuota
from bot.ai.proposer import ProposalInput, TradeProposer
from bot.ai.safety import Scrubber
from bot.core.enums import Mode
from bot.interfaces.hamza import ENTRY_TTL, STRATEGY_ID, DeskRules, HamzaDesk, desk_rules
from bot.interfaces.hamza_feed import FeedStore
from bot.interfaces.hamza_gate import GateStore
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


def desk_for(
    e: Env,
    *script: str,
    rules: DeskRules | None = None,
    autonomous: bool = False,
    feed: FeedStore | None = None,
) -> tuple[HamzaDesk, FakeLlm]:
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
        rules=rules or DeskRules(),
        live_autonomous=lambda: autonomous,
        feed=feed,
    )
    e.plane.hamza = desk
    return desk, llm


def passed_gate(e: Env, **change: object) -> GateStore:
    """A backtest record that lets the configured model trade live."""
    store = GateStore(Path(tempfile.mkdtemp()) / "gate.json")
    record = {
        "model": AiConfig(enabled=True).model_for(Role.PROPOSER),
        "at": e.plane.clock.now().isoformat(),
        "instruments": [KEY],
        "passed": True,
    }
    store.save({**record, **change})
    return store


def paper_only(e: Env) -> None:
    if e.plane.current_mode() is not Mode.PAPER:  # pragma: no cover - the fixture is paper
        pytest.skip("needs the paper fixture")


def losses(n: int) -> list[SimpleNamespace]:
    money = SimpleNamespace(amount=D(-5), currency="USD")
    return [
        SimpleNamespace(trade_id=str(i), instrument_key=KEY, pnl_base=money, exit_reason="stop")
        for i in range(n)
    ]


def switch_on(desk: HamzaDesk) -> None:
    desk.on(by="owner", source="dashboard")


async def off(desk: HamzaDesk) -> None:
    await desk.off(by="owner", source="dashboard")


async def test_the_desk_starts_off_and_the_ai_is_not_even_asked(env: Env) -> None:
    paper_only(env)
    desk, llm = desk_for(env, IDEA)
    await desk.tick()
    await desk.think()
    assert desk.state()["on"] is False and llm.requests == [] and env.rig.broker_orders() == []


async def test_switched_on_it_trades_on_its_own_and_explains(env: Env) -> None:
    paper_only(env)
    desk, llm = desk_for(env, IDEA)
    switch_on(desk)
    await desk.tick()
    assert llm.requests[0].model == "claude-opus-5-6"
    held = desk.state()["positions"][0]
    assert held["instrument"] == KEY and held["stop_price"] == D("180.35")
    trade = next(f["text"] for f in desk.state()["feed"] if f["who"] == "Trade")
    assert "55" in trade and "180.35" in trade and "Held the same level twice." in trade
    await desk.think()  # already in it: no second call and no second trade
    assert len(llm.requests) == 1


async def test_it_looks_again_only_when_due(env: Env) -> None:
    paper_only(env)
    passing = '{"action": "pass", "reason": "nothing here"}'
    desk, llm = desk_for(env, passing, passing)
    switch_on(desk)
    await desk.tick()
    await desk.tick()
    assert len(llm.requests) == 1
    env.rig.h.at(env.rig.h.clock.now() + timedelta(minutes=30))
    await desk.tick()
    assert len(llm.requests) == 2


async def test_off_stops_new_trades_and_keeps_the_stop(env: Env) -> None:
    paper_only(env)
    desk, llm = desk_for(env, IDEA)
    switch_on(desk)
    await desk.tick()
    await off(desk)
    env.rig.h.at(env.rig.h.clock.now() + timedelta(hours=1))
    await desk.tick()
    assert len(llm.requests) == 1 and desk.state()["positions"][0]["stop_price"] == D("180.35")


async def test_off_while_the_ai_is_thinking_sends_nothing(env: Env) -> None:
    paper_only(env)
    desk, _ = desk_for(env, IDEA)
    real = desk.market

    async def market(key: str, account: str) -> ProposalInput | None:
        await off(desk)
        return await real(key, account)

    desk.market = market
    switch_on(desk)
    await desk.tick()
    assert env.rig.broker_orders() == []


@pytest.mark.parametrize("how", ["off", "too old"])
async def test_an_unfilled_entry_is_cancelled(env: Env, how: str) -> None:
    paper_only(env)
    resting = IDEA.replace('"entry": 189.35', '"entry": 189.0')  # below the market: it waits
    desk, _ = desk_for(env, resting, rules=DeskRules(every_minutes=30))  # no second look
    switch_on(desk)
    await desk.tick()

    def working() -> list[object]:
        store = env.plane.oms.store
        return [
            o
            for kind in ("entry", "parent")
            for m, o in store.orders_of_kind(kind)
            if m.strategy_id == STRATEGY_ID and not o.status.is_terminal
        ]

    assert working()
    if how == "off":
        await off(desk)
    else:
        env.rig.h.at(env.rig.h.clock.now() + ENTRY_TTL + timedelta(seconds=1))
        await desk.tick()
    assert not working()


@pytest.mark.parametrize(
    "answer",
    [
        '{"action": "pass", "reason": "nothing here"}',
        "buy everything",
        IDEA.replace('"target": 210', '"target": 100'),  # target on the losing side
        IDEA[:-1] + ', "quantity": 1000}',  # the model may not choose a size
    ],
)
async def test_a_pass_or_a_bad_answer_sends_nothing(env: Env, answer: str) -> None:
    paper_only(env)
    desk, _ = desk_for(env, answer)
    switch_on(desk)
    await desk.tick()
    assert env.rig.broker_orders() == [] and len(desk.state()["feed"]) > 1


async def test_the_risk_engine_can_veto(env: Env) -> None:
    paper_only(env)
    env.equities = ("10", "10")
    desk, _ = desk_for(env, IDEA)
    switch_on(desk)
    await desk.tick()
    assert env.rig.broker_orders() == []
    assert desk.state()["feed"][0]["who"] == "Risk Engine"


async def test_three_losses_in_a_row_switch_it_off(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    paper_only(env)
    desk, llm = desk_for(env, IDEA)
    switch_on(desk)
    monkeypatch.setattr(env.plane.journal, "trades", lambda **_: losses(2))
    assert desk.state()["on"] is True
    monkeypatch.setattr(env.plane.journal, "trades", lambda **_: losses(3))
    await desk.tick()
    assert desk.state()["on"] is False and llm.requests == []
    assert any("3 losses in a row" in f["text"] for f in desk.state()["feed"])


async def test_a_hit_daily_limit_switches_it_off(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    paper_only(env)
    desk, llm = desk_for(env, IDEA)
    switch_on(desk)
    real = env.plane.system.breaker_state
    monkeypatch.setattr(
        env.plane.system, "breaker_state", lambda day: replace(real(day), daily_halt=True)
    )
    await desk.tick()
    assert desk.state()["on"] is False and llm.requests == []
    with pytest.raises(ControlError, match="loss limit"):
        switch_on(desk)


@pytest.mark.parametrize("limit", ["daily_loss_limit_pct", "max_risk_per_trade_pct"])
async def test_it_will_not_start_while_the_engine_allows_more(env: Env, limit: str) -> None:
    paper_only(env)
    desk, _ = desk_for(env, IDEA, rules=DeskRules(**{limit: D("0.1")}))
    with pytest.raises(ControlError, match="Lower it"):
        switch_on(desk)


async def test_the_kill_switch_ends_it_and_rearming_does_not_resume(env: Env) -> None:
    paper_only(env)
    desk, llm = desk_for(env, IDEA)
    switch_on(desk)
    await env.plane.freeze(by="owner", source="dashboard", reason="test")
    env.plane.rearm_kill_switch(user="owner", code=GOOD_CODE, source="dashboard")
    await desk.tick()
    assert desk.state()["on"] is False and llm.requests == []


async def test_a_live_bot_is_refused_unless_the_desk_is_set_up_for_live(env: Env) -> None:
    paper_only(env)
    desk, llm = desk_for(env, IDEA)
    switch_on(desk)
    make_live(env)
    env.plane.modes._store.load = lambda: SimpleNamespace(mode=Mode.LIVE, changed_at=None)  # type: ignore  # noqa: SLF001
    await desk.tick()
    assert desk.state()["on"] is False and llm.requests == []
    with pytest.raises(ControlError, match="practice money"):
        desk.arm(GOOD_CODE, by="owner", source="dashboard")


async def test_the_switch_needs_a_sign_in_and_the_csrf_token(env: Env, tmp_path: Path) -> None:
    paper_only(env)
    desk, _ = desk_for(env, IDEA)
    site = build(env.plane, tmp_path)
    assert site.client.get("/hamza").status_code == 200
    assert site.client.get("/api/hamza").status_code == 401
    assert site.client.post("/api/hamza/on").status_code == 401
    assert site.login().status_code == 200
    assert site.client.post("/api/hamza/on").status_code == 403
    assert desk.state()["on"] is False
    token = {"X-CSRF-Token": site.client.get("/api/session").json()["csrf"]}
    headers = {**token, "Origin": str(site.client.base_url).rstrip("/")}
    assert site.client.post("/api/hamza/on", headers=headers).status_code == 200
    assert desk.state()["on"] is True
    assert site.client.post("/api/hamza/off", headers=headers).status_code == 200
    assert desk.state()["on"] is False


# ---------------------------------------------------------------------- live (simulated brokers only)
def live_desk(env: Env, *script: str, autonomous: bool = True) -> tuple[HamzaDesk, FakeLlm]:
    """The desk set up for live, the bot in LIVE mode and the accounts recorded as LIVE."""
    rules = DeskRules(live=True, survival_budget=D(1000))
    desk, llm = desk_for(env, *script, rules=rules, autonomous=autonomous)
    desk.gate = passed_gate(env)
    make_live(env)
    env.plane.modes._store.load = lambda: SimpleNamespace(mode=Mode.LIVE, changed_at=None)  # type: ignore  # noqa: SLF001
    return desk, llm


async def test_live_needs_a_person_with_a_code_before_anything(env: Env) -> None:
    desk, llm = live_desk(env, IDEA)
    with pytest.raises(ControlError, match="arm"):
        switch_on(desk)
    with pytest.raises(ControlError, match="2FA"):
        desk.arm("000000", by="owner", source="dashboard")
    await desk.tick()
    assert llm.requests == [] and desk.state()["needs_arming"] is True
    desk.arm(GOOD_CODE, by="owner", source="dashboard")
    assert desk.state()["on"] is True
    await desk.tick()
    assert env.rig.broker_orders()  # no code per trade once a person has armed it


async def test_off_keeps_the_arming_and_disarm_ends_it(env: Env) -> None:
    desk, _ = live_desk(env, IDEA)
    desk.arm(GOOD_CODE, by="owner", source="dashboard")
    await off(desk)
    assert desk.state()["armed"] is True and desk.state()["on"] is False
    switch_on(desk)
    await desk.disarm(by="owner", source="dashboard")
    assert desk.state()["armed"] is False and desk.state()["on"] is False


async def test_it_stays_armed_overnight_but_a_loss_stop_disarms(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk, _ = live_desk(env, IDEA)
    desk.arm(GOOD_CODE, by="owner", source="dashboard")
    env.rig.h.at(env.rig.h.clock.now() + timedelta(days=2))
    assert desk.state()["armed"] is True
    monkeypatch.setattr(env.plane.journal, "trades", lambda **_: losses(3))
    assert desk.state()["armed"] is False and desk.state()["on"] is False


async def test_a_ticket_the_desk_did_not_make_cannot_skip_the_code(env: Env) -> None:
    make_live(env)
    form = {"instrument_key": KEY, "side": "buy", "limit_price": "189.35", "stop_price": "180.35"}
    ticket = env.plane.ticket_preview(form, [ADAPTER], by="owner")["ticket_id"]
    with pytest.raises(ControlError, match="desk"):
        await env.plane.hamza_send(ticket, by="owner")
    assert env.rig.broker_orders() == []


# ------------------------------------------------------------ approve each real-money trade
async def held(env: Env) -> tuple[HamzaDesk, FakeLlm, str]:
    """A desk without the autonomy feature, armed, with one trade waiting."""
    desk, llm = live_desk(env, IDEA, IDEA, autonomous=False)
    desk.arm(GOOD_CODE, by="owner", source="dashboard")
    await desk.think()
    return desk, llm, desk.state()["waiting"]["id"]


async def approve(desk: HamzaDesk, idea_id: str, code: str = GOOD_CODE) -> None:
    await desk.approve(idea_id, code, by="owner", source="dashboard")


async def test_a_real_money_trade_waits_and_nothing_is_sent_or_asked(env: Env) -> None:
    desk, llm, _ = await held(env)
    waiting = desk.state()["waiting"]
    assert env.rig.broker_orders() == []
    assert desk.state()["live_approval"] == "each_trade"
    assert (waiting["instrument"], waiting["side"], waiting["stop"]) == (KEY, "buy", "180.35")
    assert waiting["quantity"] and waiting["risk"] and waiting["reason"] and waiting["model"]
    await desk.think()
    assert len(llm.requests) == 1  # no more AI calls while one waits


async def test_approving_with_a_code_sends_it_once(env: Env) -> None:
    desk, _, idea_id = await held(env)
    await approve(desk, idea_id)
    assert env.rig.broker_orders() and desk.state()["waiting"] is None
    sent = len(env.rig.broker_orders())
    with pytest.raises(ControlError, match="no longer waiting"):
        await approve(desk, idea_id)
    assert len(env.rig.broker_orders()) == sent


async def test_a_wrong_code_sends_nothing_and_it_keeps_waiting(env: Env) -> None:
    desk, _, idea_id = await held(env)
    with pytest.raises(ControlError, match="code"):
        await approve(desk, idea_id, "000000")
    assert env.rig.broker_orders() == [] and desk.state()["waiting"]["id"] == idea_id


async def test_skipping_sends_nothing(env: Env) -> None:
    desk, _, idea_id = await held(env)
    desk.skip(idea_id, by="owner", source="dashboard")
    assert env.rig.broker_orders() == [] and desk.state()["waiting"] is None
    with pytest.raises(ControlError, match="no longer waiting"):
        await approve(desk, idea_id)


async def test_an_unapproved_trade_expires(env: Env) -> None:
    desk, _, idea_id = await held(env)
    env.rig.h.at(env.rig.h.clock.now() + timedelta(minutes=16))
    with pytest.raises(ControlError, match="no longer waiting"):
        await approve(desk, idea_id)
    assert env.rig.broker_orders() == []


@pytest.mark.parametrize("stop", ["off", "disarm"])
async def test_switching_off_drops_the_waiting_trade(env: Env, stop: str) -> None:
    desk, _, idea_id = await held(env)
    await getattr(desk, stop)(by="owner", source="dashboard")
    assert desk.state()["waiting"] is None
    if stop == "off":
        switch_on(desk)
    else:
        desk.arm(GOOD_CODE, by="owner", source="dashboard")
    with pytest.raises(ControlError, match="no longer waiting"):
        await approve(desk, idea_id)
    assert env.rig.broker_orders() == []


async def test_a_trade_that_grew_is_shown_again_before_it_can_be_sent(env: Env) -> None:
    desk, _, idea_id = await held(env)
    assert desk._waiting is not None  # noqa: SLF001
    desk._waiting.row = {**desk._waiting.row, "quantity": "1", "risk_at_stop": "1"}  # noqa: SLF001
    with pytest.raises(ControlError, match="larger"):
        await approve(desk, idea_id)
    assert env.rig.broker_orders() == []
    new_id = desk.state()["waiting"]["id"]
    assert new_id != idea_id
    await approve(desk, new_id)
    assert env.rig.broker_orders()


async def test_practice_trades_never_wait(env: Env) -> None:
    paper_only(env)
    desk, _ = desk_for(env, IDEA)
    switch_on(desk)
    await desk.think()
    assert env.rig.broker_orders() and desk.state()["waiting"] is None


async def test_the_approve_route_needs_a_sign_in_and_the_token(env: Env, tmp_path: Path) -> None:
    desk, _, idea_id = await held(env)
    site = build(env.plane, tmp_path)
    body = {"id": idea_id, "code": GOOD_CODE}
    assert site.client.post("/api/hamza/approve", json=body).status_code == 401
    assert site.client.post("/api/hamza/skip", json={"id": idea_id}).status_code == 401
    assert site.login().status_code == 200
    assert site.client.post("/api/hamza/approve", json=body).status_code == 403
    token = {"X-CSRF-Token": site.client.get("/api/session").json()["csrf"]}
    headers = {**token, "Origin": str(site.client.base_url).rstrip("/")}
    reply = site.client.post("/api/hamza/skip", json={"id": idea_id}, headers=headers)
    assert reply.status_code == 200 and desk.state()["waiting"] is None


def test_the_rules_have_the_owners_defaults_and_refuse_nonsense() -> None:
    assert desk_rules({}) == DeskRules()
    assert (DeskRules().daily_loss_limit_pct, DeskRules().max_risk_per_trade_pct) == (D(2), D(1))
    assert DeskRules().max_losses_in_a_row == 3 and DeskRules().live is False
    for bad in (
        {"daily_loss_limit_pct": 0},
        {"max_risk_per_trade_pct": "lots"},
        {"max_losses_in_a_row": 0},
        {"live": "yes"},
        {"live": True},
    ):
        with pytest.raises(ValueError, match=r"ai\.hamza"):
            desk_rules(bad)


def test_gemini_is_the_first_brain_and_claude_is_one_setting_away() -> None:
    first = desk_rules({})
    assert (first.brain, first.model, first.every_minutes) == (
        "gemini",
        "gemini-3.5-flash-lite",
        10,
    )
    opus = desk_rules({"brain": "claude"})
    assert (opus.model, opus.every_minutes) == ("claude-opus-5-6", 30)
    with pytest.raises(ValueError, match="brain"):
        desk_rules({"brain": "gpt"})


async def test_a_used_up_quota_means_no_trade_and_a_pause(env: Env) -> None:
    paper_only(env)
    desk, llm = desk_for(env, IDEA)
    real = desk.proposer.propose

    async def quota(_: ProposalInput, **__: object) -> object:
        raise LlmQuota("used up")

    desk.proposer.propose = quota  # type: ignore[method-assign]
    switch_on(desk)
    await desk.tick()
    desk.proposer.propose = real  # type: ignore[method-assign]
    env.rig.h.at(env.rig.h.clock.now() + timedelta(minutes=30))
    await desk.tick()
    assert llm.requests == [] and env.rig.broker_orders() == []
    assert any("quota" in f["text"] for f in desk.state()["feed"])


async def test_the_feed_names_the_model_that_decided(env: Env) -> None:
    paper_only(env)
    desk, _ = desk_for(env, IDEA)
    switch_on(desk)
    await desk.tick()
    trade = next(f["text"] for f in desk.state()["feed"] if f["who"] == "Trade")
    assert desk.proposer.last_model in trade


async def test_the_state_reports_the_kill_switch_for_the_header(env: Env) -> None:
    desk, _ = desk_for(env, IDEA)
    assert desk.state()["kill_switch"] == "armed"

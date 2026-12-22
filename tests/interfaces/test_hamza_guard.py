"""The survival budget, the cost meter, the trade journal and the backtest gate."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from bot.ai.budget import MemoryUsageStore, TokenBudget
from bot.ai.client import LlmError, LlmRequest, LlmResponse
from bot.ai.config import AiConfig
from bot.ai.gateway import AiGateway
from bot.ai.proposer import ProposalInput, TradeProposer
from bot.ai.safety import Scrubber
from bot.ai.schemas import ProposalOutput
from bot.backtest.engine import BacktestConfig
from bot.backtest.synthetic import bar_starts
from bot.core.enums import Timeframe
from bot.core.journal.records import TradeRecord
from bot.core.market import Bar
from bot.core.money import Money
from bot.interfaces.hamza import STRATEGY_ID, DeskRules, HamzaDesk, desk_rules, training_cutoffs
from bot.interfaces.hamza_agent import Brain, ChatError
from bot.interfaces.hamza_gate import GateStore, run_gate
from bot.interfaces.hamza_guard import money_left
from bot.interfaces.hamza_learning import learning_curve
from bot.interfaces.ops import Caller, run_op
from bot.interfaces.service import ControlError
from bot.markets import RulePackRegistry
from bot.markets.pack import DataDrivenRulePack
from tests.ai.fakes import FakeLlm, trade_record
from tests.backtest.helpers import START, spy_spec
from tests.interfaces.conftest import GOOD_CODE
from tests.interfaces.test_hamza import (
    IDEA,
    KEY,
    desk_for,
    live_desk,
    off,
    paper_only,
    passed_gate,
    switch_on,
)
from tests.interfaces.test_ticket import Env, env  # noqa: F401

PASS = json.dumps({"action": "pass", "reason": "Nothing clear."})
ME = {"by": "owner", "source": "dashboard"}


def budget(amount: int) -> DeskRules:
    return DeskRules(survival_budget=D(amount))


def test_wins_refill_the_budget_only_up_to_its_start_and_costs_are_never_won_back() -> None:
    assert money_left(D(100), [D(50), D(-30)], D(0), D(0)) == D(70)  # the 50 bought no room
    assert money_left(D(100), [D(-30), D(20)], D(5), D(0)) == D(85)
    assert money_left(D(100), [], D(0), D(-40)) == D(60)  # an open loss counts
    assert money_left(D(100), [], D(0), D(40)) == D(100)  # an open profit does not


async def test_an_empty_budget_shuts_the_desk_until_a_person_resets_it(env: Env) -> None:
    paper_only(env)
    desk, llm = desk_for(env, PASS, rules=budget(50))
    switch_on(desk)
    await desk.tick()
    desk.ledger.add_cost("claude-opus-5-6", 1000, D(60))
    state = desk.state()
    assert state["on"] is False
    assert "survival budget is used up" in state["blocked"]
    with pytest.raises(ControlError, match="survival"):
        switch_on(desk)
    with pytest.raises(ChatError, match="survival"):
        await desk.ask("why?")
    assert len(llm.requests) == 1

    again, _ = desk_for(env, PASS, rules=budget(5000))  # a restart, or a bigger budget, is no reset
    assert again.report()["shut_down"] is True
    with pytest.raises(ControlError, match="2FA"):
        again.reset("000000", **ME)
    again.reset(GOOD_CODE, **ME)
    assert again.report()["shut_down"] is False
    assert again.state()["on"] is False  # resetting never switches on
    switch_on(again)


async def test_the_reset_is_offered_as_an_operation_and_needs_the_code(env: Env) -> None:
    paper_only(env)
    desk_for(env, PASS, rules=budget(50))
    me = Caller("owner", "cli")
    assert (await run_op(env.plane, "desk", {}, me))["survival_left"] == "50"
    assert await run_op(env.plane, "desk_journal", {}, me) == []
    with pytest.raises(ControlError, match="code"):
        await run_op(env.plane, "desk_reset", {}, me)
    assert await run_op(env.plane, "desk_reset", {"code": GOOD_CODE}, me) == {"ok": True}
    env.plane.hamza = None
    with pytest.raises(ControlError, match="desk is off"):
        await run_op(env.plane, "desk", {}, me)


async def test_a_trade_that_risks_more_than_is_left_is_not_sent(env: Env) -> None:
    paper_only(env)
    desk, _ = desk_for(env, IDEA, rules=budget(5))
    switch_on(desk)
    await desk.tick()
    assert env.rig.broker_orders() == []
    assert any("survival budget" in f["text"] for f in desk.state()["feed"])


async def test_every_ai_request_is_counted_and_the_count_survives_a_restart(env: Env) -> None:
    paper_only(env)
    desk, _ = desk_for(env, PASS)
    switch_on(desk)
    await desk.tick()
    report = desk_for(env)[0].report()
    assert report["ai_calls"] == 1
    assert report["ai_tokens"] > 0
    assert report["ai_cost_today_usd"] == report["ai_cost_usd"]
    assert report["survival_left"] is None  # no budget set


async def test_the_trade_journal_survives_a_restart(env: Env) -> None:
    paper_only(env)
    desk, _ = desk_for(env, IDEA)
    switch_on(desk)
    await desk.tick()
    await off(desk)
    again = desk_for(env)[0]
    [entry] = again.journal_entries()
    assert entry["instrument"] == KEY
    assert entry["reason"] == "Held the same level twice."
    assert entry["model"] and entry["closed_at"] is None
    assert any(f["text"].startswith("Earlier: buy") for f in again.state()["feed"])


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"passed": False}, "did not pass"),
        ({"instruments": []}, "every instrument"),
        ({"at": "2000-01-01T00:00:00+00:00"}, "days old"),
        ({"at": "not a date"}, "cannot be read"),
        ({"model": "another-model"}, "no backtest"),
    ],
)
def test_live_stays_shut_without_a_passing_backtest(
    env: Env, change: dict[str, object], why: str
) -> None:
    desk, _ = live_desk(env, IDEA)
    desk.gate = passed_gate(env, **change)
    with pytest.raises(ControlError, match=why):
        desk.arm(GOOD_CODE, **ME)


def test_live_needs_a_budget_and_a_gate(env: Env) -> None:
    desk, _ = live_desk(env, IDEA)
    desk.rules = DeskRules(live=True)
    with pytest.raises(ControlError, match="survival_budget"):
        desk.arm(GOOD_CODE, **ME)
    desk.rules = DeskRules(live=True, survival_budget=D(100))
    desk.gate = None
    with pytest.raises(ControlError, match="no backtest"):
        desk.arm(GOOD_CODE, **ME)


def test_an_unreadable_gate_file_opens_nothing(tmp_path: Path) -> None:
    path = tmp_path / "gate.json"
    path.write_text("[1]", encoding="utf-8")
    assert GateStore(path).all() == {}


async def test_the_desk_runs_a_backtest_and_keeps_the_result(env: Env, tmp_path: Path) -> None:
    paper_only(env)
    desk, _ = desk_for(env, PASS)
    with pytest.raises(ControlError, match="not set up"):
        desk.start_backtest(**ME)
    desk.gate = GateStore(tmp_path / "gate.json")
    fail = False

    async def backtester(proposer: object, model: str) -> dict[str, object]:
        if fail:
            raise ValueError("no bars")
        return {
            "model": model,
            "passed": False,
            "reasons": ["only 1 trades"],
            "trades": 1,
            "net": "-2.00",
            "currency": "USD",
        }

    desk.backtester = backtester
    switch_on(desk)
    with pytest.raises(ControlError, match="OFF"):
        desk.start_backtest(**ME)
    await off(desk)
    started = (await run_op(env.plane, "desk_backtest", {}, Caller("owner", "cli")))["started"]
    with pytest.raises(ControlError, match="already running"):
        desk.start_backtest(**ME)
    await desk.backtest_done()
    assert desk.report()["backtests"][started]["trades"] == 1
    assert "did not pass" in desk.state()["feed"][0]["text"]
    fail = True
    desk.start_backtest(**ME)
    await desk.backtest_done()
    assert desk.report()["backtest_error"] == "no bars"


STOCK = spy_spec()


def trending(registry: RulePackRegistry) -> list[Bar]:
    """400 days, each a point higher than the last, with room for stops and targets."""
    out = []
    pack = registry.pack_for_exchange("XNAS")
    assert isinstance(pack, DataDrivenRulePack)
    starts = bar_starts(pack, "XNAS", STOCK.instrument.asset_class, Timeframe.D1, START, count=400)
    for i, ts in enumerate(starts):
        price = D(100 + i)
        out.append(
            Bar(
                instrument_key=STOCK.key,
                timeframe=Timeframe.D1,
                exchange_ts=ts,
                receive_ts=ts + timedelta(days=1),
                open=price,
                high=price + 3,
                low=price - 2,
                close=price + 1,
                volume=D(10_000_000),
            )
        )
    return out


async def gate(registry: RulePackRegistry, ask: object, **change: object) -> dict[str, object]:
    args: dict[str, object] = {
        "ask": ask,
        "model": "m",
        "registry": registry,
        "specs": [STOCK],
        "bars": {STOCK.key: trending(registry)},
        "cutoff": date(2000, 1, 1),
        "timeframe": Timeframe.D1,
        "config": BacktestConfig(),
        "now": datetime(2026, 1, 1, tzinfo=UTC),
    }
    return await run_gate(**{**args, **change})  # type: ignore[arg-type]


async def buy(inp: ProposalInput) -> ProposalOutput:
    close = inp.bars[-1].close
    return ProposalOutput(
        action="propose",
        reason="up",
        side="buy",
        entry=close + 2,
        stop=close - 8,
        target=close + 8,
    )


async def test_a_backtest_that_trades_well_enough_passes(registry: RulePackRegistry) -> None:
    result = await gate(registry, buy)
    assert result["passed"] is True, result["reasons"]
    assert result["trades"] >= 20
    assert D(str(result["net"])) > 0


async def test_a_model_that_only_passes_or_fails_to_answer_does_not_pass(
    registry: RulePackRegistry,
) -> None:
    async def nothing(inp: ProposalInput) -> ProposalOutput:
        return ProposalOutput(action="pass", reason="no")

    async def broken(inp: ProposalInput) -> ProposalOutput:
        raise RuntimeError("no quota")

    quiet = await gate(registry, nothing, pause=0.001, max_decisions=3)
    assert quiet["passed"] is False and quiet["trades"] == 0 and quiet["decisions"] == 3
    failed = await gate(registry, broken)
    assert any("failed to answer" in r for r in failed["reasons"])


async def test_bars_the_model_may_have_learned_are_not_used(registry: RulePackRegistry) -> None:
    with pytest.raises(ValueError, match="not enough bars after"):
        await gate(registry, buy, cutoff=date(2099, 1, 1))
    first = trending(registry)[0].exchange_ts.date()
    result = await gate(registry, buy, cutoff=first + timedelta(days=100))
    assert str(result["start"])[:10] > str(first + timedelta(days=100))


def test_the_budget_and_cutoffs_are_read_strictly() -> None:
    assert desk_rules({"survival_budget": "250"}).survival_budget == D(250)
    for bad in ("0", "lots", "NaN"):
        with pytest.raises(ValueError, match="survival_budget"):
            desk_rules({"survival_budget": bad})
    assert training_cutoffs({"training_cutoffs": {"m": "2026-01-31"}}) == {"m": date(2026, 1, 31)}
    with pytest.raises(ValueError, match="training_cutoffs"):
        desk_rules({"training_cutoffs": {"m": "soon"}})


def closed(n: int, result: int) -> TradeRecord:
    return trade_record(
        trade_id=f"t{n}",
        strategy_id=STRATEGY_ID,
        instrument_key=KEY,
        pnl_base=Money(amount=D(result), currency="USD"),
    )


LESSON = json.dumps(
    {"lesson": "Do not buy into a gap.", "assessment": "bad_process_bad_outcome", "tags": ["gap"]}
)


async def test_a_closed_trade_becomes_one_lesson_that_the_next_decision_sees(env: Env) -> None:
    paper_only(env)
    desk, llm = desk_for(env, LESSON, PASS, PASS, rules=DeskRules(every_minutes=1))
    env.plane.journal.record_trade(closed(1, -5))
    switch_on(desk)
    await desk.tick()
    review, decision = llm.requests
    assert review.model == decision.model  # the model that trades writes the lesson
    assert "Do not buy into a gap." in decision.user
    feed = [f["text"] for f in desk.state()["feed"]]
    assert any("Lessons shown to it: #1." in t for t in feed)
    env.rig.h.at(env.plane.clock.now() + timedelta(minutes=2))
    await desk.tick()
    assert len(llm.requests) == 3  # the trade is not reviewed twice
    assert desk.report()["ai_calls"] == 3


async def test_a_lesson_that_cannot_be_written_is_tried_three_times_and_stops_nothing(
    env: Env,
) -> None:
    paper_only(env)
    desk, llm = desk_for(env, "not json", PASS, "not json", PASS, "not json", PASS, PASS)
    env.plane.journal.record_trade(closed(1, -5))
    switch_on(desk)
    for _ in range(4):
        await desk.tick()
        env.rig.h.at(env.plane.clock.now() + timedelta(hours=1))
    assert desk.learning.count() == 0
    assert len(llm.requests) == 7  # three tries, four decisions


def test_the_learning_curve_shows_losses_and_says_when_there_is_too_little_to_judge() -> None:
    entries = [{"closed_at": i, "result": D(1 if i < 10 else -2)} for i in range(15)]
    curve = learning_curve([*entries, {"closed_at": None, "result": None}], 4)
    assert curve["closed_trades"] == 15 and curve["enough_to_judge"] is False
    assert [b["trades"] for b in curve["blocks"]] == [10, 5]
    assert [b["won_pct"] for b in curve["blocks"]] == [100, 0]
    assert curve["blocks"][1]["average_result"] == D("-2.00")


class Failing(FakeLlm):
    async def complete(self, request: LlmRequest, *, timeout: float | None = None) -> LlmResponse:
        raise LlmError("Claude Code is not signed in: run `claude` once and sign in")


def two_brains(env: Env, *gemini: str) -> tuple[HamzaDesk, FakeLlm]:
    """Claude Code as the chosen brain, which fails, with a stand-in that answers."""
    config = AiConfig(enabled=True)
    clock = env.plane.clock
    standby = FakeLlm(*gemini)

    def made(llm: FakeLlm) -> AiGateway:
        return AiGateway(llm, config, TokenBudget(config, MemoryUsageStore()), Scrubber(), clock)

    main, other = made(Failing()), made(standby)
    brains = {
        "claude_code": Brain(
            "claude_code",
            "Claude Code",
            "claude-opus-5-6",
            30,
            TradeProposer(main),
            main,
            fallback="gemini",
            warning=lambda: "Claude Code is close to your plan's limit. It resets soon.",
        ),
        "gemini": Brain("gemini", "Gemini free", "g", 10, TradeProposer(other), other),
    }
    base, _ = desk_for(env)
    desk = HamzaDesk(
        plane=env.plane,
        proposer=TradeProposer(main),
        market=base.market,
        instruments=[KEY],
        account=base.account,
        rules=DeskRules(brain="claude_code", every_minutes=30),
        brains=brains,
    )
    return desk, standby


async def test_gemini_stands_in_when_claude_code_cannot_answer_and_the_feed_says_so(
    env: Env,
) -> None:
    paper_only(env)
    desk, standby = two_brains(env, IDEA, '{"answer": "Because it held."}')
    switch_on(desk)
    await desk.tick()
    texts = [f["text"] for f in desk.state()["feed"]]
    assert any("not signed in" in t and "Asking Gemini free" in t for t in texts)
    assert sum("close to your plan's limit" in t for t in texts) == 1
    assert any(f["who"] == "Trade" for f in desk.state()["feed"])
    await desk.ask("why?")
    assert desk.state()["chat"][-1]["text"] == "Because it held."
    assert len(standby.requests) == 2


async def test_with_real_money_the_stand_in_needs_its_own_backtest(env: Env) -> None:
    desk, standby = two_brains(env, IDEA)
    live_desk(env)  # puts the bot in live mode
    desk.rules = DeskRules(
        live=True, brain="claude_code", every_minutes=30, survival_budget=D(1000)
    )
    desk.gate = passed_gate(env, model="claude-opus-5-6")
    env.plane.hamza = desk
    desk.arm(GOOD_CODE, **ME)
    await desk.tick()
    assert standby.requests == [] and env.rig.broker_orders() == []  # no trade without either
    desk.gate.save({**desk.gate.all()["claude-opus-5-6"], "model": "g"})
    env.rig.h.at(env.plane.clock.now() + timedelta(hours=1))
    await desk.tick()
    assert len(standby.requests) == 1

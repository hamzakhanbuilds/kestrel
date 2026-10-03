from __future__ import annotations

from decimal import Decimal as D

import pytest

from bot.ai.client import LlmError, LlmTimeout
from bot.ai.config import AiConfig, Role
from bot.ai.reviewer import JournalVerdictSink, ReviewAction, TradeReviewer
from bot.core.journal import Journal
from bot.core.journal.events import EventType
from tests.ai.fakes import FakeLlm, make_gateway, make_reviewer, review_input, review_json


async def test_approve_proceeds_at_full_size() -> None:
    llm = FakeLlm(review_json("approve", "0.8"))
    reviewer, _, _ = make_reviewer(llm)
    out = await reviewer.review(review_input())
    assert out.action is ReviewAction.PROCEED and out.size_multiplier == 1 and out.trade
    assert out.verdict is not None and out.verdict.confidence == D("0.8") and out.attempts == 1


async def test_reject_skips_the_trade() -> None:
    reviewer, _, _ = make_reviewer(FakeLlm(review_json("reject", "0.9")))
    out = await reviewer.review(review_input())
    assert out.action is ReviewAction.SKIP and not out.trade and out.size_multiplier == 0


async def test_reduce_can_only_lower_size() -> None:
    reviewer, _, _ = make_reviewer(FakeLlm(review_json("reduce", "0.7")))
    out = await reviewer.review(review_input())
    assert out.action is ReviewAction.REDUCE and out.size_multiplier == D("0.5")
    assert 0 < out.size_multiplier <= 1


async def test_low_confidence_approval_becomes_a_reduction() -> None:
    reviewer, _, _ = make_reviewer(FakeLlm(review_json("approve", "0.3")))
    out = await reviewer.review(review_input())
    assert out.action is ReviewAction.REDUCE and "low-confidence" in out.reason


def test_a_reduce_factor_above_one_is_not_configurable() -> None:
    with pytest.raises(ValueError):
        AiConfig(reduce_factor=D("1.5"))
    with pytest.raises(ValueError):
        AiConfig(reduce_factor=D(0))


async def test_malformed_twice_skips_the_trade_after_exactly_two_calls() -> None:
    llm = FakeLlm("not json at all", "{broken")
    reviewer, _, _ = make_reviewer(llm)
    out = await reviewer.review(review_input())
    assert out.action is ReviewAction.SKIP and "malformed" in out.reason and out.attempts == 2
    assert len(llm.requests) == 2


async def test_malformed_then_valid_recovers() -> None:
    llm = FakeLlm("oops", review_json("approve"))
    reviewer, _, _ = make_reviewer(llm)
    out = await reviewer.review(review_input())
    assert out.action is ReviewAction.PROCEED and out.attempts == 2


@pytest.mark.parametrize(
    "extra",
    [
        {"symbol": "TSLA"},  # a hallucinated ticker
        {"instrument": "XNAS:NVDA"},
        {"quantity": 100000},  # an oversized quantity
        {"size": "10x"},
        {"price": "1.00"},
    ],
)
async def test_extra_fields_such_as_tickers_and_quantities_are_malformed(
    extra: dict[str, object],
) -> None:
    llm = FakeLlm(review_json("approve", "0.9", **extra))
    reviewer, _, _ = make_reviewer(llm)
    out = await reviewer.review(review_input())
    assert out.action is ReviewAction.SKIP and len(llm.requests) == 2  # never trusted


@pytest.mark.parametrize("confidence", ["1.5", "-0.1", "NaN", "Infinity"])
async def test_out_of_range_confidence_is_malformed(confidence: str) -> None:
    reviewer, _, _ = make_reviewer(FakeLlm(review_json("approve", confidence)))
    assert (await reviewer.review(review_input())).action is ReviewAction.SKIP


async def test_unknown_decision_is_malformed() -> None:
    reviewer, _, _ = make_reviewer(FakeLlm(review_json("buy_more", "0.9")))
    assert (await reviewer.review(review_input())).action is ReviewAction.SKIP


async def test_timeout_skips_the_trade() -> None:
    reviewer, _, _ = make_reviewer(FakeLlm(LlmTimeout("slow")))
    out = await reviewer.review(review_input())
    assert out.action is ReviewAction.SKIP and "timed out" in out.reason


async def test_a_slow_model_is_cut_off_at_the_deadline() -> None:
    llm = FakeLlm(review_json())
    llm.delay = 0.5
    reviewer, _, _ = make_reviewer(
        llm, review_timeout=__import__("datetime").timedelta(milliseconds=50)
    )
    out = await reviewer.review(review_input())
    assert out.action is ReviewAction.SKIP and "timed out" in out.reason


async def test_provider_failure_skips_by_default_or_proceeds_if_configured() -> None:
    reviewer, _, _ = make_reviewer(FakeLlm(LlmError("503")))
    assert (await reviewer.review(review_input())).action is ReviewAction.SKIP
    gateway, _, _ = make_gateway(FakeLlm(LlmError("503")))
    lenient = TradeReviewer(gateway, reviewer.lessons, skip_on_error=False)
    out = await lenient.review(review_input())
    assert out.action is ReviewAction.PROCEED and "not reviewed" in out.reason


async def test_not_opted_in_or_disabled_means_no_call_at_all() -> None:
    llm = FakeLlm(review_json())
    reviewer, _, _ = make_reviewer(llm)
    out = await reviewer.review(review_input(strategy_id="mean_reversion"))
    assert out.action is ReviewAction.PROCEED and not llm.requests
    off, _, _ = make_reviewer(llm, enabled=False)
    assert (await off.review(review_input())).action is ReviewAction.PROCEED and not llm.requests


async def test_budget_exhaustion_degrades_to_unreviewed_never_blocks() -> None:
    llm = FakeLlm(review_json())
    reviewer, _, _ = make_reviewer(llm, daily_cost_cap_usd=D("0.0001"))
    first = await reviewer.review(review_input())  # spends the whole budget
    assert first.trade
    second = await reviewer.review(review_input())
    assert second.action is ReviewAction.PROCEED and "budget" in second.reason
    assert len(llm.requests) == 1  # the second review never reached the model


async def test_prompt_is_compact_and_has_no_raw_bars() -> None:
    llm = FakeLlm(review_json())
    reviewer, lessons, _ = make_reviewer(llm)
    await reviewer.review(review_input())
    request = llm.requests[0]
    assert request.cache_system and request.model == "claude-sonnet-5-5"
    assert len(request.user) < 2000
    assert '"high"' not in request.user and '"low"' not in request.user  # summarized features only


async def test_the_static_system_prompt_is_identical_across_calls_so_it_caches() -> None:
    llm = FakeLlm(review_json())
    reviewer, _, _ = make_reviewer(llm)
    await reviewer.review(review_input())
    await reviewer.review(review_input(instrument_key="XNAS:MSFT"))
    assert llm.requests[0].system == llm.requests[1].system
    assert len(llm.requests[0].system) > 2000  # comfortably over the 512-token cache minimum


async def test_top_k_lessons_are_retrieved_and_wrapped_as_data() -> None:
    llm = FakeLlm(review_json())
    reviewer, lessons, _ = make_reviewer(llm, top_k_lessons=3)
    from tests.ai.fakes import NOW

    for i in range(6):
        lessons.add(created_at=NOW, kind="trade", strategy_id="orb", market="XNAS", regime="trend_low_vol",
                    text=f"ORB lesson {i}: breakouts fail when ADX is low", tags=["adx"])  # fmt: skip
    await reviewer.review(review_input())
    user = llm.requests[0].user
    assert user.count("<<<UNTRUSTED-DATA") == 3 and "source=lesson" in user


async def test_verdict_is_written_to_the_journal(paper_journal: Journal) -> None:
    gateway, _, _ = make_gateway(FakeLlm(review_json("reduce", "0.6")))
    reviewer = TradeReviewer(gateway, __import__("bot.ai.lessons", fromlist=["LessonStore"]).LessonStore(),
                             JournalVerdictSink(paper_journal))  # fmt: skip
    await reviewer.review(review_input())
    events = paper_journal.events(event_type=EventType.AI_VERDICT)
    assert len(events) == 1
    payload = events[0].payload
    assert (
        payload["action"] == "reduce"
        and payload["decision"] == "reduce"
        and payload["attempts"] == 1
    )


async def test_role_routing_uses_the_configured_models() -> None:
    llm = FakeLlm(review_json())
    gateway, config, _ = make_gateway(llm, models={**AiConfig().models, Role.TRADE_REVIEW: "my-model"},
                                      prices={**AiConfig().prices,
                                              "my-model": AiConfig().prices["claude-sonnet-5-5"]})  # fmt: skip
    from bot.ai.lessons import LessonStore

    await TradeReviewer(gateway, LessonStore()).review(review_input())
    assert llm.requests[0].model == "my-model"
    assert config.model_for(Role.COMMAND_PARSER) == "claude-haiku-4-5-20251001"
    assert config.model_for(Role.DISTILLATION) == "claude-opus-5-5"

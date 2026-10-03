"""The AI layer in the running bot (SPEC §12.1, §12.2; gap G-08; BUG-045)."""

from __future__ import annotations

import json
from decimal import Decimal as D
from pathlib import Path
from typing import Any

from bot.ai.reviewer import ReviewAction, ReviewOutcome
from bot.ai.schemas import ReviewDecision, ReviewOutput
from bot.runtime.runner import review_input
from tests.ai.fakes import FakeLlm, review_json
from tests.runtime.conftest import KEY, Live


class ScriptedReviewer:
    def __init__(self, outcome: ReviewOutcome) -> None:
        self.outcome = outcome
        self.inputs: list[Any] = []

    async def review(self, inp: Any) -> ReviewOutcome:
        self.inputs.append(inp)
        return self.outcome


def verdict(decision: str) -> ReviewOutput:
    return ReviewOutput(
        decision=ReviewDecision(decision),
        confidence=D("0.8"),
        thesis="trend intact",
        invalidation="close below the level",
    )


async def test_a_skip_from_the_reviewer_sends_nothing(live: Live) -> None:
    live.runner.reviewer = ScriptedReviewer(
        ReviewOutcome(ReviewAction.SKIP, D(0), "reviewer said reject", verdict("reject"))
    )
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    report = await live.next_bar()
    assert report.approved == 0 and any("ai review" in r for r in report.rejected)  # type: ignore[attr-defined]
    assert live.rig.broker_orders() == []


async def test_a_reduce_halves_the_size_and_the_verdict_is_kept_for_the_journal(
    live: Live,
) -> None:
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    await live.next_bar()
    full = live.rig.position()
    assert full > 0
    await live.rig.manager.exit_position("alpaca", KEY, reason="reset")
    live.rig.h.at(live.rig.h.clock.now() + __import__("datetime").timedelta(seconds=30))
    live.quote()
    await live.refresh_account()
    live.runner.reviewer = ScriptedReviewer(
        ReviewOutcome(ReviewAction.REDUCE, D("0.5"), "low confidence", verdict("reduce"))
    )
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    await live.next_bar()
    reduced = live.rig.position()
    assert 0 < reduced <= full / 2 + 1  # sized at half (rounded down to the lot)
    entries = [m for m, _ in live.rig.manager.store.orders_of_kind("entry", "alpaca")]
    assert entries[-1].attribution is not None
    assert entries[-1].attribution["ai_verdict"] == "reduce"
    assert entries[-1].attribution["ai_thesis"] == "trend intact"


async def test_the_review_input_carries_summaries_never_raw_bars(live: Live) -> None:
    signal = live.strategy.buy(live.runner.ctx)
    spec = live.runner.specs[KEY]
    inp = review_input(live.runner, live.runner.bindings[0], spec, signal)  # type: ignore[arg-type]
    assert inp.instrument_key == KEY and inp.side == "BUY"
    assert set(inp.features) <= {
        "return_5_bars_pct", "return_20_bars_pct", "return_60_bars_pct", "avg_range_14_pct",
    }  # fmt: skip
    assert all(len(v) < 16 for v in inp.features.values())  # numbers, not series
    assert inp.stop_distance_pct > 0


async def test_a_reviewer_that_breaks_skips_the_trade(live: Live) -> None:
    class Broken:
        async def review(self, inp: Any) -> Any:
            raise RuntimeError("provider down")

    live.runner.reviewer = Broken()
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    report = await live.next_bar()
    assert report.approved == 0 and live.rig.alerts("runtime.review_failed")


# --------------------------------------------------------------------------- the app
def ai_app(tmp_path: Path, registry: Any, llm: FakeLlm) -> Any:
    from bot.core.secrets import EnvSecrets  # noqa: PLC0415
    from tests.runtime.test_feeds_app import make_app  # noqa: PLC0415

    secrets = EnvSecrets({"BOT_SECRET_ANTHROPIC_API_KEY": "sk-ant-test-key-for-the-fake"})
    app, broker = make_app(
        tmp_path,
        registry,
        config={"ai": {"enabled": True, "daily_summary_hour_utc": 0}},
        secrets=secrets,
        llm_client=llm,
    )
    return app, broker


async def test_ai_enabled_wires_the_reviewer_and_lessons_persist(
    tmp_path: Path, registry: Any
) -> None:
    llm = FakeLlm(review_json())
    app, _ = ai_app(tmp_path, registry, llm)
    assert app.runner.reviewer is app.ai.reviewer
    assert "ai_swing" in app.ai.gateway.config.review_strategies  # DECISIONS 92
    assert (Path(app.config.data_dir) / "ai_lessons.db").exists()  # BUG-045: not in memory


async def test_closed_trades_get_a_lesson_and_the_day_a_summary(
    tmp_path: Path, registry: Any
) -> None:
    from tests.ai.fakes import trade_record  # noqa: PLC0415

    lesson = json.dumps(
        {
            "lesson": "Entries after a gap held up.",
            "assessment": "good_process_good_outcome",
            "tags": ["gap"],
        }
    )
    llm = FakeLlm(lesson)
    app, _ = ai_app(tmp_path, registry, llm)
    app.journal.put_state("runtime.reflected_until", {"at": "2026-01-01T00:00:00+00:00"})
    app.journal.record_trade(trade_record())
    sent: list[str] = []

    async def capture(level: Any, subject: str, body: str, **kw: Any) -> int:
        sent.append(subject)
        return 1

    app.notifier.send = capture  # type: ignore[method-assign]
    written = await app.reflect_once()
    assert written == 1 and app.ai.lessons.all_since(
        __import__("datetime").datetime(2026, 1, 1, tzinfo=__import__("datetime").UTC)
    )
    assert "Daily summary" in sent
    assert await app.reflect_once() == 0  # the same trade is not reflected twice

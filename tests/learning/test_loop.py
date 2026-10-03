"""The learning loop end to end, and the guarantees of C.7: it can never touch limits or keys, never approves, only reduces size."""

from __future__ import annotations

import ast
import math
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from bot.core.clock import FixedClock
from bot.core.journal import Journal
from bot.learning.loop import AllocationBook, LearningLoop
from bot.learning.optimizer import OptimizerConfig
from bot.learning.promotion import EvalMetrics, PipelineConfig, PromotionPipeline, Stage
from bot.learning.regime import RegimeService
from bot.learning.store import LearningStore
from bot.learning.versions import VersionRegistry
from bot.strategies.trend_following import TrendFollowing
from tests.learning.helpers import T0, synthetic_bars, trade
from tests.learning.test_optimizer import Surface

NOW = T0 + timedelta(days=400)
SID = TrendFollowing.id
ROOT = Path(__file__).resolve().parents[2]
BASELINE = EvalMetrics(D("0.6"), D("0.10"), D("5"), 90)


def defaults() -> dict[str, D]:
    return {n: p.default for n, p in TrendFollowing.parameters().items()}


def crest(p: dict[str, D] | object, segment: str) -> float:
    params = p  # type: ignore[assignment]
    d1 = (float(params["entry_n"]) - 70) / 25  # type: ignore[index]
    d2 = (float(params["exit_n"]) - 30) / 15  # type: ignore[index]
    return 0.004 * math.exp(-(d1**2 + d2**2))


@pytest.fixture
def parts(paper_journal: Journal) -> tuple[LearningLoop, PromotionPipeline, LearningStore]:
    store = LearningStore(paper_journal)
    alerts: list[tuple[str, str, str]] = []
    pipeline = PromotionPipeline(
        store,
        VersionRegistry(store),
        param_space=lambda s: TrendFollowing.parameters(),
        base_version=lambda s: TrendFollowing.version,
        alert=lambda level, code, message: alerts.append((level, code, message)),
        config=PipelineConfig(shadow_min_signals=5, shadow_floor_signals=3, min_backtest_trades=30),
    )
    pipeline.register_baseline(SID, defaults(), BASELINE, now=T0)
    loop = LearningLoop(
        journal=paper_journal,
        store=store,
        pipeline=pipeline,
        clock=FixedClock(NOW),
        strategies=lambda: [SID, "mean_reversion"],
        start_equity=lambda: D(100_000),
        regimes=RegimeService(store),
        reference_bars=lambda market: synthetic_bars(300),
        evaluator_for=lambda sid, cfg: Surface(crest),
        optimizer=OptimizerConfig(
            max_combinations=49, optimise=("entry_n", "exit_n"), min_trades=30, min_oos_trades=15
        ),
        ramp_active=lambda sid, tag: False,
    )
    return loop, pipeline, store


def record(journal: Journal, *trades: object) -> None:
    for t in trades:
        journal.record_trade(t)  # type: ignore[arg-type]


def test_nightly_writes_analytics_regimes_and_allocation_that_only_reduces(
    parts: tuple[LearningLoop, PromotionPipeline, LearningStore], paper_journal: Journal
) -> None:
    loop, _, store = parts
    record(
        paper_journal,
        *[
            trade(SID, pnl="30" if i % 3 else "-20", day=300 + i, regime="trend_low_vol")
            for i in range(40)
        ],
        *[
            trade(
                "mean_reversion", pnl="12" if i % 2 else "-14", day=300 + i, regime="trend_low_vol"
            )
            for i in range(40)
        ],
    )
    report = loop.run_nightly(NOW)
    assert report.stats and report.regimes["XNAS"].endswith("_vol")
    assert store.get("analytics") is not None and store.get("regime.XNAS") is not None
    allocation = report.allocations["XNAS"]
    assert sum(allocation.weights.values()) == pytest.approx(D(1), abs=D("0.00001"))
    assert all(D(0) < m <= D(1) for m in allocation.multipliers.values())
    book = AllocationBook(store)
    assert book.multiplier(SID, "XNAS") == allocation.multipliers[SID]
    assert book.multiplier("never_heard_of_it", "XNAS") == D(1)  # unknown: full size, never more
    assert book.multiplier(SID, "XNSE") == D(1)


def test_nightly_with_no_trades_is_harmless(
    parts: tuple[LearningLoop, PromotionPipeline, LearningStore],
) -> None:
    loop, *_ = parts
    report = loop.run_nightly(NOW)
    assert report.stats == {} and report.allocations == {} and report.demotions == []


def test_weekly_finds_a_plateau_runs_the_gates_and_stops_before_live(
    parts: tuple[LearningLoop, PromotionPipeline, LearningStore],
) -> None:
    loop, pipeline, _ = parts
    report = loop.run_weekly(NOW)
    assert report.outcomes[SID].accepted, report.outcomes[SID].reasons
    cid = report.submitted[SID]
    assert pipeline.get(cid).stage is Stage.SHADOW  # backtest passed: now beside live, not on it
    assert pipeline.registry.live(SID).tag == TrendFollowing.version  # type: ignore[union-attr]
    again = loop.run_weekly(NOW + timedelta(days=7))
    assert SID in again.skipped and "already in the pipeline" in again.skipped[SID]
    for _ in range(6):
        pipeline.record_shadow_signal(cid, hypothetical_pnl=D(20))
    third = loop.run_weekly(NOW + timedelta(days=14))
    assert third.shadow_results[cid] is Stage.AWAITING_APPROVAL
    assert pipeline.registry.live(SID).tag == TrendFollowing.version  # type: ignore[union-attr]  # the loop never approves


def test_a_person_approval_then_a_clean_ramp_completes_the_path_and_the_loop_notices(
    parts: tuple[LearningLoop, PromotionPipeline, LearningStore],
) -> None:
    loop, pipeline, _ = parts
    cid = loop.run_weekly(NOW).submitted[SID]
    for _ in range(6):
        pipeline.record_shadow_signal(cid, hypothetical_pnl=D(20))
    loop.run_weekly(NOW + timedelta(days=14))
    pipeline.approve(cid, approved_by="owner", now=NOW + timedelta(days=15))
    done = loop.run_weekly(NOW + timedelta(days=40))
    assert cid in done.ramps_completed and pipeline.get(cid).stage is Stage.LIVE_FULL


def test_a_failing_live_version_is_demoted_by_the_nightly_job_to_the_exact_previous_parameters(
    parts: tuple[LearningLoop, PromotionPipeline, LearningStore], paper_journal: Journal
) -> None:
    loop, pipeline, _ = parts
    cid = loop.run_weekly(NOW).submitted[SID]
    for _ in range(6):
        pipeline.record_shadow_signal(cid, hypothetical_pnl=D(20))
    loop.run_weekly(NOW + timedelta(days=14))
    pipeline.approve(cid, approved_by="owner", now=NOW + timedelta(days=15))
    tag = pipeline.get(cid).version_tag
    start = (NOW - T0).days + 16
    record(paper_journal, *[trade(SID, pnl="-60", day=start + i, version=tag) for i in range(40)])
    report = loop.run_nightly(NOW + timedelta(days=60))
    (demotion,) = [d for d in report.demotions if d.strategy_id == SID]
    assert demotion.reverted_to is not None and demotion.reverted_to.params == defaults()
    assert pipeline.registry.live(SID).params == defaults()  # type: ignore[union-attr]
    assert pipeline.get(cid).stage is Stage.DEMOTED


def test_weekly_without_an_evaluator_or_history_skips_with_a_reason(
    parts: tuple[LearningLoop, PromotionPipeline, LearningStore],
) -> None:
    loop, *_ = parts
    loop._evaluator_for = lambda sid, cfg: None
    assert "not enough history" in loop.run_weekly(NOW).skipped[SID]
    loop._evaluator_for = None
    assert "no evaluator" in loop.run_weekly(NOW).skipped[SID]
    loop._evaluator_for = lambda sid, cfg: Surface(crest)
    assert loop.run_weekly(NOW).skipped["mean_reversion"] == "no live version"


# --------------------------------------------------------------------------- C.7 guarantees
def _source(name: str) -> str:
    return (ROOT / "bot" / "learning" / name).read_text(encoding="utf-8")


def test_the_loop_never_calls_approve_and_the_package_never_writes_limits_or_touches_keys() -> None:
    for path in (ROOT / "bot" / "learning").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "approve":
                raise AssertionError(
                    f"{path.name} references .approve(): only a person's action may approve"
                )
            if isinstance(node, ast.Name | ast.Attribute):
                name = node.id if isinstance(node, ast.Name) else node.attr
                assert name not in {
                    "write_signed_limits",
                    "write_signed_ceilings",
                    "sign_file",
                    "get_key",
                    "KeyringKeyProvider",
                }, f"{path.name} mentions {name}"


def test_learning_store_cannot_leave_its_namespace(paper_journal: Journal) -> None:
    store = LearningStore(paper_journal)
    for bad in ("", "../risk.breakers", "/risk.limits", ".hidden", "a:b"):
        with pytest.raises(ValueError):
            store.put(bad, {"x": 1})
    store.put("x", {"ok": 1})
    assert (
        paper_journal.get_state("learning.x") is not None
        and paper_journal.get_state("risk.x") is None
    )

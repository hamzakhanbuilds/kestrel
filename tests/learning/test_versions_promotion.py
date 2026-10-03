"""Versions, rollback, promotion pipeline and auto-demotion (C.6, C.7)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from bot.core.journal import Journal
from bot.learning.promotion import (
    DemotionConfig,
    EvalMetrics,
    PipelineConfig,
    PromotionError,
    PromotionPipeline,
    Stage,
    beats,
)
from bot.learning.store import LearningStore
from bot.learning.versions import VersionError, VersionRegistry, params_hash
from bot.strategies.trend_following import TrendFollowing
from tests.learning.helpers import T0, trade

NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
SID = TrendFollowing.id
AFTER_LIVE = (NOW - T0).days + 5  # trade days (relative to T0) after the version went live
GOOD = EvalMetrics(oos_mar=D("1.5"), max_drawdown=D("0.10"), expectancy=D("12"), trades=80)
BASE = EvalMetrics(oos_mar=D("0.8"), max_drawdown=D("0.12"), expectancy=D("5"), trades=90)


def defaults() -> dict[str, D]:
    return {n: p.default for n, p in TrendFollowing.parameters().items()}


def changed(**over: str) -> dict[str, D]:
    return {**defaults(), **{k: D(v) for k, v in over.items()}}


@pytest.fixture
def store(paper_journal: Journal) -> LearningStore:
    return LearningStore(paper_journal)


class Alerts:
    def __init__(self) -> None:
        self.items: list[tuple[str, str, str]] = []

    def __call__(self, level: str, code: str, message: str) -> None:
        self.items.append((level, code, message))


@pytest.fixture
def alerts() -> Alerts:
    return Alerts()


@pytest.fixture
def pipeline(store: LearningStore, alerts: Alerts) -> PromotionPipeline:
    return PromotionPipeline(
        store,
        VersionRegistry(store),
        param_space=lambda sid: TrendFollowing.parameters(),
        base_version=lambda sid: TrendFollowing.version,
        alert=alerts,
        config=PipelineConfig(
            shadow_min_signals=5, shadow_min_weeks=4, shadow_floor_signals=3, min_backtest_trades=30
        ),
        demotion=DemotionConfig(last_trades=5),
    )


def a_param(name: str | None = None) -> tuple[str, D]:
    space = TrendFollowing.parameters()
    key = name or next(iter(space))
    p = space[key]
    other = p.low if p.default != p.low else p.high
    return key, other


def candidate_params() -> dict[str, D]:
    key, value = a_param()
    return {**defaults(), key: value}


# ------------------------------------------------------------------------- versions
def test_versions_are_immutable_hashed_and_deduplicated(store: LearningStore) -> None:
    reg = VersionRegistry(store)
    v1 = reg.register(SID, defaults(), base_version="1.0", origin="baseline", now=NOW)
    again = reg.register(SID, defaults(), base_version="1.0", origin="optimizer", now=NOW)
    assert again == v1 and v1.tag == "1.0" and v1.params_hash == params_hash(defaults())
    v2 = reg.register(
        SID, candidate_params(), base_version="1.0", origin="optimizer", now=NOW, parent_tag="1.0"
    )
    assert v2.tag == "1.0-r1" and [v.tag for v in reg.versions(SID)] == ["1.0", "1.0-r1"]
    assert reg.get(SID, "1.0-r1").params == candidate_params()
    with pytest.raises(VersionError):
        reg.get(SID, "9.9")


def test_a_tampered_version_is_refused(store: LearningStore) -> None:
    reg = VersionRegistry(store)
    reg.register(SID, defaults(), base_version="1.0", origin="baseline", now=NOW)
    doc = store.get(f"version.{SID}.1.0")
    assert doc is not None
    key = next(iter(doc["params"]))
    doc["params"][key] = "999"
    store.put(f"version.{SID}.1.0", doc)
    with pytest.raises(VersionError, match="hash"):
        reg.get(SID, "1.0")


def test_rollback_restores_the_exact_previous_parameters_and_skips_bad_versions(
    store: LearningStore,
) -> None:
    reg = VersionRegistry(store)
    v1 = reg.register(SID, defaults(), base_version="1.0", origin="baseline", now=NOW)
    v2 = reg.register(SID, candidate_params(), base_version="1.0", origin="optimizer", now=NOW)
    key, value = a_param(next(iter(TrendFollowing.parameters())))
    v3 = (
        reg.register(
            SID,
            {**defaults(), key: value + TrendFollowing.parameters()[key].step},
            base_version="1.0",
            origin="optimizer",
            now=NOW,
        )
        if value + TrendFollowing.parameters()[key].step <= TrendFollowing.parameters()[key].high
        else None
    )
    reg.set_live(SID, v1.tag, by="system", now=NOW, reason="baseline")
    reg.set_live(SID, v2.tag, by="owner", now=NOW, reason="approved")
    back = reg.rollback(SID, by="owner", now=NOW, reason="oops")
    assert back.params == v1.params and reg.live(SID) == v1
    assert [c.bad for c in reg.history(SID)][:2] == [False, True]
    # v2 is bad now: even if something else is live later, rolling back never returns to it
    if v3 is not None:
        reg.set_live(SID, v3.tag, by="owner", now=NOW, reason="approved")
        assert reg.rollback(SID, by="owner", now=NOW, reason="again").tag == v1.tag


def test_rollback_without_an_earlier_good_version_raises(store: LearningStore) -> None:
    reg = VersionRegistry(store)
    v1 = reg.register(SID, defaults(), base_version="1.0", origin="baseline", now=NOW)
    with pytest.raises(VersionError, match="earlier version"):
        reg.rollback(SID, by="x", now=NOW, reason="r")
    reg.set_live(SID, v1.tag, by="system", now=NOW, reason="baseline")
    with pytest.raises(VersionError):
        reg.rollback(SID, by="x", now=NOW, reason="r")
    assert reg.live("nothing") is None


# ------------------------------------------------------------------------- the beats() gate
@pytest.mark.parametrize(
    ("challenger", "incumbent", "fragment"),
    [
        (EvalMetrics(D("0.5"), D("0.10"), D(5), 80), BASE, "does not beat"),
        (EvalMetrics(D("2.0"), D("0.20"), D(5), 80), BASE, "drawdown"),
        (EvalMetrics(D("2.0"), D("0.10"), D(-1), 80), BASE, "expectancy"),
        (EvalMetrics(D("2.0"), D("0.10"), D(5), 10), BASE, "only 10"),
        (EvalMetrics(None, D("0.10"), D(5), 80), BASE, "cannot be computed"),
        (EvalMetrics(D("-0.2"), D("0.10"), D(5), 80), None, "not positive"),
    ],
)
def test_beats_rejects_each_failure_with_a_reason(
    challenger: EvalMetrics, incumbent: EvalMetrics | None, fragment: str
) -> None:
    ok, reasons = beats(challenger, incumbent)
    assert not ok and any(fragment in r for r in reasons)


def test_beats_accepts_a_better_challenger_and_a_first_positive_one() -> None:
    assert beats(GOOD, BASE) == (True, [])
    assert beats(GOOD, None)[0]
    assert beats(GOOD, EvalMetrics(None, D("0.2"), None, 0))[0]
    assert not beats(
        EvalMetrics(D("1.5"), D("0.12"), D(5), 80), EvalMetrics(D("1.5"), D("0.12"), D(5), 80)
    )[0]  # equal is not better


# ------------------------------------------------------------------------- the pipeline end to end
def started(pipeline: PromotionPipeline) -> str:
    pipeline.register_baseline(SID, defaults(), BASE, now=NOW)
    cand = pipeline.submit_candidate(
        SID, candidate_params(), source="optimizer", summary="wider channel", now=NOW
    )
    return cand.candidate_id


def test_full_promotion_path_with_shadow_approval_ramp_and_full_size(
    pipeline: PromotionPipeline,
) -> None:
    cid = started(pipeline)
    assert pipeline.get(cid).stage is Stage.CANDIDATE
    pipeline.record_backtest(cid, GOOD, None, now=NOW)
    assert pipeline.get(cid).stage is Stage.SHADOW
    for pnl in ("10", "-4", "8", "6", "-2"):
        pipeline.record_shadow_signal(cid, hypothetical_pnl=D(pnl))
    pipeline.evaluate_shadow(cid, now=NOW + timedelta(days=10), start_equity=D(10_000))
    assert pipeline.get(cid).stage is Stage.AWAITING_APPROVAL
    # nothing is live until a named person approves
    assert pipeline.registry.live(SID).tag == TrendFollowing.version  # type: ignore[union-attr]
    pipeline.approve(cid, approved_by="owner", now=NOW + timedelta(days=11))
    cand = pipeline.get(cid)
    live = pipeline.registry.live(SID)
    assert cand.stage is Stage.LIVE_RAMP and live is not None and live.tag == cand.version_tag
    assert (
        pipeline.advance_ramp(SID, cand.version_tag, ramp_active=True, now=NOW + timedelta(days=12))
        is None
    )
    done = pipeline.advance_ramp(
        SID, cand.version_tag, ramp_active=False, now=NOW + timedelta(days=25)
    )
    assert done is not None and pipeline.get(cid).stage is Stage.LIVE_FULL
    stages = [h["stage"] for h in pipeline.get(cid).history]
    assert stages == ["candidate", "shadow", "awaiting_approval", "live_ramp", "live_full"]


def test_a_losing_backtest_is_rejected_and_never_reaches_shadow(
    pipeline: PromotionPipeline,
) -> None:
    cid = started(pipeline)
    weak = EvalMetrics(D("0.4"), D("0.10"), D(5), 80)
    pipeline.record_backtest(cid, weak, None, now=NOW)
    cand = pipeline.get(cid)
    assert cand.stage is Stage.REJECTED and "backtest gate" in cand.history[-1]["note"]
    with pytest.raises(PromotionError, match="not shadow"):
        pipeline.record_shadow_signal(cid)


def test_shadow_waits_for_enough_evidence_and_rejects_a_bad_one(
    pipeline: PromotionPipeline,
) -> None:
    cid = started(pipeline)
    pipeline.record_backtest(cid, GOOD, None, now=NOW)
    pipeline.record_shadow_signal(cid, hypothetical_pnl=D(5))
    still = pipeline.evaluate_shadow(cid, now=NOW + timedelta(weeks=6), start_equity=D(10_000))
    assert (
        still.stage is Stage.SHADOW
    )  # one signal: even after the weeks have passed it is below the floor
    for pnl in ("-50", "-60", "10", "-30"):
        pipeline.record_shadow_signal(cid, hypothetical_pnl=D(pnl))
    judged = pipeline.evaluate_shadow(cid, now=NOW + timedelta(days=3), start_equity=D(10_000))
    assert judged.stage is Stage.REJECTED and "expectancy" in judged.history[-1]["note"]


def test_shadow_drawdown_worse_than_the_incumbent_is_rejected(pipeline: PromotionPipeline) -> None:
    cid = started(pipeline)
    pipeline.record_backtest(cid, GOOD, None, now=NOW)
    for pnl in ("400", "-700", "300", "500", "300"):
        pipeline.record_shadow_signal(cid, hypothetical_pnl=D(pnl))
    judged = pipeline.evaluate_shadow(
        cid, now=NOW + timedelta(days=2), start_equity=D(10_000), incumbent_max_drawdown=D("0.02")
    )
    assert judged.stage is Stage.REJECTED and "drawdown" in judged.history[-1]["note"]


def test_only_a_named_person_can_approve_and_only_from_the_right_stage(
    pipeline: PromotionPipeline,
) -> None:
    cid = started(pipeline)
    with pytest.raises(PromotionError, match="not awaiting_approval"):
        pipeline.approve(cid, approved_by="owner", now=NOW)
    pipeline.record_backtest(cid, GOOD, None, now=NOW)
    with pytest.raises(PromotionError, match="not awaiting_approval"):
        pipeline.approve(cid, approved_by="owner", now=NOW)
    for pnl in ("5", "5", "5", "5", "5"):
        pipeline.record_shadow_signal(cid, hypothetical_pnl=D(pnl))
    pipeline.evaluate_shadow(cid, now=NOW + timedelta(days=1), start_equity=D(10_000))
    with pytest.raises(PromotionError, match="name"):
        pipeline.approve(cid, approved_by="  ", now=NOW)
    assert pipeline.registry.live(SID).tag == TrendFollowing.version  # type: ignore[union-attr]


def test_the_customer_can_reject_before_live_but_not_after(pipeline: PromotionPipeline) -> None:
    cid = started(pipeline)
    pipeline.reject(cid, by="owner", reason="not convinced", now=NOW)
    assert pipeline.get(cid).stage is Stage.REJECTED
    with pytest.raises(PromotionError):
        pipeline.reject(cid, by="owner", reason="again", now=NOW)


def test_candidate_parameters_are_validated_against_the_strategy(
    pipeline: PromotionPipeline,
) -> None:
    pipeline.register_baseline(SID, defaults(), BASE, now=NOW)
    name, _ = a_param()
    with pytest.raises(PromotionError, match="exactly"):
        pipeline.submit_candidate(SID, {name: D(1)}, source="optimizer", summary="x", now=NOW)
    with pytest.raises(PromotionError, match="outside"):
        pipeline.submit_candidate(
            SID, {**defaults(), name: D(10**6)}, source="optimizer", summary="x", now=NOW
        )
    with pytest.raises(PromotionError, match="identical"):
        pipeline.submit_candidate(SID, defaults(), source="optimizer", summary="x", now=NOW)


def test_submitting_the_same_parameters_twice_returns_the_same_candidate(
    pipeline: PromotionPipeline,
) -> None:
    first = started(pipeline)
    again = pipeline.submit_candidate(
        SID, candidate_params(), source="distillation", summary="same", now=NOW
    )
    assert again.candidate_id == first and len(pipeline.candidates(SID)) == 1


def test_a_strategy_without_a_live_version_cannot_receive_candidates(
    pipeline: PromotionPipeline,
) -> None:
    with pytest.raises(PromotionError, match="baseline"):
        pipeline.submit_candidate(SID, candidate_params(), source="optimizer", summary="x", now=NOW)


# ------------------------------------------------------------------------- demotion and rollback
def go_live(pipeline: PromotionPipeline) -> str:
    cid = started(pipeline)
    pipeline.record_backtest(cid, GOOD, None, now=NOW)
    for _ in range(5):
        pipeline.record_shadow_signal(cid, hypothetical_pnl=D(5))
    pipeline.evaluate_shadow(cid, now=NOW + timedelta(days=1), start_equity=D(10_000))
    pipeline.approve(cid, approved_by="owner", now=NOW + timedelta(days=2))
    return cid


def test_drawdown_beyond_one_and_a_half_times_the_backtest_demotes_to_the_exact_previous_parameters(
    pipeline: PromotionPipeline, alerts: Alerts
) -> None:
    cid = go_live(pipeline)
    live_tag = pipeline.get(cid).version_tag
    at = NOW + timedelta(days=20)
    assert (
        pipeline.check_live(SID, now=at, live_max_drawdown=D("0.15"), recent_trades=[]) is None
    )  # 1.5 x 10 % is the limit
    result = pipeline.check_live(SID, now=at, live_max_drawdown=D("0.151"), recent_trades=[])
    assert result is not None and not result.needs_pause and result.reverted_to is not None
    assert (
        result.reverted_to.tag == TrendFollowing.version and result.reverted_to.params == defaults()
    )
    assert pipeline.registry.live(SID).params == defaults()  # type: ignore[union-attr]
    assert pipeline.get(cid).stage is Stage.DEMOTED and pipeline.get(cid).version_tag == live_tag
    assert alerts.items and alerts.items[-1][1] == "learning.demoted"


def test_negative_expectancy_over_the_last_n_trades_demotes_only_with_enough_trades(
    pipeline: PromotionPipeline,
) -> None:
    cid = go_live(pipeline)
    tag = pipeline.get(cid).version_tag
    at = NOW + timedelta(days=30)
    losing = [
        trade(SID, pnl="-10" if i else "5", day=AFTER_LIVE + i, version=tag) for i in range(5)
    ]
    for t in losing[:4]:
        assert (
            pipeline.check_live(SID, now=at, live_max_drawdown=D("0.01"), recent_trades=[t]) is None
        )
    assert (
        pipeline.check_live(SID, now=at, live_max_drawdown=D("0.01"), recent_trades=losing[:4])
        is None
    )  # only 4 of 5
    result = pipeline.check_live(SID, now=at, live_max_drawdown=D("0.01"), recent_trades=losing)
    assert result is not None and "expectancy" in result.reason


def test_trades_of_other_versions_do_not_count_toward_demotion(pipeline: PromotionPipeline) -> None:
    go_live(pipeline)
    old = [
        trade(SID, pnl="-10", day=AFTER_LIVE + i, version=TrendFollowing.version) for i in range(8)
    ]
    assert (
        pipeline.check_live(
            SID, now=NOW + timedelta(days=30), live_max_drawdown=D("0.01"), recent_trades=old
        )
        is None
    )


def test_demotion_with_no_fallback_asks_for_a_pause(
    pipeline: PromotionPipeline, alerts: Alerts
) -> None:
    pipeline.register_baseline(SID, defaults(), BASE, now=NOW)  # only the baseline is live
    result = pipeline.check_live(SID, now=NOW, live_max_drawdown=D("0.5"), recent_trades=[])
    assert result is not None and result.needs_pause and result.reverted_to is None
    assert alerts.items[-1][1] == "learning.demoted_no_fallback"


def test_manual_rollback_is_one_call_and_marks_the_candidate_demoted(
    pipeline: PromotionPipeline,
) -> None:
    cid = go_live(pipeline)
    target = pipeline.rollback(SID, by="owner", now=NOW + timedelta(days=9))
    assert target.params == defaults() and pipeline.get(cid).stage is Stage.DEMOTED
    with pytest.raises(VersionError):
        pipeline.rollback(SID, by="owner", now=NOW)  # nothing further back that is good


def test_pipeline_state_survives_a_restart(
    store: LearningStore, pipeline: PromotionPipeline
) -> None:
    cid = go_live(pipeline)
    fresh = PromotionPipeline(
        store,
        VersionRegistry(store),
        param_space=lambda s: TrendFollowing.parameters(),
        base_version=lambda s: TrendFollowing.version,
    )
    assert (
        fresh.get(cid).stage is Stage.LIVE_RAMP
        and fresh.candidates(SID, Stage.LIVE_RAMP)[0].candidate_id == cid
    )
    assert fresh.registry.live(SID).tag == pipeline.get(cid).version_tag  # type: ignore[union-attr]
    assert fresh.baseline_metrics(SID) == BASE and T0 < NOW
    with pytest.raises(PromotionError, match="unknown"):
        fresh.get("nope")

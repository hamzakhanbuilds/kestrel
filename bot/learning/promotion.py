"""The promotion pipeline and auto-demotion (TASK 4 C.6).

    candidate --walk-forward backtest--> SHADOW --(>= N signals or >= M weeks)--> AWAITING_APPROVAL
              --customer approves--> LIVE_RAMP (ramp-up size) --ramp-up over--> LIVE_FULL

A candidate advances only if it **beats the incumbent on out-of-sample MAR without a worse maximum drawdown** and has positive
expectancy; the same comparison guards the backtest and the shadow gates.  Nothing here approves for the customer: the learning
loop's own jobs stop at AWAITING_APPROVAL, and only :meth:`PromotionPipeline.approve` (called by the dashboard/CLI with a named
person) makes a version live.  Every version is immutable and tagged (see ``versions``); rollback restores the exact earlier
parameters.

Auto-demotion (:meth:`PromotionPipeline.check_live`) reverts to the last good version, and raises an alert, when a live version's
drawdown exceeds 1.5x its backtested maximum, or its expectancy over the last N trades is negative.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any

from bot.core.decimals import ZERO
from bot.core.ids import new_ulid
from bot.core.journal.records import TradeRecord
from bot.learning.store import LearningStore
from bot.learning.versions import StrategyVersion, VersionError, VersionRegistry
from bot.strategies.base import ParamSpace

__all__ = [
    "Candidate",
    "DemotionConfig",
    "DemotionResult",
    "EvalMetrics",
    "PipelineConfig",
    "PromotionError",
    "PromotionPipeline",
    "Stage",
    "beats",
]


class PromotionError(RuntimeError):
    pass


class Stage(StrEnum):
    CANDIDATE = "candidate"
    SHADOW = "shadow"
    AWAITING_APPROVAL = "awaiting_approval"
    LIVE_RAMP = "live_ramp"
    LIVE_FULL = "live_full"
    REJECTED = "rejected"
    DEMOTED = "demoted"

    @property
    def terminal(self) -> bool:
        return self in (Stage.REJECTED, Stage.DEMOTED, Stage.LIVE_FULL)


@dataclass(frozen=True)
class EvalMetrics:
    oos_mar: Decimal | None
    max_drawdown: Decimal  # fraction, positive
    expectancy: Decimal | None
    trades: int

    def to_doc(self) -> dict[str, Any]:
        return {
            "oos_mar": None if self.oos_mar is None else format(self.oos_mar, "f"),
            "max_drawdown": format(self.max_drawdown, "f"),
            "expectancy": None if self.expectancy is None else format(self.expectancy, "f"),
            "trades": self.trades,
        }

    @classmethod
    def from_doc(cls, doc: Mapping[str, Any]) -> EvalMetrics:
        return cls(
            None if doc["oos_mar"] is None else Decimal(doc["oos_mar"]),
            Decimal(doc["max_drawdown"]),
            None if doc["expectancy"] is None else Decimal(doc["expectancy"]),
            int(doc["trades"]),
        )


def beats(
    challenger: EvalMetrics, incumbent: EvalMetrics | None, *, min_trades: int = 30
) -> tuple[bool, list[str]]:
    """Does ``challenger`` beat ``incumbent`` on out-of-sample MAR without a worse drawdown?  Returns (verdict, reasons)."""
    reasons: list[str] = []
    if challenger.trades < min_trades:
        reasons.append(f"only {challenger.trades} out-of-sample trades (need {min_trades})")
    if challenger.expectancy is None or challenger.expectancy <= 0:
        reasons.append("expectancy is not positive")
    if challenger.oos_mar is None:
        reasons.append("out-of-sample MAR cannot be computed")
    elif incumbent is None or incumbent.oos_mar is None:
        if challenger.oos_mar <= 0:
            reasons.append("out-of-sample MAR is not positive")
    elif challenger.oos_mar <= incumbent.oos_mar:
        reasons.append(
            f"out-of-sample MAR {challenger.oos_mar:.2f} does not beat the incumbent's {incumbent.oos_mar:.2f}"
        )
    if incumbent is not None and challenger.max_drawdown > incumbent.max_drawdown:
        reasons.append(
            f"max drawdown {challenger.max_drawdown:.1%} is worse than the incumbent's {incumbent.max_drawdown:.1%}"
        )
    return not reasons, reasons


@dataclass(frozen=True)
class PipelineConfig:
    shadow_min_signals: int = 30  # N
    shadow_min_weeks: int = 4  # M
    shadow_floor_signals: int = 10  # never judge on fewer than this, even after M weeks
    min_backtest_trades: int = 30


@dataclass(frozen=True)
class DemotionConfig:
    drawdown_multiple: Decimal = Decimal("1.5")
    last_trades: int = (
        30  # N for the expectancy test; the test needs this many trades since the version went live
    )


@dataclass(frozen=True)
class DemotionResult:
    strategy_id: str
    reason: str
    reverted_to: StrategyVersion | None
    needs_pause: (
        bool  # no earlier good version exists: the strategy must be paused by the control plane
    )


@dataclass
class Candidate:
    candidate_id: str
    strategy_id: str
    version_tag: str
    source: str  # optimizer | distillation | manual
    summary: str
    stage: Stage
    incumbent_tag: str | None
    created_at: datetime
    code_diff: str | None = None  # a proposal from distillation: text only, never applied
    backtest: EvalMetrics | None = None
    incumbent_backtest: EvalMetrics | None = None
    shadow_started: datetime | None = None
    shadow_signals: int = 0
    shadow_pnl: list[Decimal] = field(default_factory=list)
    history: list[dict[str, str]] = field(default_factory=list)

    def to_doc(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "strategy_id": self.strategy_id,
            "version_tag": self.version_tag,
            "source": self.source,
            "summary": self.summary,
            "stage": self.stage.value,
            "incumbent_tag": self.incumbent_tag,
            "created_at": self.created_at.isoformat(),
            "code_diff": self.code_diff,
            "backtest": self.backtest.to_doc() if self.backtest else None,
            "incumbent_backtest": self.incumbent_backtest.to_doc()
            if self.incumbent_backtest
            else None,
            "shadow_started": self.shadow_started.isoformat() if self.shadow_started else None,
            "shadow_signals": self.shadow_signals,
            "shadow_pnl": [format(p, "f") for p in self.shadow_pnl],
            "history": self.history,
        }

    @classmethod
    def from_doc(cls, d: Mapping[str, Any]) -> Candidate:
        return cls(
            d["candidate_id"],
            d["strategy_id"],
            d["version_tag"],
            d["source"],
            d["summary"],
            Stage(d["stage"]),
            d["incumbent_tag"],
            datetime.fromisoformat(d["created_at"]),
            d.get("code_diff"),
            EvalMetrics.from_doc(d["backtest"]) if d.get("backtest") else None,
            EvalMetrics.from_doc(d["incumbent_backtest"]) if d.get("incumbent_backtest") else None,
            datetime.fromisoformat(d["shadow_started"]) if d.get("shadow_started") else None,
            int(d.get("shadow_signals", 0)),
            [Decimal(p) for p in d.get("shadow_pnl", [])],
            list(d.get("history", [])),
        )


Alert = Callable[[str, str, str], None]  # (level, code, message)


class PromotionPipeline:
    def __init__(
        self,
        store: LearningStore,
        registry: VersionRegistry,
        *,
        param_space: Callable[[str], ParamSpace],
        base_version: Callable[[str], str],
        alert: Alert | None = None,
        config: PipelineConfig | None = None,
        demotion: DemotionConfig | None = None,
    ) -> None:
        self._store, self.registry = store, registry
        self._space, self._base_version = param_space, base_version
        self._alert = alert or (lambda level, code, message: None)
        self.config, self.demotion = config or PipelineConfig(), demotion or DemotionConfig()

    # ------------------------------------------------------------------ persistence
    def _ids(self) -> list[str]:
        return list((self._store.get("candidates") or {}).get("ids", []))

    def get(self, candidate_id: str) -> Candidate:
        doc = self._store.get(f"candidate.{candidate_id}")
        if doc is None:
            raise PromotionError(f"unknown candidate {candidate_id!r}")
        return Candidate.from_doc(doc)

    def _save(self, c: Candidate) -> None:
        self._store.put(f"candidate.{c.candidate_id}", c.to_doc())

    def candidates(
        self, strategy_id: str | None = None, stage: Stage | None = None
    ) -> list[Candidate]:
        found = [self.get(i) for i in self._ids()]
        return [
            c
            for c in found
            if (strategy_id is None or c.strategy_id == strategy_id)
            and (stage is None or c.stage is stage)
        ]

    @staticmethod
    def _log(c: Candidate, stage: Stage, by: str, now: datetime, note: str) -> None:
        c.stage = stage
        c.history.append({"stage": stage.value, "at": now.isoformat(), "by": by, "note": note})

    # ------------------------------------------------------------------ baseline
    def register_baseline(
        self,
        strategy_id: str,
        params: Mapping[str, Decimal],
        metrics: EvalMetrics | None,
        *,
        now: datetime,
    ) -> StrategyVersion:
        """The version running today.  Made live (once) so there is always something to roll back to."""
        version = self.registry.register(
            strategy_id,
            params,
            base_version=self._base_version(strategy_id),
            origin="baseline",
            now=now,
        )
        if self.registry.live(strategy_id) is None:
            self.registry.set_live(
                strategy_id, version.tag, by="system", now=now, reason="baseline"
            )
        if metrics is not None:
            self._store.put(
                f"baseline.{strategy_id}", {"tag": version.tag, "metrics": metrics.to_doc()}
            )
        return version

    def baseline_metrics(self, strategy_id: str) -> EvalMetrics | None:
        doc = self._store.get(f"baseline.{strategy_id}")
        return EvalMetrics.from_doc(doc["metrics"]) if doc else None

    # ------------------------------------------------------------------ 1. candidate
    def submit_candidate(
        self,
        strategy_id: str,
        params: Mapping[str, Decimal],
        *,
        source: str,
        summary: str,
        now: datetime,
        code_diff: str | None = None,
    ) -> Candidate:
        space = self._space(strategy_id)
        unknown = set(params) - set(space)
        if unknown or set(space) - set(params):
            raise PromotionError(
                f"{strategy_id}: parameters must be exactly {sorted(space)} (got {sorted(params)})"
            )
        for name, value in params.items():
            if not space[name].low <= value <= space[name].high:
                raise PromotionError(
                    f"{strategy_id}: {name}={value} is outside [{space[name].low}, {space[name].high}]"
                )
        incumbent = self.registry.live(strategy_id)
        if incumbent is None:
            raise PromotionError(f"{strategy_id} has no live version: register the baseline first")
        version = self.registry.register(
            strategy_id,
            params,
            base_version=self._base_version(strategy_id),
            origin=source,
            now=now,
            parent_tag=incumbent.tag,
            note=summary[:200],
        )
        if version.tag == incumbent.tag:
            raise PromotionError("the candidate's parameters are identical to the live version")
        for existing in self.candidates(strategy_id):
            if existing.version_tag == version.tag and not existing.stage.terminal:
                return existing  # the same parameters are already in the pipeline
        cand = Candidate(
            new_ulid(),
            strategy_id,
            version.tag,
            source,
            summary[:400],
            Stage.CANDIDATE,
            incumbent.tag,
            now,
            code_diff,
        )
        self._log(cand, Stage.CANDIDATE, source, now, "submitted")
        self._save(cand)
        self._store.put("candidates", {"ids": [*self._ids(), cand.candidate_id]})
        return cand

    # ------------------------------------------------------------------ 2. walk-forward backtest -> SHADOW
    def record_backtest(
        self,
        candidate_id: str,
        challenger: EvalMetrics,
        incumbent: EvalMetrics | None,
        *,
        now: datetime,
    ) -> Candidate:
        c = self._expect(candidate_id, Stage.CANDIDATE)
        c.backtest, c.incumbent_backtest = (
            challenger,
            incumbent or self.baseline_metrics(c.strategy_id),
        )
        ok, reasons = beats(
            challenger, c.incumbent_backtest, min_trades=self.config.min_backtest_trades
        )
        if ok:
            c.shadow_started = now
            self._log(
                c,
                Stage.SHADOW,
                "pipeline",
                now,
                "walk-forward backtest passed; running in shadow beside live",
            )
        else:
            self._log(c, Stage.REJECTED, "pipeline", now, "backtest gate: " + "; ".join(reasons))
        self._save(c)
        return c

    # ------------------------------------------------------------------ 3. SHADOW -> AWAITING_APPROVAL
    def record_shadow_signal(
        self, candidate_id: str, *, hypothetical_pnl: Decimal | None = None
    ) -> Candidate:
        c = self._expect(candidate_id, Stage.SHADOW)
        c.shadow_signals += 1
        if hypothetical_pnl is not None:
            c.shadow_pnl.append(hypothetical_pnl)
        self._save(c)
        return c

    def evaluate_shadow(
        self,
        candidate_id: str,
        *,
        now: datetime,
        start_equity: Decimal,
        incumbent_max_drawdown: Decimal | None = None,
    ) -> Candidate:
        c = self._expect(candidate_id, Stage.SHADOW)
        assert c.shadow_started is not None
        weeks = (now - c.shadow_started) / timedelta(weeks=1)
        enough = (
            c.shadow_signals >= self.config.shadow_min_signals
            or weeks >= self.config.shadow_min_weeks
        ) and c.shadow_signals >= self.config.shadow_floor_signals
        if not enough:
            return c  # keep watching
        reasons: list[str] = []
        closed = len(c.shadow_pnl)
        expectancy = sum(c.shadow_pnl, ZERO) / closed if closed else None
        if expectancy is None or expectancy <= 0:
            reasons.append("shadow expectancy is not positive")
        drawdown = _drawdown(c.shadow_pnl, start_equity)
        reference = incumbent_max_drawdown
        if reference is None and c.incumbent_backtest is not None:
            reference = c.incumbent_backtest.max_drawdown
        if reference is not None and drawdown > reference:
            reasons.append(
                f"shadow drawdown {drawdown:.1%} is worse than the incumbent's {reference:.1%}"
            )
        if reasons:
            self._log(c, Stage.REJECTED, "pipeline", now, "shadow gate: " + "; ".join(reasons))
        else:
            self._log(
                c,
                Stage.AWAITING_APPROVAL,
                "pipeline",
                now,
                f"shadow passed ({c.shadow_signals} signals, {weeks:.1f} weeks)",
            )
        self._save(c)
        return c

    # ------------------------------------------------------------------ 4. customer approval -> LIVE_RAMP
    def approve(self, candidate_id: str, *, approved_by: str, now: datetime) -> Candidate:
        """Called by the dashboard or CLI for a named person.  The learning loop never calls this."""
        if not approved_by.strip():
            raise PromotionError("approval needs the name of the person approving")
        c = self._expect(candidate_id, Stage.AWAITING_APPROVAL)
        self.registry.set_live(
            c.strategy_id,
            c.version_tag,
            by=approved_by,
            now=now,
            reason=f"approved candidate {c.candidate_id}",
        )
        self._log(c, Stage.LIVE_RAMP, approved_by, now, "approved; live at ramp-up size")
        self._save(c)
        return c

    def reject(self, candidate_id: str, *, by: str, reason: str, now: datetime) -> Candidate:
        c = self.get(candidate_id)
        if c.stage.terminal or c.stage in (Stage.LIVE_RAMP,):
            raise PromotionError(
                f"a candidate in stage {c.stage.value} cannot be rejected (use rollback)"
            )
        self._log(c, Stage.REJECTED, by, now, reason)
        self._save(c)
        return c

    # ------------------------------------------------------------------ 5. ramp over -> LIVE_FULL
    def advance_ramp(
        self, strategy_id: str, version_tag: str, *, ramp_active: bool, now: datetime
    ) -> Candidate | None:
        """Called with the Risk Engine's ramp-up status (read-only): when it is over, the version is at full size."""
        for c in self.candidates(strategy_id, Stage.LIVE_RAMP):
            live = self.registry.live(strategy_id)
            if (
                c.version_tag == version_tag
                and live is not None
                and live.tag == version_tag
                and not ramp_active
            ):
                self._log(c, Stage.LIVE_FULL, "pipeline", now, "ramp-up complete: full size")
                self._save(c)
                return c
        return None

    # ------------------------------------------------------------------ auto-demotion and manual rollback
    def check_live(
        self,
        strategy_id: str,
        *,
        now: datetime,
        live_max_drawdown: Decimal,
        recent_trades: Sequence[TradeRecord],
    ) -> DemotionResult | None:
        live = self.registry.live(strategy_id)
        if live is None:
            return None
        reason: str | None = None
        backtested = self._backtested_drawdown(strategy_id, live.tag)
        if (
            backtested is not None
            and backtested > 0
            and live_max_drawdown > backtested * self.demotion.drawdown_multiple
        ):
            reason = (
                f"live drawdown {live_max_drawdown:.1%} is more than {self.demotion.drawdown_multiple}x "
                f"the backtested maximum {backtested:.1%}"
            )
        since = self._live_since(strategy_id)
        mine = [
            t
            for t in recent_trades
            if t.strategy_version == live.tag and (since is None or t.closed_at >= since)
        ]
        window = sorted(mine, key=lambda t: t.closed_at)[-self.demotion.last_trades :]
        if reason is None and len(window) >= self.demotion.last_trades:
            expectancy = sum((t.pnl_base.amount for t in window), ZERO) / len(window)
            if expectancy < 0:
                reason = (
                    f"expectancy over the last {len(window)} trades is negative ({expectancy:.2f})"
                )
        if reason is None:
            return None
        return self.demote(strategy_id, reason=reason, now=now)

    def demote(
        self, strategy_id: str, *, reason: str, now: datetime, by: str = "auto-demotion"
    ) -> DemotionResult:
        live = self.registry.live(strategy_id)
        try:
            reverted = self.registry.rollback(strategy_id, by=by, now=now, reason=reason)
        except VersionError:
            reverted = None
        for c in self.candidates(strategy_id):
            if (
                live is not None
                and c.version_tag == live.tag
                and c.stage in (Stage.LIVE_RAMP, Stage.LIVE_FULL)
            ):
                self._log(c, Stage.DEMOTED, by, now, reason)
                self._save(c)
        if reverted is not None:
            self._alert(
                "critical", "learning.demoted", f"{strategy_id} demoted to {reverted.tag}: {reason}"
            )
        else:
            self._alert(
                "critical",
                "learning.demoted_no_fallback",
                f"{strategy_id}: {reason}; no earlier good version, pause the strategy",
            )
        return DemotionResult(strategy_id, reason, reverted, reverted is None)

    def rollback(
        self, strategy_id: str, *, by: str, now: datetime, reason: str = "manual rollback"
    ) -> StrategyVersion:
        """One-click rollback to the last good version (raises :class:`VersionError` if there is none)."""
        live = self.registry.live(strategy_id)
        target = self.registry.rollback(strategy_id, by=by, now=now, reason=reason)
        for c in self.candidates(strategy_id):
            if (
                live is not None
                and c.version_tag == live.tag
                and c.stage in (Stage.LIVE_RAMP, Stage.LIVE_FULL)
            ):
                self._log(c, Stage.DEMOTED, by, now, reason)
                self._save(c)
        return target

    # ------------------------------------------------------------------ helpers
    def _expect(self, candidate_id: str, stage: Stage) -> Candidate:
        c = self.get(candidate_id)
        if c.stage is not stage:
            raise PromotionError(
                f"candidate {candidate_id} is in stage {c.stage.value}, not {stage.value}"
            )
        return c

    def _backtested_drawdown(self, strategy_id: str, tag: str) -> Decimal | None:
        for c in self.candidates(strategy_id):
            if c.version_tag == tag and c.backtest is not None:
                return c.backtest.max_drawdown
        baseline = self._store.get(f"baseline.{strategy_id}")
        if baseline and baseline["tag"] == tag:
            return EvalMetrics.from_doc(baseline["metrics"]).max_drawdown
        return None

    def _live_since(self, strategy_id: str) -> datetime | None:
        history = self.registry.history(strategy_id)
        return history[-1].at if history else None


def _drawdown(pnl: Sequence[Decimal], start_equity: Decimal) -> Decimal:
    equity = peak = start_equity
    worst = ZERO
    for p in pnl:
        equity += p
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, (peak - equity) / peak)
    return worst

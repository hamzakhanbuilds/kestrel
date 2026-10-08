"""The scheduled learning jobs (TASK 4 C): nightly analytics and allocation, weekly re-optimisation, monthly distillation.

Authority of this module, stated plainly because it is the point of the design:

* it **reads** the journal and the read-only risk view's numbers; it **writes** only under the ``learning.`` namespace of the
  journal's state table (analytics, regimes, allocations, versions, candidates);
* it **proposes** candidates and runs the gates; it advances a candidate at most to ``awaiting_approval``.  It never calls
  ``PromotionPipeline.approve`` (a test scans this file to prove it) and never touches limits, profiles, ceilings or keys;
* its only output the Risk Engine consumes is a size multiplier in ``(0, 1]`` per strategy and market (:class:`AllocationBook`),
  which can only make positions smaller;
* the one thing it may do to a *live* strategy by itself is **demote** it to the last good version when it is clearly failing
  (see ``promotion``): a move that reduces risk, is alerted, and is reversible.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from bot.backtest.engine import BacktestConfig
from bot.core.clock import Clock
from bot.core.journal import Journal
from bot.core.journal.records import TradeRecord
from bot.core.market import Bar
from bot.learning.allocation import (
    AllocationResult,
    ThompsonAllocator,
    downweight_negative_expectancy,
    pairwise_correlation,
    rewards_from_trades,
)
from bot.learning.analytics import (
    GroupKey,
    GroupStats,
    MeasuredCost,
    analyze,
    calibrate_costs,
    daily_equity_curve,
    measured_costs,
)
from bot.learning.distill import Distiller, Proposal, usable
from bot.learning.optimizer import Evaluator, OptimizationOutcome, OptimizerConfig, optimize
from bot.learning.promotion import DemotionResult, PromotionPipeline, Stage
from bot.learning.regime import RegimeService
from bot.learning.store import LearningStore
from bot.strategies.base import Strategy
from bot.strategies.registry import info

__all__ = ["AllocationBook", "LearningLoop", "MonthlyReport", "NightlyReport", "WeeklyReport"]

_ONE = Decimal(1)


class AllocationBook:
    """The latest allocation per market, as the Risk Engine's allocator-weight source (always in (0, 1])."""

    def __init__(self, store: LearningStore) -> None:
        self._store = store

    def save(self, market: str, result: AllocationResult) -> None:
        doc = self._store.get("allocation") or {}
        doc[market] = {
            "as_of": result.as_of.isoformat(),
            "regime": result.regime,
            "weights": {s: format(w, "f") for s, w in result.weights.items()},
            "multipliers": {s: format(m, "f") for s, m in result.multipliers.items()},
            "notes": list(result.notes),
        }
        self._store.put("allocation", doc)

    def latest(self, market: str) -> dict[str, Decimal] | None:
        entry = (self._store.get("allocation") or {}).get(market)
        return {s: Decimal(w) for s, w in entry["weights"].items()} if entry else None

    def latest_date(self, market: str) -> date | None:
        entry = (self._store.get("allocation") or {}).get(market)
        return date.fromisoformat(entry["as_of"]) if entry else None

    def multiplier(self, strategy_id: str, market: str) -> Decimal:
        """Size multiplier for the Risk Engine.  Unknown strategy or market: full size (the allocator only ever reduces)."""
        entry = (self._store.get("allocation") or {}).get(market)
        if not entry or strategy_id not in entry["multipliers"]:
            return _ONE
        return min(_ONE, max(Decimal("0.000001"), Decimal(entry["multipliers"][strategy_id])))


@dataclass
class NightlyReport:
    day: date
    stats: dict[GroupKey, GroupStats] = field(default_factory=dict)
    costs: dict[str, MeasuredCost] = field(default_factory=dict)
    regimes: dict[str, str] = field(default_factory=dict)
    allocations: dict[str, AllocationResult] = field(default_factory=dict)
    demotions: list[DemotionResult] = field(default_factory=list)
    calibrated_costs: BacktestConfig | None = None
    flags: dict[str, str] = field(default_factory=dict)  # strategy -> negative-expectancy note


@dataclass
class WeeklyReport:
    outcomes: dict[str, OptimizationOutcome] = field(default_factory=dict)
    submitted: dict[str, str] = field(default_factory=dict)  # strategy -> candidate id
    shadow_results: dict[str, Stage] = field(
        default_factory=dict
    )  # candidate id -> stage after evaluation
    ramps_completed: list[str] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)


@dataclass
class MonthlyReport:
    proposals: dict[str, list[Proposal]] = field(default_factory=dict)
    submitted: dict[str, list[str]] = field(default_factory=dict)
    discarded: dict[str, list[str]] = field(default_factory=dict)


class LearningLoop:
    def __init__(
        self,
        *,
        journal: Journal,
        store: LearningStore,
        pipeline: PromotionPipeline,
        clock: Clock,
        strategies: Callable[[], Sequence[str]],
        start_equity: Callable[[], Decimal],
        regimes: RegimeService | None = None,
        reference_bars: Callable[[str], Sequence[Bar]] | None = None,
        allocator: ThompsonAllocator | None = None,
        evaluator_for: Callable[[str, BacktestConfig], Evaluator | None] | None = None,
        base_backtest: BacktestConfig | None = None,
        optimizer: OptimizerConfig | None = None,
        distiller: Distiller | None = None,
        ramp_active: Callable[[str, str], bool] | None = None,
        shadow_start_equity: Callable[[], Decimal] | None = None,
        contract_of: Callable[[str], tuple[Decimal, Decimal] | None] | None = None,
    ) -> None:
        self.journal, self.store, self.pipeline, self.clock = journal, store, pipeline, clock
        self._strategies, self._equity = strategies, start_equity
        self.regimes, self._bars = regimes, reference_bars
        self.allocator = allocator or ThompsonAllocator()
        self.book = AllocationBook(store)
        self._evaluator_for, self._base = evaluator_for, base_backtest or BacktestConfig()
        self._opt_cfg, self.distiller = optimizer or OptimizerConfig(), distiller
        self._ramp_active = ramp_active
        self._contract_of = contract_of  # key -> (multiplier, price divisor) for measured fee rates
        self._shadow_equity = shadow_start_equity or start_equity

    # ------------------------------------------------------------------ nightly
    def run_nightly(self, now: datetime | None = None) -> NightlyReport:
        now = now or self.clock.now()
        report = NightlyReport(now.date())
        trades = self.journal.trades()
        report.stats = analyze(trades, start_equity=self._equity())
        report.costs = measured_costs(trades, contract_of=self._contract_of)
        report.calibrated_costs = calibrate_costs(self._base, report.costs)
        self.store.put(
            "analytics",
            {
                "as_of": now.isoformat(),
                "groups": {
                    f"{k.strategy_id}|{k.market}|{k.regime}": {
                        "trades": s.trades,
                        "expectancy": None if s.expectancy is None else format(s.expectancy, "f"),
                        "win_rate": None if s.win_rate is None else format(s.win_rate, "f"),
                        "sharpe": None if s.sharpe is None else format(s.sharpe, "f"),
                        "max_drawdown": format(s.max_drawdown, "f"),
                    }
                    for k, s in report.stats.items()
                },
            },
        )
        markets = sorted({t.market for t in trades})
        if self.regimes is not None and self._bars is not None:
            for market in markets:
                bars = self._bars(market)
                found = self.regimes.update(market, bars) if bars else None
                if found is not None:
                    report.regimes[market] = found.label
        self._allocate(report, trades, markets, now)
        report.demotions = self._demotion_checks(trades, now)
        return report

    def _allocate(
        self,
        report: NightlyReport,
        trades: Sequence[TradeRecord],
        markets: Sequence[str],
        now: datetime,
    ) -> None:
        active = list(dict.fromkeys(self._strategies()))
        if len(active) < 1:
            return
        observations = rewards_from_trades(trades)
        daily: dict[str, dict[date, float]] = defaultdict(lambda: defaultdict(float))
        for t in trades:
            daily[t.strategy_id][t.closed_at.date()] += float(t.pnl_base.amount)
        correlation = pairwise_correlation(daily)
        for market in markets:
            regime = report.regimes.get(market) or "unknown"
            previous = self.book.latest(market)
            if previous is not None and set(previous) != set(active):
                previous = None  # the set of strategies changed: nothing to rate-limit against
            result = self.allocator.allocate(
                active,
                regime,
                observations,
                as_of=now.date(),
                previous=previous,
                previous_as_of=self.book.latest_date(market) if previous is not None else None,
                correlation=correlation,
            )
            result = downweight_negative_expectancy(result, trades, self.allocator.config)
            report.flags.update(result.flags)
            self.book.save(market, result)
            report.allocations[market] = result

    def _demotion_checks(
        self, trades: Sequence[TradeRecord], now: datetime
    ) -> list[DemotionResult]:
        out: list[DemotionResult] = []
        for strategy_id in dict.fromkeys(self._strategies()):
            live = self.pipeline.registry.live(strategy_id)
            if live is None:
                continue
            mine = [
                t for t in trades if t.strategy_id == strategy_id and t.strategy_version == live.tag
            ]
            since = self.pipeline.registry.history(strategy_id)[-1].at
            recent = [t for t in mine if t.closed_at >= since]
            curve = daily_equity_curve(recent, self._equity())
            drawdown = Decimal(0)
            peak = Decimal(0)
            for _, equity in curve:
                peak = max(peak, equity)
                if peak > 0:
                    drawdown = max(drawdown, (peak - equity) / peak)
            result = self.pipeline.check_live(
                strategy_id, now=now, live_max_drawdown=drawdown, recent_trades=mine
            )
            if result is not None:
                out.append(result)
        return out

    # ------------------------------------------------------------------ weekly
    def run_weekly(self, now: datetime | None = None) -> WeeklyReport:
        now = now or self.clock.now()
        report = WeeklyReport()
        calibrated = calibrate_costs(
            self._base, measured_costs(self.journal.trades(), contract_of=self._contract_of)
        )
        for strategy_id in dict.fromkeys(self._strategies()):
            self._optimise_one(strategy_id, calibrated, now, report)
        for cand in self.pipeline.candidates(stage=Stage.SHADOW):
            judged = self.pipeline.evaluate_shadow(
                cand.candidate_id, now=now, start_equity=self._shadow_equity()
            )
            report.shadow_results[cand.candidate_id] = judged.stage
        if self._ramp_active is not None:
            for cand in self.pipeline.candidates(stage=Stage.LIVE_RAMP):
                active = self._ramp_active(cand.strategy_id, cand.version_tag)
                if (
                    self.pipeline.advance_ramp(
                        cand.strategy_id, cand.version_tag, ramp_active=active, now=now
                    )
                    is not None
                ):
                    report.ramps_completed.append(cand.candidate_id)
        return report

    def _optimise_one(
        self, strategy_id: str, config: BacktestConfig, now: datetime, report: WeeklyReport
    ) -> None:
        if self._evaluator_for is None:
            report.skipped[strategy_id] = "no evaluator configured"
            return
        live = self.pipeline.registry.live(strategy_id)
        if live is None:
            report.skipped[strategy_id] = "no live version"
            return
        if any(
            not c.stage.terminal and c.stage is not Stage.LIVE_RAMP
            for c in self.pipeline.candidates(strategy_id)
        ):
            report.skipped[strategy_id] = "a candidate is already in the pipeline"
            return
        evaluator = self._evaluator_for(strategy_id, config)
        if evaluator is None:
            report.skipped[strategy_id] = "not enough history to evaluate"
            return
        cls = self._class_of(strategy_id)
        outcome = optimize(cls, evaluator, live.params, self._opt_cfg)
        report.outcomes[strategy_id] = outcome
        self.store.put(
            f"optimizer.{strategy_id}",
            {
                "at": now.isoformat(),
                "accepted": outcome.accepted,
                "reasons": outcome.reasons,
                "trials": outcome.trials,
                "dsr": outcome.dsr,
                "pbo": outcome.pbo,
            },
        )
        if not outcome.accepted or outcome.params is None or outcome.out_of_sample is None:
            return
        cand = self.pipeline.submit_candidate(
            strategy_id,
            outcome.params,
            source="optimizer",
            summary=f"weekly walk-forward re-optimisation (DSR {outcome.dsr:.2f}, PBO {outcome.pbo:.2f})"
            if outcome.dsr is not None and outcome.pbo is not None
            else "weekly walk-forward re-optimisation",
            now=now,
        )
        report.submitted[strategy_id] = cand.candidate_id
        if cand.stage is Stage.CANDIDATE:
            self.pipeline.record_backtest(
                cand.candidate_id, outcome.out_of_sample, outcome.incumbent_out_of_sample, now=now
            )

    @staticmethod
    def _class_of(strategy_id: str) -> type[Strategy]:
        return info(strategy_id).cls

    # ------------------------------------------------------------------ monthly
    async def run_monthly(
        self,
        now: datetime | None = None,
        *,
        stats_for: Callable[[str], Mapping[str, object]] | None = None,
    ) -> MonthlyReport:
        now = now or self.clock.now()
        report = MonthlyReport()
        if self.distiller is None:
            return report
        since = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        since = (
            since.replace(year=since.year - 1, month=12)
            if since.month == 1
            else since.replace(month=since.month - 1)
        )
        for strategy_id in dict.fromkeys(self._strategies()):
            if self.pipeline.registry.live(strategy_id) is None:
                continue
            stats = stats_for(strategy_id) if stats_for else {}
            proposals = await self.distiller.propose(strategy_id, stats, since)
            report.proposals[strategy_id] = proposals
            report.discarded[strategy_id] = [
                f"{p.title}: {p.discarded_reason}" for p in proposals if not p.usable
            ]
            for p in usable(proposals):
                assert p.params is not None
                try:
                    cand = self.pipeline.submit_candidate(
                        strategy_id,
                        p.params,
                        source="distillation",
                        summary=p.summary,
                        now=now,
                        code_diff=p.diff,
                    )
                except Exception as exc:  # a bad proposal never stops the others
                    report.discarded[strategy_id].append(f"{p.title}: {exc}")
                    continue
                report.submitted.setdefault(strategy_id, []).append(cand.candidate_id)
        return report

"""Corporate actions in the running bot (SPEC §15 bug class #20): splits and bonuses rescale positions, stops and history.

Sources: ``<data_dir>/corporate_actions.yaml`` (maintained by the customer or supplied by the seller; re-read when it changes) and
any adapter or data source that offers ``corporate_actions()``.  An action becomes due ``lead`` before its ``effective_ts`` (the
first moment the market trades ex-entitlement), so the book is rescaled before the first ex-entitlement quote can trigger a stop
on what would look like a crash.  ``bot.oms.corporate.apply_corporate_action`` does the order-system part exactly once (it
records the action before changing anything); this module also back-adjusts the bars the strategies and the Risk Engine read,
but only for actions that became due while this process was running: history loaded after the action comes from the broker,
which serves it adjusted.

File format::

    actions:
      - {instrument_key: "XNSE:INFY", action_type: bonus, ex_date: 2026-11-20,
         effective_ts: "2026-11-20T03:45:00Z", ratio_new: 2, ratio_old: 1, source: "NSE circular ..."}
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from pathlib import Path

from bot.core.dataio import load_yaml
from bot.data.corporate_actions import ActionType, CorporateAction
from bot.oms import OrderManager
from bot.oms.corporate import apply_corporate_action
from bot.risk.alerts import AlertLevel
from bot.runtime.state import BarStore

__all__ = ["CorporateActionFile", "CorporateActionRunner"]

Source = Callable[[], Awaitable[Sequence[CorporateAction]]]


class CorporateActionFile:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._stamp: tuple[int, int] | None = None
        self._actions: list[CorporateAction] = []
        self.problem: str | None = None

    async def __call__(self) -> list[CorporateAction]:
        if not self.path.exists():
            self._actions, self._stamp, self.problem = [], None, None
            return []
        st = self.path.stat()
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp != self._stamp:
            self._stamp = stamp
            try:
                raw = load_yaml(self.path) or {}
                self._actions = [CorporateAction.model_validate(a) for a in raw.get("actions", [])]
                self.problem = None
            except Exception as exc:  # keep the last good list; say what is wrong
                self.problem = f"{self.path}: {type(exc).__name__}: {exc}"
        return list(self._actions)


class CorporateActionRunner:
    def __init__(
        self,
        oms: OrderManager,
        bars: BarStore,
        sources: Sequence[Source],
        *,
        lead: timedelta = timedelta(minutes=15),
        started_at: datetime | None = None,
    ) -> None:
        self.oms, self.bars, self.sources, self.lead = oms, bars, list(sources), lead
        self.started_at = started_at or oms.clock.now()
        self._handled: set[tuple[str, str, str]] = set()
        self._problems: dict[int, str | None] = {}

    async def tick(self) -> list[CorporateAction]:
        """Apply every action that is due and not handled yet; returns those applied now."""
        now = self.oms.clock.now()
        actions: list[CorporateAction] = []
        for i, source in enumerate(self.sources):
            try:
                actions += await source()
            except Exception as exc:
                self._report(i, f"{type(exc).__name__}: {exc}")
                continue
            self._report(i, getattr(source, "problem", None))
        applied: list[CorporateAction] = []
        for action in sorted(actions, key=lambda a: a.effective_ts):
            ident = (action.instrument_key, action.action_type.value, action.ex_date.isoformat())
            if ident in self._handled or now < action.effective_ts - self.lead:
                continue
            self._handled.add(ident)
            await apply_corporate_action(self.oms, action)  # idempotent across restarts
            if (
                action.action_type in (ActionType.SPLIT, ActionType.BONUS)
                and action.effective_ts - self.lead > self.started_at
            ):
                changed = self.bars.adjust(action.instrument_key, [action])
                if changed:
                    self.oms.alert(
                        AlertLevel.INFO,
                        "runtime.history_adjusted",
                        f"{action.instrument_key}: {changed} bar(s) back-adjusted for the "
                        f"{action.action_type.value}",
                    )
            applied.append(action)
        return applied

    def _report(self, index: int, problem: str | None) -> None:
        if problem and self._problems.get(index) != problem:
            self.oms.alert(AlertLevel.WARNING, "runtime.corporate_actions_unreadable", problem)
        self._problems[index] = problem

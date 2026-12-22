"""Per-day token and cost budget with graceful degradation, recorded in the journal.

When the soft budget is spent only *essential* roles run; at the hard cap nothing runs.  Running out
of budget never blocks trading or stops: callers get :class:`BudgetExhausted` and carry on without
the AI (a trade review is simply skipped).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Protocol

from bot.ai.client import Usage
from bot.ai.config import AiConfig, ModelPrice, Role

__all__ = [
    "BudgetExhausted",
    "DayUsage",
    "JournalUsageStore",
    "MemoryUsageStore",
    "TokenBudget",
    "UsageStore",
    "cost_usd",
]

_MILLION = Decimal(1_000_000)


class BudgetExhausted(RuntimeError):
    def __init__(self, role: Role, reason: str) -> None:
        super().__init__(f"AI budget: {reason} (role {role.value})")
        self.role = role


def cost_usd(price: ModelPrice, usage: Usage, *, batch: bool = False) -> Decimal:
    base = (
        Decimal(usage.input_tokens) * price.input
        + Decimal(usage.output_tokens) * price.output
        + Decimal(usage.cache_read_tokens) * price.input * price.cache_read_multiplier
        + Decimal(usage.cache_write_tokens) * price.input * price.cache_write_multiplier
    ) / _MILLION
    return base * price.batch_multiplier if batch else base


@dataclass
class DayUsage:
    day: str
    calls: int = 0
    tokens: int = 0
    cost_usd: Decimal = Decimal(0)
    by_role: dict[str, dict[str, str]] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "day": self.day,
            "calls": self.calls,
            "tokens": self.tokens,
            "cost_usd": str(self.cost_usd),
            "by_role": self.by_role or {},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DayUsage:
        return cls(
            str(data["day"]),
            int(data["calls"]),
            int(data["tokens"]),
            Decimal(str(data["cost_usd"])),
            dict(data.get("by_role") or {}),
        )


class UsageStore(Protocol):
    def load(self, day: date) -> DayUsage | None: ...

    def save(self, usage: DayUsage) -> None: ...


class MemoryUsageStore:
    def __init__(self) -> None:
        self._days: dict[str, DayUsage] = {}

    def load(self, day: date) -> DayUsage | None:
        return self._days.get(day.isoformat())

    def save(self, usage: DayUsage) -> None:
        self._days[usage.day] = usage


class JournalUsageStore:
    """Tokens and cost per day, persisted in the journal's ``kv_state`` (every write is also an
    audited ``STATE_CHANGE`` event)."""

    def __init__(self, journal: Any) -> None:
        self._journal = journal

    def load(self, day: date) -> DayUsage | None:
        got = self._journal.get_state(f"ai.usage.{day.isoformat()}")
        return DayUsage.from_dict(got[0]) if got else None

    def save(self, usage: DayUsage) -> None:
        self._journal.put_state(f"ai.usage.{usage.day}", usage.as_dict())


class TokenBudget:
    def __init__(self, config: AiConfig, store: UsageStore) -> None:
        self._config, self._store = config, store

    def _today(self, day: date) -> DayUsage:
        return self._store.load(day) or DayUsage(day.isoformat(), by_role={})

    def used(self, day: date) -> DayUsage:
        return self._today(day)

    def check(self, role: Role, day: date) -> None:
        cfg, used = self._config, self._today(day)
        cost_frac = (
            used.cost_usd / cfg.daily_cost_cap_usd if cfg.daily_cost_cap_usd > 0 else Decimal(1)
        )
        tok_frac = Decimal(used.tokens) / Decimal(cfg.daily_token_cap)
        worst = max(cost_frac, tok_frac)
        if worst >= 1:
            raise BudgetExhausted(role, "daily cap reached")
        if worst >= cfg.soft_budget_fraction and not role.essential:
            raise BudgetExhausted(role, "soft budget spent; only essential roles run")

    def record(
        self,
        role: Role,
        model: str,
        usage: Usage,
        day: date,
        *,
        batch: bool = False,
        charged: Decimal | None = None,
    ) -> Decimal:
        cost = (
            cost_usd(self._config.price_for(model), usage, batch=batch)
            if charged is None
            else charged
        )
        used = self._today(day)
        used.calls += 1
        used.tokens += usage.total
        used.cost_usd += cost
        by_role = used.by_role if used.by_role is not None else {}
        entry = by_role.setdefault(role.value, {"calls": "0", "tokens": "0", "cost_usd": "0"})
        entry["calls"] = str(int(entry["calls"]) + 1)
        entry["tokens"] = str(int(entry["tokens"]) + usage.total)
        entry["cost_usd"] = str(Decimal(entry["cost_usd"]) + cost)
        used.by_role = by_role
        self._store.save(used)
        return cost

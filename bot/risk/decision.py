"""The Risk Engine's output: an auditable decision with every check's result."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from bot.core.money import Money
from bot.core.orders import OrderRequest
from bot.risk.sizing import SizingResult
from bot.risk.tokens import ApprovalKind, ApprovedOrder

__all__ = ["CheckOutcome", "CheckResult", "Decision"]


class CheckOutcome(StrEnum):
    PASS = "pass"  # noqa: S105 - not a password
    FAIL = "fail"
    SKIPPED = "skipped"  # not applicable (e.g. options check for an equity)
    NOT_RUN = "not_run"  # an earlier check already rejected the order


@dataclass(frozen=True)
class CheckResult:
    name: str
    outcome: CheckOutcome
    reason: str = ""
    fault: bool = False  # True: rejected because something is broken/missing (alert raised)
    details: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Decision:
    decision_id: str
    kind: ApprovalKind
    approved: bool
    reason: str
    rejected_by: str | None
    fault: bool
    checks: tuple[CheckResult, ...]
    evaluated_at: datetime
    sizing: SizingResult | None = None
    approved_orders: tuple[ApprovedOrder, ...] = ()
    limits_sha256: str | None = None
    shadow_would_approve: bool | None = None
    preview_request: OrderRequest | None = (
        None  # a preview only: the order that would have been sent
    )
    preview_notional: Money | None = None

    @property
    def approved_order(self) -> ApprovedOrder | None:
        return self.approved_orders[0] if self.approved_orders else None

    def check(self, name: str) -> CheckResult | None:
        for result in self.checks:
            if result.name == name:
                return result
        return None

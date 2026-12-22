"""The customer's price and loss alert rules.

Split out of ``bot.interfaces.service``.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # the desk imports this module
    pass
from bot.interfaces.service_accounts import PlaneAccounts
from bot.interfaces.service_types import ALERT_KINDS, AlertRule, ControlError


class PlaneAlerts(PlaneAccounts):
    """The customer's price and loss alert rules."""

    # ================================================================== alert rules
    def alert_rules(self) -> list[AlertRule]:
        found = self.journal.get_state("interfaces.alert_rules")
        rows = found[0].get("rules", []) if found else []
        return [
            AlertRule(
                r["rule_id"],
                r["kind"],
                Decimal(r["threshold"]),
                r.get("instrument_key"),
                r["created_by"],
                datetime.fromisoformat(r["created_at"]),
                bool(r.get("fired", False)),
            )
            for r in rows
        ]

    def _save_rules(self, rules: Sequence[AlertRule]) -> None:
        self.journal.put_state(
            "interfaces.alert_rules",
            {
                "rules": [
                    {
                        "rule_id": r.rule_id,
                        "kind": r.kind,
                        "threshold": format(r.threshold, "f"),
                        "instrument_key": r.instrument_key,
                        "created_by": r.created_by,
                        "created_at": r.created_at.isoformat(),
                        "fired": r.fired,
                    }
                    for r in rules
                ]
            },
        )

    def set_alert(
        self, kind: str, threshold: Decimal, instrument_key: str | None, *, by: str, source: str
    ) -> AlertRule:
        if kind not in ALERT_KINDS:
            raise ControlError(
                f"unknown alert kind {kind!r}; choose one of {', '.join(ALERT_KINDS)}"
            )
        if not threshold.is_finite() or threshold <= 0:
            raise ControlError("the alert threshold must be a positive number")
        if kind.startswith("price_") and not instrument_key:
            raise ControlError("a price alert needs an instrument")
        self._audit(
            "set_alert", by, source, kind=kind, threshold=threshold, instrument=instrument_key
        )
        rules = self.alert_rules()
        rule = AlertRule(
            f"a{len(rules) + 1}-{int(self.clock.now().timestamp())}",
            kind,
            threshold,
            instrument_key,
            by,
            self.clock.now(),
        )
        self._save_rules([*rules, rule])
        return rule

    def evaluate_alert_rules(
        self, *, drawdown_pct: Decimal | None, daily_loss_pct: Decimal | None
    ) -> list[AlertRule]:
        """Rules that fire now (each fires once).  The caller pushes them to the notifiers."""
        fired: list[AlertRule] = []
        updated: list[AlertRule] = []
        for r in self.alert_rules():
            hit = False
            if not r.fired:
                if r.kind == "drawdown_pct" and drawdown_pct is not None:
                    hit = drawdown_pct >= r.threshold
                elif r.kind == "daily_loss_pct" and daily_loss_pct is not None:
                    hit = daily_loss_pct >= r.threshold
                elif r.instrument_key is not None:
                    quote = self.oms.quotes.get(r.instrument_key)
                    price = quote.reference_price if quote else None
                    if price is not None:
                        hit = (
                            price >= r.threshold
                            if r.kind == "price_above"
                            else price <= r.threshold
                        )
            if hit:
                fired.append(r)
                updated.append(
                    AlertRule(
                        r.rule_id,
                        r.kind,
                        r.threshold,
                        r.instrument_key,
                        r.created_by,
                        r.created_at,
                        True,
                    )
                )
            else:
                updated.append(r)
        if fired:
            self._save_rules(updated)
        return fired

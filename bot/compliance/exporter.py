"""The one exporter the dashboard, the CLI and Telegram use (implements ``ControlPlane``'s ``ComplianceExporter``)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal

from bot.compliance.audit import AuditExporter
from bot.compliance.strategy_docs import build_docs, render_json, render_markdown
from bot.compliance.tax import TaxLotExporter
from bot.core.journal import Journal
from bot.risk.limits import RiskLimits

__all__ = ["ComplianceExporterImpl"]

KINDS = ("audit_trail", "tax_lots", "strategy_docs")


class ComplianceExporterImpl:
    def __init__(
        self,
        journal: Journal,
        *,
        strategies: Callable[[], Sequence[tuple[str, str, Mapping[str, Decimal]]]],
        limits: Callable[[], RiskLimits],
        algo_ids: Callable[[], Mapping[str, str]] = dict,
    ) -> None:
        self.audit, self.tax = AuditExporter(journal), TaxLotExporter(journal)
        self._strategies, self._limits, self._algo_ids = strategies, limits, algo_ids

    def kinds(self) -> Sequence[str]:
        return KINDS

    def export(
        self, kind: str, fmt: str, *, since: datetime | None = None, until: datetime | None = None
    ) -> bytes:
        if fmt not in ("csv", "json"):
            raise ValueError("format must be csv or json")
        if kind == "audit_trail":
            return self.audit.csv(since, until) if fmt == "csv" else self.audit.json(since, until)
        if kind == "tax_lots":
            return self.tax.csv(since, until) if fmt == "csv" else self.tax.json(since, until)
        if kind == "strategy_docs":
            docs = build_docs(self._strategies(), self._limits(), algo_ids=self._algo_ids())
            return (render_json(docs) if fmt == "json" else render_markdown(docs)).encode("utf-8")
        raise ValueError(f"unknown export {kind!r}; available: {', '.join(KINDS)}")

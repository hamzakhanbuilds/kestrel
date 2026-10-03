"""Audit trail, tax lots, strategy documents, retention, and the gate inside the OMS."""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest

from bot.compliance.audit import AuditExporter
from bot.compliance.exporter import ComplianceExporterImpl
from bot.compliance.gate import ComplianceVerdict
from bot.compliance.retention import INDIA_MINIMUM_DAYS, check_retention
from bot.compliance.strategy_docs import build_docs, render_json, render_markdown
from bot.compliance.tax import TaxLotExporter, tax_lots
from bot.core.config import load_config
from bot.core.enums import Side
from bot.core.journal import EventType, Journal, NewEvent
from bot.learning.store import LearningStore
from bot.oms.errors import PolicyViolationError
from bot.risk.limits import profile_limits
from bot.strategies.trend_following import TrendFollowing
from tests.learning.helpers import T0, trade
from tests.oms.conftest import make_rig, rig  # noqa: F401
from tests.oms.rig import ADAPTER, Rig

NOW = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)


# ------------------------------------------------------------------------- the gate inside the OMS
class FakeGate:
    def __init__(
        self,
        *,
        violations: tuple[str, ...] = (),
        tags: dict[str, str] | None = None,
        boom: bool = False,
    ) -> None:
        self.violations, self.tags, self.boom = violations, tags or {}, boom
        self.reviews: list[tuple[str, bool]] = []
        self.rejects: list[str] = []

    def review(self, request: Any, adapter: str, *, entry: bool) -> ComplianceVerdict:
        self.reviews.append((request.client_order_id, entry))
        if self.boom:
            raise RuntimeError("gate broke")
        return ComplianceVerdict(self.violations if entry else (), dict(self.tags))

    def on_reject(self, request: Any, reason: str) -> None:
        self.rejects.append(reason)


async def test_an_entry_that_breaks_a_rule_is_refused_before_anything_is_sent(rig: Rig) -> None:  # noqa: F811
    rig.manager.compliance = FakeGate(violations=("no Algo-ID recorded",))
    await rig.start()
    with pytest.raises(PolicyViolationError, match="compliance: no Algo-ID recorded"):
        await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    assert rig.broker_orders() == [] and rig.position() == 0


async def test_a_gate_that_fails_refuses_entries_but_never_blocks_exits(rig: Rig) -> None:
    await rig.start()
    first, second = (
        rig.approve(),
        rig.approve(stop_price=D("179.35")),
    )  # approved while the book is empty (a different size: no twin)
    await rig.manager.submit(first, adapter=ADAPTER)
    rig.manager.compliance = FakeGate(boom=True)
    with pytest.raises(PolicyViolationError, match="compliance check failed"):
        await rig.manager.submit(second, adapter=ADAPTER)
    order = await rig.manager.exit_position(
        ADAPTER, rig.spec.key, reason="exit despite a broken gate"
    )
    assert order is not None  # exits are never blocked
    assert rig.alerts("oms.compliance_error")


async def test_the_algo_id_is_written_into_the_audit_record_of_the_order_and_its_slices(
    rig: Rig,
) -> None:  # noqa: F811
    rig.manager.compliance = FakeGate(tags={"algo_id": "ALGO-42"})
    await rig.start()
    approved = rig.approve()
    await rig.manager.submit(approved, adapter=ADAPTER)
    submits = [
        e
        for e in rig.h.journal.events(event_type=EventType.ORDER_SUBMIT, limit=None)
        if e.payload.get("kind") == "entry"
    ]
    assert submits and submits[0].payload["compliance"] == {"algo_id": "ALGO-42"}
    rows = list(csv.DictReader(io.StringIO(AuditExporter(rig.h.journal).csv().decode())))
    assert any("ALGO-42" in r["payload"] for r in rows)


async def test_broker_rejects_are_passed_to_the_gate_so_it_can_learn(rig: Rig) -> None:  # noqa: F811
    gate = FakeGate()
    rig.manager.compliance = gate
    await rig.start()
    rig.broker.reject_next = "product not eligible for retail clients"
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    assert gate.rejects and "not eligible" in gate.rejects[0]


# ------------------------------------------------------------------------- audit trail
def seed(journal: Journal) -> None:
    for kind, entity in (
        (EventType.ORDER_SUBMIT, "o1"),
        (EventType.ORDER_CANCEL, "o1"),
        (EventType.RISK_DECISION, "d1"),
        (EventType.AI_VERDICT, "o1"),
        (EventType.PARAMETER_CHANGE, "p1"),
    ):
        journal.append(
            NewEvent(
                event_type=kind,
                entity_id=entity,
                strategy_id="trend",
                payload={"detail": kind.value},
            )
        )
    journal.append(
        NewEvent(event_type=EventType.SIGNAL, entity_id="s1", payload={"x": 1})
    )  # not an audit type
    LearningStore(journal).put(
        "version.trend_following.1.0", {"tag": "1.0", "params": {"entry_n": "55"}}
    )
    journal.put_state("risk.breakers", {"daily": False})  # risk state is not a parameter version
    journal.append(
        NewEvent(
            event_type=EventType.SYSTEM, payload={"api_key": "sk-ant-abcdefghijklmnop", "note": "x"}
        )
    )


def test_the_audit_trail_covers_orders_cancels_decisions_verdicts_and_parameter_versions(
    paper_journal: Journal,
) -> None:
    seed(paper_journal)
    audit = AuditExporter(paper_journal)
    rows = list(csv.DictReader(io.StringIO(audit.csv().decode())))
    kinds = {r["event_type"] for r in rows}
    assert {
        "order_submit",
        "order_cancel",
        "risk_decision",
        "ai_verdict",
        "parameter_change",
        "state_change",
    } <= kinds
    assert "signal" not in kinds and "system" not in kinds
    state = [r for r in rows if r["event_type"] == "state_change"]
    assert [r["entity_id"] for r in state] == [
        "learning.version.trend_following.1.0"
    ]  # a parameter version, not breaker state
    assert all(r["hash"] and r["timestamp_utc"].endswith("+00:00") for r in rows)
    assert [int(r["seq"]) for r in rows] == sorted(int(r["seq"]) for r in rows)
    document = json.loads(audit.json())
    assert (
        document["chain_verified"] is True
        and document["events"][0]["payload"]["detail"] == "order_submit"
    )


def test_the_export_redacts_credentials_and_filters_by_time(paper_journal: Journal) -> None:
    paper_journal.append(
        NewEvent(
            event_type=EventType.CONFIG_CHANGE,
            payload={"note": "token=ABCDEFGH1234 and sk-ant-abcdefghijklmnop"},
        )
    )
    text = AuditExporter(paper_journal).csv().decode()
    assert "sk-ant-abcdefghijklmnop" not in text and "ABCDEFGH1234" not in text
    future = datetime.now(UTC) + timedelta(days=1)
    assert AuditExporter(paper_journal).csv(since=future).decode().count("\n") == 1  # header only
    past = datetime.now(UTC) - timedelta(days=1)
    assert list(AuditExporter(paper_journal).events(until=past)) == []


def test_a_large_journal_is_exported_in_pages_without_gaps(paper_journal: Journal) -> None:
    for i in range(25):
        paper_journal.append(
            NewEvent(event_type=EventType.ORDER_CANCEL, entity_id=f"o{i}", payload={"i": i})
        )
    assert [e.payload["i"] for e in AuditExporter(paper_journal, page=7).events()] == list(
        range(25)
    )


# ------------------------------------------------------------------------- tax lots
def test_tax_lots_carry_holding_period_and_wash_sale_tags_for_us_markets() -> None:
    loss = trade(pnl="-100", day=100, market="XNAS", instrument="XNAS:AAPL")
    rebuy = trade(pnl="20", day=110, market="XNAS", instrument="XNAS:AAPL")
    rebuy = rebuy.model_copy(
        update={
            "entry_fill_ts": loss.closed_at + timedelta(days=5),
            "closed_at": loss.closed_at + timedelta(days=9),
        }
    )
    other = trade(pnl="-50", day=300, market="XNAS", instrument="XNAS:MSFT")
    india = trade(pnl="-10", day=100, market="XNSE", instrument="XNSE:RELIANCE")
    long_hold = trade(pnl="500", day=500, market="XNAS", instrument="XNAS:SPY")
    long_hold = long_hold.model_copy(
        update={"entry_fill_ts": long_hold.closed_at - timedelta(days=400)}
    )
    rows = {r["instrument"]: r for r in tax_lots([loss, rebuy, other, india, long_hold])}
    assert rows["XNAS:AAPL"]["wash_sale"] in (
        "wash_sale_candidate",
        "",
    )  # the loss lot is tagged below; the rebuy lot is a gain
    lots = [r for r in tax_lots([loss, rebuy]) if r["realized_pnl_instrument"] == "-100"]
    assert lots[0]["wash_sale"] == "wash_sale_candidate"
    assert next(iter(tax_lots([other])))["wash_sale"] == "no"  # a loss with no repurchase nearby
    assert rows["XNSE:RELIANCE"]["wash_sale"] == ""  # the tag is US-only
    assert rows["XNAS:SPY"]["term"] == "long" and rows["XNAS:SPY"]["holding_days"] == "400"
    assert rows["XNAS:MSFT"]["term"] == "short" and rows["XNAS:MSFT"]["side"] == "long"
    assert "not tax advice" in rows["XNAS:MSFT"]["note"]


def test_tax_lot_export_round_trips_from_the_journal(paper_journal: Journal) -> None:
    for t in (trade(pnl="12.50", day=10), trade(pnl="-3", day=20, side=Side.SELL)):
        paper_journal.record_trade(t)
    exporter = TaxLotExporter(paper_journal)
    rows = list(csv.DictReader(io.StringIO(exporter.csv().decode())))
    assert [r["realized_pnl_instrument"] for r in rows] == ["12.50", "-3"] and rows[1][
        "side"
    ] == "short"
    assert json.loads(exporter.json())["lots"][0]["strategy_id"] == "trend_following"
    since = T0 + timedelta(days=15)
    assert len(list(csv.DictReader(io.StringIO(exporter.csv(since=since).decode())))) == 1


# ------------------------------------------------------------------------- strategy documentation
def test_white_box_documentation_lists_logic_parameters_and_risk_controls() -> None:
    params = {n: p.default for n, p in TrendFollowing.parameters().items()} | {"entry_n": D(40)}
    docs = build_docs(
        [("trend_following", "1.0-r1", params)],
        profile_limits("balanced"),
        algo_ids={"*": "ALGO-9"},
    )
    (doc,) = docs
    entry = next(p for p in doc.parameters if p["name"] == "entry_n")
    assert (
        entry["value"] == "40"
        and entry["default"] == "55"
        and entry["min"] == "20"
        and doc.algo_id == "ALGO-9"
    )
    assert any("protective stop" in c for c in doc.risk_controls) and any(
        "risk per trade 0.5%" in c for c in doc.risk_controls
    )
    text = render_markdown(docs)
    assert (
        "trend_following (version 1.0-r1" in text
        and "Algo-ID recorded: `ALGO-9`" in text
        and "### Risk controls" in text
    )
    assert json.loads(render_json(docs))[0]["strategy_id"] == "trend_following"
    assert "guarantee" not in text.lower() and "will profit" not in text.lower()


def test_the_combined_exporter_serves_every_kind_in_both_formats(paper_journal: Journal) -> None:
    seed(paper_journal)
    paper_journal.record_trade(trade(pnl="5", day=1))
    exporter = ComplianceExporterImpl(
        paper_journal,
        strategies=lambda: [
            (
                "trend_following",
                "1.0",
                {n: p.default for n, p in TrendFollowing.parameters().items()},
            )
        ],
        limits=lambda: profile_limits("balanced"),
    )
    assert list(exporter.kinds()) == ["audit_trail", "tax_lots", "strategy_docs"]
    for kind in exporter.kinds():
        for fmt in ("csv", "json"):
            assert exporter.export(kind, fmt)
    with pytest.raises(ValueError, match="unknown export"):
        exporter.export("secrets", "csv")
    with pytest.raises(ValueError, match="csv or json"):
        exporter.export("audit_trail", "xml")


# ------------------------------------------------------------------------- retention
def test_india_requires_five_years_of_audit_retention_and_the_chain_must_verify(
    paper_journal: Journal,
) -> None:
    short = load_config(
        env={}, overrides={"jurisdiction": "IN", "retention": {"audit_retention_days": 365}}
    )
    report = check_retention(short, paper_journal, NOW)
    assert not report.ok and str(INDIA_MINIMUM_DAYS) in report.problems[0]
    default = load_config(env={}, overrides={"jurisdiction": "IN"})
    good = check_retention(default, paper_journal, NOW)
    assert good.ok and good.retained_until == NOW + timedelta(days=1825)
    by_broker = load_config(
        env={},
        overrides={
            "retention": {"audit_retention_days": 365},
            "brokers": [{"name": "kite", "adapter": "zerodha"}],
        },
    )
    assert not check_retention(by_broker, paper_journal, NOW).ok
    us_short = load_config(
        env={}, overrides={"jurisdiction": "US", "retention": {"audit_retention_days": 365}}
    )
    assert check_retention(us_short, paper_journal, NOW).ok  # the five-year floor is India's


def test_a_tampered_audit_trail_is_reported(paper_journal: Journal) -> None:
    import sqlalchemy as sa  # noqa: PLC0415

    seed(paper_journal)
    with paper_journal.engine.begin() as conn:
        conn.execute(
            sa.text("DROP TRIGGER events_no_update")
        )  # a person with file access can; the hash chain still shows it
        conn.execute(sa.text('UPDATE events SET payload = \'{"detail": "edited"}\' WHERE seq = 2'))
    report = check_retention(load_config(env={}), paper_journal, NOW)
    assert not report.ok and "hash chain is broken" in report.problems[0]
    assert report.events > 0 and report.oldest_event is not None

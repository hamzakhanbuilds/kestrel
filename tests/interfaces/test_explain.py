"""The deterministic explain layer (Task 8, Phase 5.1): every event type and every Risk Engine check has a plain-language template,
filled from structured fields only, safe when fields are missing, never inventing a number."""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import pytest

from bot.core.journal.events import EventType
from bot.interfaces.explain import CHECKS, EXPLAINERS, Explanation, explain_event

ROOT = Path(__file__).resolve().parents[2]
REAL = json.loads(
    (Path(__file__).parent / "fixtures" / "real_events.json").read_text(encoding="utf-8")
)
NUMBER = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?")


def event(
    type_: str,
    payload: dict[str, Any],
    *,
    phase: str | None = None,
    entity_type: str | None = None,
    seq: int = 7,
) -> dict[str, Any]:
    return {
        "seq": seq,
        "ts": "2026-10-19T09:30:00+00:00",
        "type": type_,
        "phase": phase,
        "entity_type": entity_type,
        "payload": payload,
    }


def decision(
    rejected_by: str | None, reason: str, kind: str = "entry", fault: bool = False
) -> dict[str, Any]:
    return event("risk_decision", {
        "decision": {"approved": rejected_by is None, "kind": kind, "reason": reason, "rejected_by": rejected_by, "fault": fault, "orders": []},
        "inputs": {"request": {"side": "BUY", "instrument": {"symbol": "AAPL"}}}, "checks": [], "sizing": {},
    })  # fmt: skip


# handcrafted events for the types the simulator doesn't produce, in the shape the writers use
HANDCRAFTED = [
    event(
        "fill",
        {
            "fill_id": "f1",
            "instrument_key": "XNAS:AAPL",
            "side": "BUY",
            "quantity": "10",
            "price": "190.25",
            "fees": {"amount": "0.35", "currency": "USD"},
        },
        entity_type="order",
    ),
    event(
        "reconciliation",
        {"clean": False, "mismatches": [{"instrument": "XNAS:AAPL"}]},
        entity_type="adapter",
    ),
    event(
        "reconciliation",
        {"resolved": "accept_broker", "quantity": "10", "adapter": "alpaca"},
        entity_type="position",
    ),
    event(
        "reconciliation",
        {"unattributed_fill": {"fill_id": "x"}, "adapter": "alpaca"},
        entity_type="fill",
    ),
    event("preflight", {"passed": False, "results": [{"name": "clock", "status": "fail"}]}),
    event("preflight", {"passed": True, "results": []}),
    event("config_change", {"mode_switch": {"to": "paper"}}),
    event("config_change", {"wizard": "connect", "step": 1}),
    event("ai_verdict", {"decision": "reject", "confidence": 0.7}),
    event("corporate_action", {"action": {"kind": "split"}, "adapters": ["alpaca"]}),
    event("position_snapshot", {"positions": []}),
    event(
        "system", {"control": "freeze", "by": "owner", "source": "dashboard"}, entity_type="control"
    ),
    event("signal", {"strategy": "trend"}),
    event("order_transition", {"to": "FILLED"}),
    event("order_cancel", {"reason": "kill switch"}),
    event("parameter_change", {"strategy": "trend", "param": "lookback"}),
    event("kill_switch", {"state": "frozen"}),
    event("breaker", {"which": "daily_loss"}),
    event("alert", {"message": "broker connection lost"}),
]
EVERY_CHECK = [decision(name, f"{name} said no") for name in CHECKS]
EVERYTHING = REAL + HANDCRAFTED + EVERY_CHECK


def label(ev: dict[str, Any]) -> str:
    d = ev["payload"].get("decision")
    return f"{ev['type']}-{d.get('rejected_by') or 'ok' if isinstance(d, dict) else ev['payload'].get('kind', '')}"


def numbers_in(text: str) -> list[Decimal]:
    out = []
    for token in NUMBER.findall(text):
        try:
            out.append(Decimal(token.replace(",", "")))
        except InvalidOperation:
            continue
    return out


def _list_lengths(value: Any) -> list[int]:
    if isinstance(value, list):
        return [len(value), *[n for v in value for n in _list_lengths(v)]]
    if isinstance(value, dict):
        return [n for v in value.values() for n in _list_lengths(v)]
    return []


def numbers_allowed(ev: dict[str, Any]) -> set[Decimal]:
    """Every number in the event, the roundings the display applies (2 and 4 decimals), and the length of any list in it
    (a count of real entries, like "2 differences", is read from the data, not made up)."""
    allowed: set[Decimal] = {Decimal(n) for n in _list_lengths(ev)}
    for token in NUMBER.findall(json.dumps(ev)):
        try:
            d = Decimal(token.replace(",", ""))
        except InvalidOperation:
            continue
        allowed.add(d)
        for places in ("0.01", "0.0001"):
            allowed.add(d.quantize(Decimal(places)))
    return allowed


def test_every_journal_event_type_has_an_explainer() -> None:
    assert set(EXPLAINERS) == set(EventType), f"missing: {set(EventType) - set(EXPLAINERS)}"


def test_every_risk_engine_check_has_a_plain_template() -> None:
    engine = (ROOT / "bot/risk/engine.py").read_text(encoding="utf-8")
    names = set(re.findall(r'\("([a-z_]+)", self\._c_', engine)) | {
        "approval",
        "journal",
    }  # every pipeline step, plus the two the runner adds
    assert names - set(CHECKS) == set(), f"checks without a template: {names - set(CHECKS)}"
    for name, (title, why, todo, _lesson) in CHECKS.items():
        assert title and why and todo, name


@pytest.mark.parametrize("ev", EVERYTHING, ids=label)
def test_every_explanation_is_complete_clean_and_calm(ev: dict[str, Any]) -> None:
    x = explain_event(ev, currency="USD")
    assert isinstance(x, Explanation) and x.summary and x.why and x.what_to_do
    assert x.tone in {"info", "ok", "attention"}  # never "gain" or "loss": amounts share one tone
    assert x.category in {"trade", "safety", "system", "settings"}
    text = " ".join([x.summary, x.why, x.what_to_do, *[f"{k} {v}" for k, v in x.facts]])
    for bad in ("None", "null", "NaN", "undefined", "{", "}", "[]"):
        assert bad not in text, f"{bad!r} leaked into: {text}"
    assert x.source == {"seq": ev["seq"], "type": ev["type"]}


@pytest.mark.parametrize("ev", EVERYTHING, ids=label)
def test_no_template_ever_shows_a_number_that_is_not_in_the_event(ev: dict[str, Any]) -> None:
    x = explain_event(ev, currency="USD")
    shown = " ".join([x.summary, *[v for _k, v in x.facts]])
    allowed = numbers_allowed(ev)
    for d in numbers_in(shown):
        assert d in allowed or d.copy_abs() in allowed, f"{d} in {shown!r} is not in the event"


@pytest.mark.parametrize("type_", [t.value for t in EventType])
def test_missing_fields_fall_back_to_safe_wording_instead_of_breaking(type_: str) -> None:
    for payload in ({}, {"decision": None}, {"inputs": None}, {"decision": {"approved": False}}):
        x = explain_event(event(type_, payload), currency="")
        assert x.summary and "None" not in x.summary and "{" not in x.summary


def test_garbage_input_never_raises() -> None:
    for junk in (
        {},
        {"type": "not-a-type"},
        {"type": "risk_decision", "payload": "text"},
        {"type": "fill", "payload": {"quantity": object()}},
    ):
        assert explain_event(junk).summary


def test_a_rejection_names_the_instrument_quotes_the_engine_and_points_to_a_lesson() -> None:
    ev = decision("exposure", "AAPL exposure would be 16.14% of equity (limit 15%)")
    x = explain_event(ev)
    assert "Didn't buy AAPL" in x.summary and "too much of your account" in x.summary
    assert ("The check said", "AAPL exposure would be 16.14% of equity (limit 15%)") in x.facts
    assert x.lesson == "risk-per-trade" and x.tone == "info"


def test_a_fault_is_marked_for_attention_and_a_normal_refusal_is_not() -> None:
    assert (
        explain_event(decision("inputs", "clock drift not verified", fault=True)).tone
        == "attention"
    )
    assert explain_event(decision("exposure", "too much")).tone == "info"


def test_a_real_entry_reads_as_a_sentence_with_its_risk_in_your_currency() -> None:
    entry = next(
        e
        for e in REAL
        if e["type"] == "risk_decision"
        and e["payload"]["decision"]["approved"]
        and e["payload"]["decision"]["kind"] == "entry"
    )
    x = explain_event(entry, currency="USDT")
    assert x.summary.startswith("Approved a buy of ") and x.tone == "ok"
    labels = dict(x.facts)
    assert labels["Most this trade can lose at its stop"].endswith("USDT")


def test_gains_and_losses_read_the_same_way() -> None:
    up = explain_event(
        event(
            "system",
            {"kind": "trade_closed", "pnl_base": {"amount": "60.9", "currency": "USDT"}},
            entity_type="trade",
        )
    )
    down = explain_event(
        event(
            "system",
            {"kind": "trade_closed", "pnl_base": {"amount": "-60.9", "currency": "USDT"}},
            entity_type="trade",
        )
    )
    assert up.summary.startswith("A trade closed up") and down.summary.startswith(
        "A trade closed down"
    )
    assert up.tone == down.tone == "info" and up.why == down.why


def test_bookkeeping_is_hidden_from_the_feed_by_default() -> None:
    hidden = {e["type"] for e in REAL if explain_event(e).hidden}
    assert {"state_change", "order_submit"} <= hidden
    assert not explain_event(
        next(e for e in REAL if e["payload"].get("kind") == "trade_closed")
    ).hidden


def test_no_template_promises_returns_or_gives_advice() -> None:
    banned = re.compile(
        r"guarantee|risk-free|can't lose|will profit|you should (buy|sell)|good time to|expect (a )?(profit|gain|return)",
        re.I,
    )
    for ev in EVERYTHING:
        x = explain_event(ev, currency="USD")
        assert not banned.search(" ".join([x.summary, x.why, x.what_to_do])), x.summary
    for name, parts in CHECKS.items():
        assert not banned.search(" ".join(parts[:3])), name


# ------------------------------------------------------------------ the start-up check as a checklist
def test_every_start_up_check_the_bot_runs_has_plain_wording() -> None:
    from bot.interfaces.explain import PREFLIGHT

    source = "".join(
        (ROOT / f"bot/{f}").read_text(encoding="utf-8")
        for f in ("interfaces/preflight.py", "interfaces/wizard.py")
    )
    names = (
        set(re.findall(r'CheckResult\(\s*"([a-z_]+)"', source))
        | set(re.findall(r'_result\(\s*"([a-z_]+)"', source))
        | set(re.findall(r'name="([a-z_]+)"', source))
    )
    assert names, "no check names found: the pattern needs updating"
    missing = {n for n in names if n not in PREFLIGHT and n != "broker"}
    assert not missing, f"checks without plain wording: {missing}"


def test_describe_preflight_gives_a_next_step_only_for_what_failed() -> None:
    from types import SimpleNamespace as NS

    from bot.interfaces.explain import describe_preflight

    rows = describe_preflight(
        [
            NS(name="clock", status=NS(value="pass"), detail="drift 3 ms", fix=""),
            NS(
                name="broker:alpaca",
                status=NS(value="fail"),
                detail="no answer",
                fix="check network",
            ),
            NS(name="mystery", status=NS(value="warn"), detail="odd", fix=""),
        ]
    )
    assert rows[0]["how"] == "" and rows[0]["title"] == "Your computer's clock"
    assert (
        rows[1]["title"] == "Connection to alpaca"
        and rows[1]["how"]
        and rows[1]["fix"] == "check network"
    )
    assert rows[2]["title"] == "Mystery" and rows[2]["how"]

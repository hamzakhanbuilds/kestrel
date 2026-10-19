"""The multi-account trade ticket (Task 9, Phase 6.3): explicit accounts, a real dry-run preview per account, single-use tickets,
a fresh code for LIVE, and a basket result with one row per account."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal as D
from typing import Any

import pytest

from bot.accounts import Account, AccountRegistry, Attestation
from bot.brokers.paper import PaperBroker
from bot.core.enums import Mode
from bot.interfaces.service import ControlError, ControlPlane
from bot.interfaces.tickets import TradeTickets
from bot.oms.baskets import BasketManager
from bot.risk.state import MemoryStateStore
from tests.interfaces.conftest import GOOD_CODE
from tests.oms.rig import Rig
from tests.risk.harness import ADAPTER

OTHER = "zerodha"
NOW = datetime(2026, 10, 19, 9, 0, tzinfo=UTC)
FORM = {
    "instrument_key": "XNAS:AAPL",
    "side": "buy",
    "limit_price": "189.35",
    "stop_price": "180.35",
}


class Env:
    def __init__(self, rig: Rig, plane: ControlPlane, equities: tuple[str, str]) -> None:
        self.rig, self.plane, self.equities = rig, plane, equities


@pytest.fixture
async def env(rig: Rig, request: pytest.FixtureRequest) -> Env:
    spec = rig.spec
    b2 = PaperBroker(name=OTHER, clock=rig.h.clock, specs=rig.specs)
    b2.connected = True
    rig.manager = rig.new_manager(adapters=[rig.broker, b2])
    q = rig.set_market("189.25", "189.30")
    b2.set_quote(q)
    await rig.start()
    plane: ControlPlane = request.getfixturevalue("plane")
    mode = rig.h.system.mode
    registry = AccountRegistry(
        MemoryStateStore(), mode=mode, license_check=lambda _e: None, now=lambda: NOW
    )
    attest = Attestation(who="Sam", at=NOW)
    for aid, broker in ((ADAPTER, "paper"), (OTHER, "zerodha")):
        registry.add(
            Account(
                account_id=aid,
                broker=broker,
                display_name=aid.title(),
                mode=mode,
                owner_attestation=attest,
                created_at=NOW,
            )
        )
    e = Env(rig, plane, ("100000", "10000"))

    def context(signal: Any, account: str, basket: str | None = None) -> Any:
        h = rig.h
        h.beat(h.clock.now())
        accounts = (h.account(e.equities[0]), h.account(e.equities[1], adapter=OTHER))
        ctx = h.ctx(spec, adapter=account, accounts=accounts)
        return replace(ctx, basket_id=basket)

    baskets = BasketManager(
        rig.manager,
        evaluate=lambda sig, acct, bid, _w=1: rig.h.engine.evaluate(sig, context(sig, acct, bid)),
        mode_of=lambda _a: mode,
        now=rig.h.clock.now,
    )
    plane.oms = rig.manager
    plane.accounts, plane.baskets = registry, baskets
    plane.tickets = TradeTickets(
        oms=rig.manager, system=rig.h.system, registry=registry, baskets=baskets, clock=rig.h.clock,
        risk_context=context, portfolio_equity=lambda: D(110000),
        connection=lambda a: next((v.state, v.detail) for v in plane.brokers() if v.name == a),
    )  # fmt: skip
    return e


async def test_the_preview_runs_the_real_checks_for_each_chosen_account(env: Env) -> None:
    out = env.plane.ticket_preview(FORM, [ADAPTER, OTHER], by="owner")
    big, small = out["accounts"]
    assert big["would_send"] and small["would_send"]
    assert big["quantity"] == "55" and small["quantity"] == "5"  # each from its own equity
    assert D(out["total_risk"]) == D(big["risk_at_stop"]) + D(small["risk_at_stop"])
    assert out["send_to"] == [ADAPTER, OTHER] and out["ticket_id"]
    assert out["live"] is (env.plane.accounts.mode is Mode.LIVE)


async def test_an_account_that_cannot_take_the_order_is_greyed_with_a_reason_and_not_sent_to(
    env: Env,
) -> None:
    env.rig.manager.handles[OTHER].entries_blocked = "login expired"
    out = env.plane.ticket_preview(FORM, [ADAPTER, OTHER], by="owner")
    ok, blocked = out["accounts"]
    assert ok["would_send"] and not blocked["eligible"] and "login expired" in blocked["reason"]
    assert out["send_to"] == [ADAPTER]
    listed = {a["account_id"]: a for a in env.plane.ticket_accounts("XNAS:AAPL")}
    assert listed[ADAPTER]["eligible"] and not listed[OTHER]["eligible"]


async def test_a_refusal_by_the_risk_engine_is_shown_in_plain_words(env: Env) -> None:
    env.equities = ("100000", "10")  # far too small for even one share at this stop
    out = env.plane.ticket_preview(FORM, [OTHER], by="owner")
    row = out["accounts"][0]
    assert not row["would_send"] and row["reason"] and row["plain"]
    assert out["ticket_id"] is None and out["note"]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"stop_price": ""}, "stop price"),
        ({"stop_price": "200"}, "losing side"),
        ({"side": "hold"}, "buy or sell"),
        ({"instrument_key": "XNAS:NOPE"}, "instrument"),
        ({"limit_price": "abc"}, "not a number"),
    ],
)
async def test_the_form_is_validated_and_a_stop_is_always_required(
    env: Env, change: dict[str, str], message: str
) -> None:
    with pytest.raises(ControlError, match=message):
        env.plane.ticket_preview({**FORM, **change}, [ADAPTER], by="owner")


async def test_accounts_must_be_named_explicitly_and_known(env: Env) -> None:
    with pytest.raises(ControlError, match="at least one"):
        env.plane.ticket_preview(FORM, [], by="owner")
    with pytest.raises(ControlError, match="not one of your accounts"):
        env.plane.ticket_preview(FORM, ["nobody"], by="owner")
    with pytest.raises(ControlError, match="once"):
        env.plane.ticket_preview(FORM, [ADAPTER, ADAPTER], by="owner")


def make_live(env: Env) -> None:
    """The same two accounts, recorded as LIVE: sending then needs a fresh authenticator code."""
    live = AccountRegistry(
        MemoryStateStore(), mode=Mode.LIVE, license_check=lambda _e: None, now=lambda: NOW
    )
    for aid, broker in ((ADAPTER, "paper"), (OTHER, "zerodha")):
        live.add(
            Account(
                account_id=aid,
                broker=broker,
                display_name=aid.title(),
                mode=Mode.LIVE,
                owner_attestation=Attestation(who="Sam", at=NOW),
                created_at=NOW,
            )
        )
    env.plane.accounts = live
    env.plane.tickets._registry = live  # type: ignore[union-attr]  # noqa: SLF001


async def test_a_paper_ticket_needs_no_code(env: Env) -> None:
    ticket = env.plane.ticket_preview(FORM, [ADAPTER], by="owner")["ticket_id"]
    result = await env.plane.ticket_send(ticket, by="owner", source="dashboard", code=None)
    assert result["legs"][0]["outcome"] == "filled"


async def test_a_live_ticket_needs_a_fresh_code_and_works_once(env: Env) -> None:
    make_live(env)
    ticket = env.plane.ticket_preview(FORM, [ADAPTER, OTHER], by="owner")["ticket_id"]
    with pytest.raises(ControlError, match="authenticator code"):
        await env.plane.ticket_send(ticket, by="owner", source="dashboard", code=None)
    ticket = env.plane.ticket_preview(FORM, [ADAPTER, OTHER], by="owner")["ticket_id"]
    result = await env.plane.ticket_send(ticket, by="owner", source="dashboard", code=GOOD_CODE)
    assert result["state"] == "all_filled" and [r["outcome"] for r in result["legs"]] == [
        "filled",
        "filled",
    ]
    assert [r["account_id"] for r in result["legs"]] == [ADAPTER, OTHER]
    with pytest.raises(ControlError, match="expired or was already used"):
        await env.plane.ticket_send(ticket, by="owner", source="dashboard", code=GOOD_CODE)
    assert env.plane.baskets_recent()[0]["basket_id"] == result["basket_id"]


async def test_a_ticket_is_only_usable_by_the_person_who_previewed_it(env: Env) -> None:
    ticket = env.plane.ticket_preview(FORM, [ADAPTER], by="owner")["ticket_id"]
    with pytest.raises(ControlError, match="belongs to someone else"):
        await env.plane.ticket_send(ticket, by="mallory", source="dashboard", code=GOOD_CODE)


async def test_a_send_that_fails_on_one_account_reports_it_and_never_moves_it(env: Env) -> None:
    make_live(env)
    ticket = env.plane.ticket_preview(FORM, [ADAPTER, OTHER], by="owner")["ticket_id"]
    env.rig.manager.handles[
        OTHER
    ].entries_blocked = "login expired"  # it breaks between preview and send
    result = await env.plane.ticket_send(ticket, by="owner", source="dashboard", code=GOOD_CODE)
    rows = {r["account_id"]: r for r in result["legs"]}
    assert rows[ADAPTER]["outcome"] == "filled" and rows[OTHER]["outcome"] == "rejected"
    assert "login expired" in rows[OTHER]["reason"] and "Nothing was moved" in result["summary"]


async def test_instrument_search_and_quote_help_fill_the_form(env: Env) -> None:
    await env.rig.manager.on_quote(ADAPTER, env.rig.set_market("189.25", "189.30"))
    assert env.plane.find_instruments("aapl")[0]["key"] == "XNAS:AAPL"
    assert (
        env.plane.quote_of("XNAS:AAPL")["available"]
        and not env.plane.quote_of("XNAS:NOPE")["available"]
    )

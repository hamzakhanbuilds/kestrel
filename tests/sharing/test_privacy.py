"""The privacy promise: only the named trade and P&L fields can leave a tester's bot, and the monitor accepts and stores nothing
else.  These tests pin the field lists, so widening them is a deliberate act."""

from __future__ import annotations

import json
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

from bot.core.enums import Mode
from bot.core.secrets import Secret
from bot.monitor.ingest import create_ingest
from bot.monitor.store import TRADE_COLUMNS, MonitorStore
from bot.sharing.tester import Sharer, build_batches, shared_trade
from bot.sharing.wire import MAX_BATCH, MAX_BODY_BYTES, PATH, ShareBatch, SharedTrade
from tests.learning.helpers import trade

FIELDS = (
    "ref", "symbol", "side", "quantity", "entry_price", "exit_price",
    "pnl", "costs", "currency", "opened_at", "closed_at",
)  # fmt: skip
CANARY = "CANARYsecret0123456789"


def record(**kw):
    """A journal record with a marker in every field that must stay on the tester's machine."""
    return trade(pnl="12.5", day=1, **kw).model_copy(
        update={
            "account_id": f"{CANARY}-account",
            "basket_id": f"{CANARY}-basket",
            "strategy_id": f"{CANARY}-strategy",
            "strategy_version": f"{CANARY}-version",
            "parameters_hash": f"{CANARY}-params",
            "ai_verdict": f"{CANARY}-verdict",
            "ai_thesis": f"my key is {CANARY}",
            "exit_reason": f"{CANARY}-exit",
            "regime_label": f"{CANARY}-regime",
        }
    )


def body(**changes):
    batch, _ = build_batches([record()], Mode.PAPER)
    data = batch[0].model_dump()
    data["trades"][0].update(changes)
    return data


@pytest.fixture
def monitor(tmp_path):
    store = MonitorStore(tmp_path / "monitor")
    token = store.invite("alice")
    return store, TestClient(create_ingest(store)), {"Authorization": f"Bearer {token}"}


def test_the_field_list_is_exactly_this() -> None:
    assert tuple(SharedTrade.model_fields) == FIELDS
    assert TRADE_COLUMNS == FIELDS
    assert tuple(ShareBatch.model_fields) == ("schema_version", "mode", "trades")


def test_nothing_private_in_a_record_reaches_the_message() -> None:
    record_ = record()
    batches, skipped = build_batches([record_], Mode.LIVE)
    text = batches[0].model_dump_json()
    assert skipped == 0
    assert CANARY not in text
    assert record_.trade_id not in text  # only its hash


def test_a_value_that_is_not_the_right_shape_drops_the_whole_trade() -> None:
    for key in ("sk-ant-api03-abcdefgh", "XNAS:AAPL api_key=abc", "XNAS:" + "A" * 40):
        assert shared_trade(record().model_copy(update={"instrument_key": key})) is None


def test_a_known_secret_is_never_sent_even_if_it_looks_like_a_symbol() -> None:
    Secret("SECRETLOOKINGSYMBOL")
    leaked = record().model_copy(update={"instrument_key": "XNAS:SECRETLOOKINGSYMBOL"})
    assert shared_trade(leaked) is None


@pytest.mark.parametrize(
    "extra", ["api_key", "account_id", "ai_thesis", "note", "balance", "broker_order_id"]
)
def test_an_extra_field_rejects_the_whole_message_and_stores_nothing(monitor, extra) -> None:
    store, client, auth = monitor
    for payload in (body(**{extra: CANARY}), {**body(), extra: CANARY}):
        response = client.post(PATH, json=payload, headers=auth)
        assert response.status_code == 422
        assert CANARY not in response.text
    assert store.trades() == []


@pytest.mark.parametrize(
    "changes",
    [
        {"symbol": "password: hunter2"},
        {"quantity": CANARY},
        {"pnl": 12.5},
        {"currency": CANARY},
        {"side": CANARY},
        {"ref": CANARY},
        {"closed_at": "2026-13-01T00:00:00+00:00"},
    ],
)
def test_a_field_cannot_carry_free_text(monitor, changes) -> None:
    store, client, auth = monitor
    assert client.post(PATH, json=body(**changes), headers=auth).status_code == 422
    assert store.trades() == []


def test_the_database_has_no_column_for_anything_else(monitor) -> None:
    store, client, auth = monitor
    assert client.post(PATH, json=body(), headers=auth).status_code == 200
    with sqlite3.connect(store.path) as db:
        columns = [r[1] for r in db.execute("PRAGMA table_info(trades)")]
    assert columns == ["tester", "mode", *FIELDS]


def test_the_ingest_has_one_route_and_gives_nothing_back(monitor) -> None:
    _, client, auth = monitor
    routes = {(r.path, tuple(sorted(r.methods))) for r in client.app.routes}
    assert routes == {(PATH, ("POST",))}
    for path in (PATH, "/api/summary", "/docs", "/openapi.json", "/"):
        assert client.get(path, headers=auth).status_code in (404, 405)


def test_without_a_live_invite_nothing_is_accepted(monitor) -> None:
    store, client, auth = monitor
    assert client.post(PATH, json=body()).status_code == 401
    assert (
        client.post(PATH, json=body(), headers={"Authorization": "Bearer nope"}).status_code == 401
    )
    store.revoke("alice")
    assert client.post(PATH, json=body(), headers=auth).status_code == 401
    assert store.trades() == []


def test_oversized_messages_are_refused(monitor) -> None:
    store, client, auth = monitor
    assert client.post(PATH, content=b" " * (MAX_BODY_BYTES + 1), headers=auth).status_code == 413
    many = body()
    many["trades"] = many["trades"] * (MAX_BATCH + 1)
    assert client.post(PATH, content=json.dumps(many), headers=auth).status_code in (413, 422)
    assert store.trades() == []


def test_the_token_is_stored_only_as_a_hash(monitor) -> None:
    store, _, auth = monitor
    token = auth["Authorization"].split()[1]
    assert token.encode() not in store.path.read_bytes()


def test_nothing_is_sent_without_opting_in(tmp_path) -> None:
    def post(*_a):
        raise AssertionError("sent without consent")

    assert Sharer(tmp_path, post=post).consent() is None
    (tmp_path / "sharing.json").write_text("{damaged", encoding="utf-8")
    assert Sharer(tmp_path, post=post).consent() is None


def test_the_tester_token_does_not_appear_in_errors(tmp_path) -> None:
    from bot.sharing.tester import ShareError, make_invite

    token = "t" * 43

    def post(url, headers, content):
        raise httpx.ConnectError(f"failed {headers}")

    sharer = Sharer(tmp_path, post=post)
    consent = sharer.opt_in(make_invite("https://monitor.example", token), include_history=True)
    batches, _ = build_batches([record()], Mode.PAPER)
    with pytest.raises(ShareError) as caught:
        sharer.send(consent, batches)
    assert token not in str(caught.value)

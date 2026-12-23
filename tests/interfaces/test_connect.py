"""Connecting a broker from the dashboard (Task 8, Phase 4.2): the catalogue, the side-effect-free test, the guarded save, and
the rule that a credential never appears in a response, an error, a log line or the journal."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from bot.brokers.base import AdapterError
from bot.brokers.registry import default_registry
from bot.interfaces.connect import BrokerConnector, ConnectError, explain_failure, load_copy
from bot.interfaces.service import ControlPlane
from bot.runtime.credentials import credential_specs, secret_name
from tests.interfaces.test_dashboard import Site, build

KEY, SECRET = "PKTESTKEY1234", "s3cr3t-VALUE-9876543210"
NEEDS = {
    "daily_login",
    "weekly_login",
    "static_ip",
    "algo_id",
    "terminal",
    "local_app",
    "oauth_outside",
}
REGIONS = {"india", "us", "global", "forex", "crypto"}


class FakeAdapter:
    def __init__(
        self,
        *,
        paper: bool = True,
        fail: str | None = None,
        account_id: str = "PA123456789",
        trading: bool | None = True,
    ) -> None:
        self.paper, self._fail, self._account, self._trading = paper, fail, account_id, trading
        self.closed = False
        if trading is not None:
            self.account_profile = self._profile  # type: ignore[method-assign]

    async def connect(self) -> None:
        if self._fail:
            raise AdapterError(self._fail)

    async def health(self) -> Any:
        return SimpleNamespace(ok=True, detail="")

    async def account_summary(self) -> Any:
        return SimpleNamespace(
            account_id=self._account, broker="alpaca", equity=SimpleNamespace(currency="USD")
        )

    async def _profile(self) -> Any:
        return SimpleNamespace(trading_allowed=bool(self._trading), account_type="margin")

    async def disconnect(self) -> None:
        self.closed = True


class Rig:
    def __init__(self, tmp: Path, adapter: FakeAdapter | None = None) -> None:
        self.tmp, self.adapter = tmp, adapter or FakeAdapter()
        self.written: dict[str, str] = {}
        self.built: list[dict[str, Any]] = []
        self.now = datetime(2026, 10, 19, 9, 0, tzinfo=UTC)
        self.events: list[Any] = []
        registry = default_registry()

        def create(name: str, mode: Any, **kw: Any) -> FakeAdapter:
            self.built.append({"name": name, "mode": mode, **kw})
            return self.adapter

        registry.create_for_mode = create  # type: ignore[method-assign]
        self.config = tmp / "config.yaml"
        self.connector = BrokerConnector(
            registry, config_path=self.config, write_secret=self.written.__setitem__, specs_of=credential_specs, name_secret=secret_name, now=lambda: self.now,
            journal=SimpleNamespace(append=self.events.append),  # type: ignore[arg-type]
            public_ip=self._ip,
        )  # fmt: skip

    async def _ip(self) -> str | None:
        return "203.0.113.9"

    def test(self, **over: Any) -> dict[str, Any]:
        args = {
            "user": "owner",
            "adapter": "alpaca",
            "label": "alpaca",
            "live": False,
            "credentials": {"key_id": KEY, "secret": SECRET},
        } | over
        return asyncio.run(self.connector.test(**args))


@pytest.fixture
def kit(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


# ------------------------------------------------------------------ the catalogue
def test_the_catalogue_covers_every_broker_in_the_code_with_plain_copy() -> None:
    registry = default_registry()
    connector = BrokerConnector(
        registry,
        config_path=Path("x.yaml"),
        write_secret=lambda n, v: None,
        specs_of=credential_specs,
        name_secret=secret_name,
        now=lambda: datetime.now(UTC),
    )
    catalogue = {b["id"]: b for b in connector.catalog()}
    assert set(catalogue) == set(registry.names) - {"paper", "perps_practice"}
    for name, b in catalogue.items():
        assert b["name"] and b["summary"] and b["maturity"] and len(b["steps"]) >= 3, name
        assert set(b["regions"]) <= REGIONS and b["regions"], name
        assert set(b["needs"]) <= NEEDS, name
        assert all(s["title"] and s["body"] and s["why"] for s in b["steps"]), name
        for f in b["fields"]:
            assert f["label"] and f["help"], f"{name}.{f['name']} has no plain label or help"


def test_no_copy_describes_a_field_the_broker_does_not_have() -> None:
    registry = default_registry()
    for name, copy in load_copy().items():
        cls = registry.adapter_class(name)
        params = {s.parameter for s in credential_specs(cls)} if cls else set()
        assert set(copy.get("fields", {})) <= params, (
            f"{name}: copy for fields that don't exist: {set(copy.get('fields', {})) - params}"
        )


def test_the_indian_brokers_say_about_the_static_ip_and_the_daily_login() -> None:
    copy = load_copy()
    for name in ("zerodha", "angelone", "dhan", "upstox", "kotakneo", "fyers", "breeze"):
        assert "static_ip" in copy[name]["needs"], name
        assert any(
            "static" in s["body"].lower() or "address" in s["body"].lower()
            for s in copy[name]["steps"]
        ), name
    assert (
        "daily_login" in copy["zerodha"]["needs"]
        and "terminal" in copy["mt5"]["needs"]
        and "local_app" in copy["ibkr"]["needs"]
    )


def test_no_broker_copy_promises_anything_or_asks_for_a_password() -> None:
    import re

    text = json.dumps(load_copy())
    assert not re.search(r"guarantee|risk-free|can't lose|will profit|get rich", text, re.I)
    assert not re.search(r"enter your (broker )?password|type your password", text, re.I)


def test_failures_map_to_a_specific_plain_fix() -> None:
    assert "didn't accept" in explain_failure("alpaca", "HTTP 401 unauthorized")
    assert "permission" in explain_failure("alpaca", "order scope not allowed")
    assert "registered address" in explain_failure("zerodha", "IP not whitelisted")
    assert "expired" in explain_failure("upstox", "token expired")
    assert "limiting" in explain_failure("alpaca", "429 Too Many Requests")
    assert "reach the broker" in explain_failure("alpaca", "connection timed out")
    assert "TWS" in explain_failure("ibkr", "connection refused", load_copy()["ibkr"]["fixes"])
    assert "unexpected" in explain_failure("alpaca", "zzz")


# ------------------------------------------------------------------ step 1: the test saves nothing and leaks nothing
def test_a_good_test_reads_the_account_and_saves_nothing(kit: Rig) -> None:
    result = kit.test()
    assert (
        result["ok"]
        and result["pending"]
        and result["account_hint"] == "ending 6789"
        and result["currency"] == "USD"
    )
    names = {c["name"]: c for c in result["checks"]}
    assert (
        names["connection"]["status"] == "pass"
        and names["environment"]["status"] == "pass"
        and names["permissions"]["status"] == "pass"
    )
    assert (
        names["withdrawals"]["status"] == "warn" and names["withdrawals"]["how"]
    )  # honest: can't be checked from here
    assert (
        kit.written == {} and not kit.config.exists() and kit.events == []
    )  # nothing stored, nothing journaled
    assert kit.adapter.closed  # the connection is closed again
    blob = json.dumps(result)
    assert (
        KEY not in blob and SECRET not in blob and "PA123456789" not in blob
    )  # not the details, not the full account number


def test_the_secret_parts_are_wrapped_before_they_reach_the_broker_code(kit: Rig) -> None:
    kit.test()
    assert kit.built[0]["name"] == "alpaca" and kit.built[0]["key_id"] == KEY
    assert repr(kit.built[0]["secret"]) != SECRET and SECRET not in repr(kit.built[0]["secret"])


def test_a_failing_broker_message_is_scrubbed_of_what_was_typed(kit: Rig) -> None:
    kit.adapter = FakeAdapter(fail=f"401 unauthorized for key {KEY} secret {SECRET}")
    result = kit.test()
    blob = json.dumps(result)
    assert not result["ok"] and result["pending"] is None
    assert KEY not in blob and SECRET not in blob and "[hidden]" in blob
    assert (
        "didn't accept this key" in result["checks"][0]["detail"]
    )  # Alpaca's own wording comes first


def test_real_and_practice_cannot_be_mixed_up(kit: Rig) -> None:
    kit.adapter = FakeAdapter(paper=True)
    bad = kit.test(live=True)
    assert (
        not bad["ok"]
        and "practice account"
        in next(c for c in bad["checks"] if c["name"] == "environment")["detail"]
    )
    kit.adapter = FakeAdapter(paper=False)
    bad = kit.test(live=False)
    assert (
        not bad["ok"]
        and "real account" in next(c for c in bad["checks"] if c["name"] == "environment")["detail"]
    )


def test_an_account_not_enabled_for_trading_fails_with_what_to_do(kit: Rig) -> None:
    kit.adapter = FakeAdapter(trading=False)
    result = kit.test()
    perm = next(c for c in result["checks"] if c["name"] == "permissions")
    assert not result["ok"] and perm["status"] == "fail" and "enable trading" in perm["how"]


def test_a_broker_that_cant_report_permissions_says_so_instead_of_claiming_a_pass(kit: Rig) -> None:
    kit.adapter = FakeAdapter(trading=None)
    perm = next(c for c in kit.test()["checks"] if c["name"] == "permissions")
    assert perm["status"] == "warn" and perm["how"]


@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"adapter": "paper"}, "isn't available"),
        ({"adapter": "nosuch"}, "isn't available"),
        ({"credentials": {"key_id": KEY}}, "Secret is needed"),
        (
            {"credentials": {"key_id": KEY, "secret": SECRET, "extra": "x"}},
            "aren't used by this broker",
        ),
        ({"credentials": {"key_id": KEY, "secret": "x" * 5000}}, "too long"),
        ({"label": "bad label!"}, "short name"),
    ],
)
def test_bad_input_is_refused_with_a_plain_message(
    kit: Rig, over: dict[str, Any], message: str
) -> None:
    with pytest.raises(ConnectError, match=message):
        kit.test(**over)


def test_a_live_connection_needs_the_license_to_allow_that_broker(tmp_path: Path) -> None:
    r = Rig(tmp_path)
    r.connector._license_problem = lambda name: f"the license doesn't cover {name}"  # noqa: SLF001
    with pytest.raises(ConnectError, match="license doesn't cover alpaca"):
        r.test(live=True)
    assert r.test(live=False)["ok"]  # practice is never restricted


# ------------------------------------------------------------------ step 2: save, only after a passing test
def test_save_stores_the_details_like_setup_does_and_adds_the_broker(kit: Rig) -> None:
    pending = kit.test()["pending"]
    out = kit.connector.save(
        user="owner", pending=pending, instruments=["XNAS:AAPL", " XNAS:MSFT "]
    )
    assert out == {
        "saved": True,
        "label": "alpaca",
        "restart_needed": True,
        "mode_set_to_paper": True,
    }
    assert kit.written == {
        "alpaca.key_id": KEY,
        "alpaca.secret": SECRET,
    }  # same names the CLI wizard uses
    doc = yaml.safe_load(kit.config.read_text())
    assert doc["mode"] == "paper"
    assert doc["brokers"] == [
        {
            "name": "alpaca",
            "adapter": "alpaca",
            "account_id": "PA123456789",
            "instruments": ["XNAS:AAPL", "XNAS:MSFT"],
        }
    ]
    assert (
        KEY not in kit.config.read_text() and SECRET not in kit.config.read_text()
    )  # never in config.yaml
    assert json.dumps([e.payload for e in kit.events]).count(SECRET) == 0 and KEY not in json.dumps(
        [e.payload for e in kit.events]
    )
    assert kit.events[0].payload["broker_connected"]["account"] == "ending 6789"


def test_a_real_broker_never_changes_the_trading_mode(kit: Rig) -> None:
    kit.config.write_text("mode: live\nbrokers: []\nstrategies: []\n")
    kit.adapter = FakeAdapter(paper=False)
    out = kit.connector.save(user="owner", pending=kit.test(live=True)["pending"], instruments=[])
    assert (
        out["mode_set_to_paper"] is False
        and yaml.safe_load(kit.config.read_text())["mode"] == "live"
    )


def test_other_settings_are_kept_and_the_same_broker_is_replaced_not_duplicated(kit: Rig) -> None:
    kit.config.write_text(
        "data_dir: data\nstrategies:\n- id: trend_following\nbrokers:\n- {name: alpaca, adapter: alpaca, instruments: [OLD]}\n- {name: oanda, adapter: oanda}\n"
    )
    kit.connector.save(user="owner", pending=kit.test()["pending"], instruments=["XNAS:AAPL"])
    doc = yaml.safe_load(kit.config.read_text())
    assert doc["data_dir"] == "data" and doc["strategies"] == [{"id": "trend_following"}]
    assert [b["name"] for b in doc["brokers"]] == ["oanda", "alpaca"] and doc["brokers"][1][
        "instruments"
    ] == ["XNAS:AAPL"]
    assert "mode" not in doc  # not the first broker: mode untouched


def test_a_tested_connection_can_be_saved_once_by_its_owner_before_it_expires(kit: Rig) -> None:
    pending = kit.test()["pending"]
    with pytest.raises(ConnectError, match="expired"):
        kit.connector.save(user="someone-else", pending=pending, instruments=[])
    with pytest.raises(ConnectError, match="expired"):
        kit.connector.save(user="owner", pending="made-up", instruments=[])
    kit.now += timedelta(minutes=11)
    with pytest.raises(ConnectError, match="expired"):
        kit.connector.save(user="owner", pending=pending, instruments=[])
    fresh = kit.test()["pending"]
    kit.connector.save(user="owner", pending=fresh, instruments=[])
    with pytest.raises(ConnectError, match="expired"):
        kit.connector.save(user="owner", pending=fresh, instruments=[])  # single use
    assert kit.connector._pending == {}  # noqa: SLF001  (nothing lingers)


def test_bad_instruments_are_refused_and_nothing_is_stored(kit: Rig) -> None:
    pending = kit.test()["pending"]
    with pytest.raises(ConnectError, match="Instruments are written"):
        kit.connector.save(user="owner", pending=pending, instruments=["<script>"])
    assert kit.written == {} and not kit.config.exists()


def test_a_failure_to_store_the_details_saves_nothing_else(tmp_path: Path) -> None:
    r = Rig(tmp_path)

    def boom(name: str, value: str) -> None:
        raise OSError(f"keychain locked while storing {value}")

    r.connector._write_secret = boom  # noqa: SLF001
    with pytest.raises(ConnectError) as err:
        r.connector.save(user="owner", pending=r.test()["pending"], instruments=[])
    assert SECRET not in str(err.value) and KEY not in str(err.value)
    assert not r.config.exists() and r.events == []


# ------------------------------------------------------------------ through the dashboard
def dash(plane: ControlPlane, tmp_path: Path, kit: Rig) -> Site:
    from bot.interfaces.dashboard import DashboardConfig, create_dashboard

    site = build(plane, tmp_path)
    app = create_dashboard(
        plane, site.auth, config=DashboardConfig(requests_per_minute=0), connector=kit.connector
    )
    from fastapi.testclient import TestClient

    site.client = TestClient(app, base_url="https://testserver", client=("203.0.113.7", 5000))
    return site


def test_the_endpoints_need_a_session_a_csrf_token_and_a_fresh_code(
    plane: ControlPlane, tmp_path: Path, kit: Rig
) -> None:
    site = dash(plane, tmp_path, kit)
    try:
        body = {
            "adapter": "alpaca",
            "credentials": {"key_id": KEY, "secret": SECRET},
            "code": "000000",
        }
        assert site.client.get("/api/brokers/catalog").status_code == 401
        assert site.client.post("/api/brokers/test", json=body).status_code == 401
        assert site.login().status_code == 200
        assert len(site.client.get("/api/brokers/catalog").json()) == 17
        assert site.client.post("/api/brokers/test", json=body).status_code in (
            401,
            403,
        )  # no CSRF token
        wrong = site.post("/api/brokers/test", body)
        assert wrong.status_code == 400 and "2FA code rejected" in wrong.json()["detail"]
        assert kit.built == []  # a wrong code never reaches the broker
        good = site.post("/api/brokers/test", {**body, "code": site.code()})
        assert good.status_code == 200 and good.json()["ok"]
        assert KEY not in good.text and SECRET not in good.text
        saved = site.post(
            "/api/brokers/connect",
            {"pending": good.json()["pending"], "instruments": ["XNAS:AAPL"]},
        )
        assert saved.status_code == 200 and saved.json()["restart_needed"] is True
        assert SECRET not in saved.text and kit.written["alpaca.secret"] == SECRET
    finally:
        site.client.close()


def test_a_malformed_request_never_echoes_the_keys_back(
    plane: ControlPlane, tmp_path: Path, kit: Rig
) -> None:
    site = dash(plane, tmp_path, kit)
    try:
        assert site.login().status_code == 200
        res = site.post(
            "/api/brokers/test",
            {
                "adapter": "alpaca",
                "credentials": {"key_id": KEY, "secret": SECRET},
                "code": "123456",
                "unexpected": [SECRET],
            },
        )
        assert res.status_code == 422
        assert KEY not in res.text and SECRET not in res.text and "unexpected" in res.text
        res = site.post("/api/brokers/test", {"adapter": 5, "credentials": [SECRET], "code": 1})
        assert res.status_code == 422 and SECRET not in res.text
    finally:
        site.client.close()


def test_without_a_connector_the_page_says_to_use_the_command_line(
    plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path)
    try:
        assert site.login().status_code == 200
        res = site.client.get("/api/brokers/catalog")
        assert res.status_code == 501 and "bot setup" in res.json()["detail"]
    finally:
        site.client.close()


def test_the_public_address_is_only_looked_up_when_asked(
    plane: ControlPlane, tmp_path: Path, kit: Rig
) -> None:
    site = dash(plane, tmp_path, kit)
    try:
        assert site.login().status_code == 200
        assert site.client.get("/api/public-ip").json() == {"ip": "203.0.113.9"}
    finally:
        site.client.close()


# ------------------------------------------------------------------ accounts (Task 9)
class _Sink:
    def __init__(self, refuse: str | None = None) -> None:
        self.refuse, self.added = refuse, []

    def check(self, label: str, adapter: str, live: bool) -> str | None:
        return self.refuse

    def add(self, label: str, adapter: str, live: bool, user: str, at: Any) -> None:
        self.added.append((label, adapter, live, user, at))


def test_connecting_a_live_account_records_who_owns_it_and_when(kit: Rig) -> None:
    sink = _Sink()
    kit.connector._accounts = sink  # type: ignore[assignment]  # noqa: SLF001
    kit.adapter = FakeAdapter(paper=False)
    pending = kit.test(live=True)["pending"]
    with pytest.raises(ConnectError, match="this account is yours"):
        kit.connector.save(user="owner", pending=pending, instruments=[])
    assert not sink.added and not kit.written  # nothing stored, nothing recorded
    out = kit.connector.save(user="owner", pending=pending, instruments=[], owner_attested=True)
    assert out["saved"] and sink.added == [("alpaca", "alpaca", True, "owner", kit.now)]


def test_the_licence_is_checked_before_any_detail_is_stored(kit: Rig) -> None:
    kit.connector._accounts = _Sink(refuse="your license allows 1 account; upgrade to add another")  # type: ignore[assignment]  # noqa: SLF001
    with pytest.raises(ConnectError, match="upgrade"):
        kit.connector.save(user="owner", pending=kit.test()["pending"], instruments=[])
    assert not kit.written and not kit.config.exists()

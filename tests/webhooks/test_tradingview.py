from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest

from bot.core.enums import Side
from bot.webhooks.tradingview import (
    TRADINGVIEW_IPS,
    AuthMode,
    ReplayCache,
    WebhookConfig,
    WebhookReceiver,
    WebhookResult,
    asgi_app,
    sign,
)
from tests.strategies.fake import spec_for

SECRET = b"0123456789abcdef-secret"
NOW = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)
IP = TRADINGVIEW_IPS[0]


def make(mode: AuthMode = AuthMode.HMAC, **kw: Any) -> tuple[WebhookReceiver, list[WebhookResult]]:
    sink: list[WebhookResult] = []
    cfg = WebhookConfig(
        secret=SECRET, mode=mode, symbols={"AAPL": spec_for("AAPL")},
        strategies=frozenset({"breakout"}), **kw,
    )  # fmt: skip
    return WebhookReceiver(cfg, sink.append, started_at=NOW - timedelta(minutes=5)), sink


def alert(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "a-1", "ts": NOW.isoformat(), "strategy": "breakout", "symbol": "AAPL",
        "action": "buy", "stop": "180.50", "target": "195",
    }  # fmt: skip
    base.update(over)
    return base


def post(rx: WebhookReceiver, data: dict[str, Any], *, ip: str = IP, now: datetime = NOW,
         signed: bool = True, secret: bytes = SECRET) -> WebhookResult:  # fmt: skip
    body = json.dumps(data).encode()
    headers = {}
    if signed:
        ts = str(int(now.timestamp()))
        headers = {"X-Timestamp": ts, "X-Signature": sign(secret, ts, body)}
    return rx.handle(body=body, headers=headers, remote_ip=ip, now=now)


def test_valid_signed_alert_becomes_a_signal_with_a_stop() -> None:
    rx, sink = make()
    result = post(rx, alert())
    assert result.status == 200 and result.signal is not None
    assert result.signal.side is Side.BUY
    assert result.signal.stop_price == D("180.50") and result.signal.target_price == D(195)
    assert result.signal.strategy_id == "tradingview:breakout"
    assert sink == [result]


def test_exit_alert_becomes_an_exit_request() -> None:
    rx, _ = make()
    result = post(rx, alert(action="exit", stop=None, id="a-2"))
    assert result.accepted and result.exit is not None and result.exit.instrument_key == "XNAS:AAPL"


@pytest.mark.parametrize("variant", ["wrong_secret", "unsigned", "tampered"])
def test_bad_signatures_get_one_uniform_401(variant: str) -> None:
    rx, sink = make()
    data = alert()
    if variant == "wrong_secret":
        r = post(rx, data, secret=b"x" * 24)
    elif variant == "unsigned":
        r = post(rx, data, signed=False)
    else:
        body = json.dumps(data).encode()
        ts = str(int(NOW.timestamp()))
        sig = sign(SECRET, ts, body)
        r = rx.handle(
            body=body.replace(b"buy", b"sell"), headers={"x-timestamp": ts, "x-signature": sig},
            remote_ip=IP, now=NOW,
        )  # fmt: skip
    assert (r.status, r.message) == (401, "unauthorised")
    assert not sink


def test_replay_is_refused_even_with_a_valid_signature() -> None:
    rx, sink = make()
    assert post(rx, alert()).accepted
    again = post(rx, alert(), now=NOW + timedelta(seconds=5))
    assert again.status == 409
    assert len(sink) == 1


def test_stale_future_and_pre_start_alerts_are_refused() -> None:
    rx, _ = make()
    assert post(rx, alert(id="s1", ts=(NOW - timedelta(minutes=5)).isoformat())).status == 400
    assert post(rx, alert(id="s2", ts=(NOW + timedelta(minutes=5)).isoformat())).status == 400
    rx2 = WebhookReceiver(rx.config, lambda r: None, started_at=NOW + timedelta(seconds=1))
    assert post(rx2, alert(id="s3")).status == 400  # stamped before this process started
    assert post(rx, alert(id="s4", ts="not a time")).status == 400
    assert post(rx, alert(id="s5", ts="2026-10-01T15:00:00")).status == 400  # naive time


def test_replay_cache_forgets_old_ids_so_it_cannot_grow_forever() -> None:
    cache = ReplayCache(timedelta(minutes=2), capacity=3)
    assert cache.check_and_add("a", NOW)
    assert not cache.check_and_add("a", NOW)
    assert cache.check_and_add("a", NOW + timedelta(minutes=3))  # expired
    for i in range(10):
        assert cache.check_and_add(f"id{i}", NOW + timedelta(minutes=3, seconds=i))
    assert len(cache._seen) <= 3  # noqa: SLF001


def test_source_ip_allowlist_and_body_limit_and_rate_limit() -> None:
    rx, _ = make()
    assert post(rx, alert(), ip="203.0.113.9").status == 403
    assert post(rx, alert(id="big", note="x" * 5000)).status == 413
    rx2, _ = make(max_per_minute=2)
    statuses = [post(rx2, alert(id=f"r{i}")).status for i in range(4)]
    assert statuses == [200, 200, 429, 429]
    relay, _ = make(allowed_ips=())  # a relay setup: no IP check
    assert post(relay, alert(), ip="10.0.0.5").accepted


def test_allowlists_fail_closed() -> None:
    rx, _ = make()
    assert post(rx, alert(id="x1", symbol="TSLA")).status == 400
    assert post(rx, alert(id="x2", strategy="other")).status == 400
    assert post(rx, alert(id="x3", action="yolo")).status == 400
    with pytest.raises(ValueError, match="fail closed"):
        WebhookConfig(secret=SECRET)
    with pytest.raises(ValueError, match="16 bytes"):
        WebhookConfig(secret=b"short", symbols={"A": spec_for("A")}, strategies=frozenset({"s"}))


@pytest.mark.parametrize("stop", [None, "", "abc", "-5", "0"])
def test_an_alert_without_a_valid_stop_is_refused(stop: Any) -> None:
    rx, sink = make()
    assert post(rx, alert(id="n1", stop=stop)).status == 400
    assert not sink


def test_malformed_bodies_are_refused() -> None:
    rx, _ = make()
    for body in (b"", b"not json", b"[1,2]", b"\xff\xfe", b'{"a": NaN}'):
        assert rx.handle(body=body, headers={}, remote_ip=IP, now=NOW).status == 400


def test_passphrase_mode_for_native_tradingview_alerts() -> None:
    rx, _ = make(AuthMode.PASSPHRASE)
    good = rx.handle(
        body=json.dumps(alert(passphrase=SECRET.decode())).encode(),
        headers={},
        remote_ip=IP,
        now=NOW,
    )
    assert good.accepted
    bad = rx.handle(
        body=json.dumps(alert(id="p2", passphrase="nope")).encode(),
        headers={},
        remote_ip=IP,
        now=NOW,
    )
    assert bad.status == 401
    missing = rx.handle(body=json.dumps(alert(id="p3")).encode(), headers={}, remote_ip=IP, now=NOW)
    assert missing.status == 401


def test_secrets_never_reach_the_logs(caplog: pytest.LogCaptureFixture) -> None:
    rx, _ = make(AuthMode.PASSPHRASE)
    with caplog.at_level(logging.DEBUG):
        rx.handle(
            body=json.dumps(alert(passphrase="wrong-guess-123")).encode(),
            headers={}, remote_ip=IP, now=NOW,
        )  # fmt: skip
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "wrong-guess-123" not in text and SECRET.decode() not in text


def test_asgi_app_round_trip() -> None:
    rx, sink = make()
    app = asgi_app(rx, lambda: NOW)
    body = json.dumps(alert(id="asgi-1")).encode()
    ts = str(int(NOW.timestamp()))
    scope = {
        "type": "http", "method": "POST", "client": (IP, 1234),
        "headers": [(b"x-timestamp", ts.encode()), (b"x-signature", sign(SECRET, ts, body).encode())],
    }  # fmt: skip
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    assert sent[0]["status"] == 200 and sink
    sent.clear()
    asyncio.run(app({**scope, "method": "GET"}, receive, send))
    assert sent[0]["status"] == 405

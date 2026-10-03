"""Approval tokens: the OMS gate that makes the Risk Engine the single chokepoint."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from bot.core.config import load_config
from bot.core.enums import Mode, OrderType, ProductType, TimeInForce
from bot.core.journal import Journal
from bot.risk.errors import ApprovalError, KeyUnavailableError
from bot.risk.keys import StaticKeyProvider
from bot.risk.tokens import (
    ApprovalIssuer,
    ApprovalKind,
    ApprovedOrder,
    JournalNonceStore,
    MemoryNonceStore,
    require_valid_approval,
    verify_approval,
)
from tests.risk.harness import NOW, Harness, aapl

KEY = StaticKeyProvider(b"T" * 32)


class Unavailable:
    def get_key(self) -> bytes:
        raise KeyUnavailableError("keychain locked")


def issue(h: Harness, ttl: int = 30) -> ApprovedOrder:
    req = h.exit_request(
        aapl(),
        side=__import__("bot.core.enums", fromlist=["Side"]).Side.BUY,
        qty="10",
        order_type=OrderType.LIMIT,
        limit="189.35",
        reduce_only=False,
    )
    return ApprovalIssuer(KEY).issue(
        req,
        decision_id="D1",
        kind=ApprovalKind.ENTRY,
        now=NOW,
        ttl=timedelta(seconds=ttl),
        stop_price=D("180"),
    )


def check(approved: object, *, now=NOW, key=KEY, store=None, consume=True):  # type: ignore[no-untyped-def]
    return verify_approval(
        approved,
        key_provider=key,
        now=now,
        nonce_store=store or MemoryNonceStore(),
        consume=consume,
    )  # type: ignore[arg-type]


class TestTokens:
    def test_valid_token(self, h: Harness) -> None:
        approved = issue(h)
        result = check(approved)
        assert result.ok and result.decision_id == "D1"
        assert approved.token.startswith("v1.") and approved.token.count(".") == 2

    @pytest.mark.parametrize(
        "change",
        [
            {"quantity": D(11)},
            {"limit_price": D("189.36")},
            {"order_type": OrderType.MARKET, "limit_price": None},
            {"time_in_force": TimeInForce.GTC},
            {"product": ProductType.MARGIN},
            {"reduce_only": True},
            {"strategy_id": "other"},
            {"client_order_id": "P-" + "9" * 26},
        ],
    )
    def test_any_altered_field_invalidates_the_token(
        self, h: Harness, change: dict[str, object]
    ) -> None:
        approved = issue(h)
        altered = approved.model_copy(
            update={"request": approved.request.model_copy(update=change)}
        )
        result = check(altered)
        assert not result.ok and "altered" in result.reason

    def test_decimal_representation_does_not_matter(self, h: Harness) -> None:
        approved = issue(h)
        same = approved.model_copy(
            update={"request": approved.request.model_copy(update={"quantity": D("10.000")})}
        )
        assert check(same).ok

    def test_forged_wrong_key_malformed_missing(self, h: Harness) -> None:
        approved = issue(h)
        parts = approved.token.split(".")
        forged = approved.model_copy(update={"token": f"{parts[0]}.{parts[1]}.{'0' * 64}"})
        assert "signature is invalid" in check(forged).reason
        assert not check(approved, key=StaticKeyProvider(b"Z" * 32)).ok
        for token in ("", "v2.a.b", "v1.onlytwo", "garbage"):
            assert "malformed" in check(approved.model_copy(update={"token": token})).reason
        assert check(None).reason == "no Risk Engine approval"
        assert not check(approved.request).ok  # a bare OrderRequest is not an approval
        assert "unavailable" in check(approved, key=Unavailable()).reason

    def test_metadata_must_match_token(self, h: Harness) -> None:
        approved = issue(h)
        assert "metadata" in check(approved.model_copy(update={"decision_id": "D2"})).reason
        assert (
            "metadata" in check(approved.model_copy(update={"kind": ApprovalKind.FLATTEN})).reason
        )

    def test_expiry_and_future_issue(self, h: Harness) -> None:
        approved = issue(h, ttl=30)
        assert check(approved, now=NOW + timedelta(seconds=29)).ok
        assert "expired" in check(approved, now=NOW + timedelta(seconds=30)).reason
        assert "future" in check(approved, now=NOW - timedelta(seconds=10)).reason

    def test_single_use(self, h: Harness) -> None:
        approved, store = issue(h), MemoryNonceStore()
        assert check(
            approved, store=store, consume=False
        ).ok  # a read-only pre-check does not consume
        assert check(approved, store=store).ok
        assert "already used" in check(approved, store=store).reason

    def test_replay_blocked_across_restart(self, h: Harness, tmp_path: Path) -> None:
        cfg = load_config(env={}, overrides={"data_dir": str(tmp_path / "n")})
        approved = issue(h)
        first = Journal.open(cfg, Mode.PAPER)
        assert check(approved, store=JournalNonceStore(first)).ok
        first.dispose()
        second = Journal.open(cfg, Mode.PAPER)  # "restart"
        assert "already used" in check(approved, store=JournalNonceStore(second)).reason
        second.dispose()

    def test_require_valid_approval_raises(self, h: Harness) -> None:
        approved = issue(h)
        store = MemoryNonceStore()
        assert (
            require_valid_approval(approved, key_provider=KEY, now=NOW, nonce_store=store)
            is approved
        )
        with pytest.raises(ApprovalError, match="already used"):
            require_valid_approval(approved, key_provider=KEY, now=NOW, nonce_store=store)

    def test_payload_tampering_detected_even_with_matching_request(self, h: Harness) -> None:
        import base64
        import json

        approved = issue(h)
        v, body, mac = approved.token.split(".")
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        payload["exp"] = "2099-01-01T00:00:00+00:00"
        new_body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
        assert (
            "signature is invalid"
            in check(approved.model_copy(update={"token": f"{v}.{new_body}.{mac}"})).reason
        )

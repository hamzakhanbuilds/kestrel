"""The tester's side: opting in, building the message and sending it.

Nothing is sent until the tester runs ``bot share on`` with an invite, and ``bot share off`` stops it.  The traffic is one way: the
tester's bot posts to the monitor; it opens no port for it and reads nothing back but the status code.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from bot.core.clock import Clock, SystemClock
from bot.core.enums import Mode
from bot.core.journal.records import TradeRecord
from bot.core.secrets import redact_text
from bot.interfaces.files import atomic_write_text
from bot.sharing.wire import MAX_BATCH, PATH, ShareBatch, SharedTrade

__all__ = [
    "Consent",
    "Outcome",
    "ShareError",
    "Sharer",
    "build_batches",
    "make_invite",
    "parse_invite",
    "shared_trade",
]

STATE_FILE = "sharing.json"
INVITE_PREFIX = "kst1."
_TOKEN = re.compile(r"^[A-Za-z0-9_\-]{32,64}$")
_LOOPBACK = ("127.0.0.1", "localhost", "::1")
_PLACES = Decimal("0.0000000001")

Post = Callable[[str, dict[str, str], bytes], int]


class ShareError(Exception):
    """Something the tester has to be told.  Messages never contain the token."""


# ------------------------------------------------------------------ invites
def check_url(url: str) -> str:
    """``https://host[:port]`` only (plain http just for a monitor on this same computer)."""
    parts = urlsplit(url.rstrip("/"))
    safe = parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in _LOOPBACK)
    if (
        not safe
        or not parts.hostname
        or parts.username
        or parts.query
        or parts.fragment
        or parts.path
    ):
        raise ShareError("the monitor address must look like https://name.example:port")
    return url.rstrip("/")


def make_invite(url: str, token: str) -> str:
    raw = json.dumps({"u": check_url(url), "t": token}).encode()
    return INVITE_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def parse_invite(invite: str) -> tuple[str, str]:
    text = invite.strip()
    try:
        if not text.startswith(INVITE_PREFIX):
            raise ValueError
        body = text[len(INVITE_PREFIX) :]
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        url, token = str(data["u"]), str(data["t"])
    except (ValueError, KeyError, TypeError):
        raise ShareError("that is not a Kestrel monitor invite") from None
    if not _TOKEN.match(token):
        raise ShareError("that is not a Kestrel monitor invite")
    return check_url(url), token


# ------------------------------------------------------------------ the message
def _number(value: Decimal) -> str:
    exponent = value.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -10:
        value = value.quantize(_PLACES)
    return format(value, "f")


def trade_ref(trade_id: str) -> str:
    return hashlib.sha256(trade_id.encode()).hexdigest()[:32]


def shared_trade(trade: TradeRecord) -> SharedTrade | None:
    """Copy the named fields, one by one, out of a journal record.  ``None`` if a value does not fit its pattern (the trade is then
    not sent at all: nothing is cleaned up or truncated) or contains a secret this process knows."""
    try:
        shared = SharedTrade(
            ref=trade_ref(trade.trade_id),
            symbol=trade.instrument_key,
            side="buy" if trade.side.value.lower() == "buy" else "sell",
            quantity=_number(trade.quantity),
            entry_price=_number(trade.actual_entry_price),
            exit_price=_number(trade.exit_price),
            pnl=_number(trade.pnl_base.amount),
            costs=_number(trade.costs.amount),
            currency=trade.pnl_base.currency,
            opened_at=trade.entry_fill_ts.isoformat(),
            closed_at=trade.closed_at.isoformat(),
        )
    except (ValidationError, ArithmeticError):
        return None
    text = shared.model_dump_json()
    return shared if redact_text(text) == text else None


def build_batches(trades: Sequence[TradeRecord], mode: Mode) -> tuple[list[ShareBatch], int]:
    """The messages for ``trades``, and how many trades were left out."""
    shared = [s for s in (shared_trade(t) for t in trades) if s is not None]
    name: Literal["paper", "live"] = "live" if mode is Mode.LIVE else "paper"
    batches = [
        ShareBatch(schema_version=1, mode=name, trades=shared[i : i + MAX_BATCH])
        for i in range(0, len(shared), MAX_BATCH)
    ]
    return batches, len(trades) - len(shared)


# ------------------------------------------------------------------ consent
@dataclass(frozen=True)
class Consent:
    url: str
    token: str
    since: datetime | None  # trades closed before this are never sent; None = the whole history
    # mode -> {"at": newest accepted closed_at, "refs": the accepted trades closed at that moment}
    cursors: dict[str, dict[str, Any]]
    last_sent: str | None = None

    def floor(self, mode: Mode) -> datetime | None:
        """Where to read the journal from (inclusive)."""
        cursor = self.cursors.get(mode.value)
        return datetime.fromisoformat(cursor["at"]) if cursor else self.since

    def unsent(self, trades: Sequence[TradeRecord], mode: Mode) -> list[TradeRecord]:
        """``trades`` without those the monitor already has, so a quiet bot sends nothing."""
        cursor = self.cursors.get(mode.value)
        if not cursor:
            return list(trades)
        done = set(cursor["refs"])
        return [t for t in trades if trade_ref(t.trade_id) not in done]


@dataclass(frozen=True)
class Outcome:
    sent: int = 0
    skipped: int = 0


def _post(url: str, headers: dict[str, str], body: bytes) -> int:
    return httpx.post(
        url, headers=headers, content=body, timeout=15, follow_redirects=False
    ).status_code


class Sharer:
    def __init__(self, data_dir: Path | str, *, clock: Clock | None = None, post: Post = _post):
        self.path = Path(data_dir) / STATE_FILE
        self.clock = clock or SystemClock()
        self._post = post

    def consent(self) -> Consent | None:
        """The tester's opt-in, or ``None``.  A missing or damaged file means "not sharing"."""
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            since = datetime.fromisoformat(d["since"]) if d["since"] else None
            return Consent(
                check_url(d["url"]), str(d["token"]), since, dict(d["cursors"]), d.get("last_sent")
            )
        except (OSError, ValueError, KeyError, TypeError, ShareError):
            return None

    def _save(self, c: Consent) -> None:
        atomic_write_text(
            self.path,
            json.dumps(
                {
                    "url": c.url,
                    "token": c.token,
                    "since": c.since.isoformat() if c.since else None,
                    "cursors": c.cursors,
                    "last_sent": c.last_sent,
                }
            ),
            mode=0o600,
        )

    def opt_in(self, invite: str, *, include_history: bool = False) -> Consent:
        url, token = parse_invite(invite)
        consent = Consent(url, token, None if include_history else self.clock.now(), {})
        self._save(consent)
        return consent

    def opt_out(self) -> bool:
        try:
            self.path.unlink()
        except FileNotFoundError:
            return False
        return True

    def send(self, consent: Consent, batches: Sequence[ShareBatch]) -> int:
        """Post the messages; remembers progress after each accepted one.  Raises :class:`ShareError`."""
        sent = 0
        for batch in batches:
            headers = {
                "Authorization": f"Bearer {consent.token}",
                "Content-Type": "application/json",
            }
            try:
                status = self._post(consent.url + PATH, headers, batch.model_dump_json().encode())
            except httpx.HTTPError as exc:
                raise ShareError(
                    f"the monitor could not be reached ({type(exc).__name__})"
                ) from None
            if status == 401:
                raise ShareError("the monitor no longer accepts this invite; ask for a new one")
            if status != 200:
                raise ShareError(f"the monitor refused the message (HTTP {status})")
            sent += len(batch.trades)
            current = self.consent()
            if current is None or current.token != consent.token:
                break  # the tester opted out (or in again) while we were sending: stop, write nothing
            newest = max(datetime.fromisoformat(t.closed_at) for t in batch.trades)
            refs = [t.ref for t in batch.trades if datetime.fromisoformat(t.closed_at) == newest]
            previous = current.cursors.get(batch.mode)
            if previous and previous["at"] == newest.isoformat():
                refs = sorted({*refs, *previous["refs"]})
            self._save(
                replace(
                    current,
                    cursors={
                        **current.cursors,
                        batch.mode: {"at": newest.isoformat(), "refs": refs},
                    },
                    last_sent=self.clock.now().isoformat(),
                )
            )
        return sent

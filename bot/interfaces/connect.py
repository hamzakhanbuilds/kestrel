"""Connecting a broker from the dashboard (Task 8, Phase 4.2).

Two separate steps, so a typo is found before anything is stored:

1. ``test``: builds the broker's connection from the details typed in, reads the account, checks permissions, and *saves nothing*.
2. ``save``: only for a test that just passed. Stores the details exactly as ``bot setup`` does (the OS keychain or the owner-only
   secrets file, never ``config.yaml``) and adds the broker to ``config.yaml``. The bot is restarted by the customer to use it.

Safeguards, each covered by a test:

* The caller (the dashboard) requires a signed-in session, a CSRF token and a fresh authenticator code for ``test``.
* Credential values never appear in a response, a log line, a journal entry or an error message: every message is scrubbed of the
  values just typed before it leaves this module. Only the last four characters of the account number are returned.
* A tested connection waits server-side for at most ten minutes, belongs to the user who tested it, and can be saved once.
* Nothing here changes the trading mode: going live stays a separate step with its own checks (SPEC 1.1).
* The paper simulator can't be connected here, and a live adapter can't be connected as practice (or the reverse).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets as pysecrets
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import yaml

from bot.brokers.base import AdapterError
from bot.brokers.registry import AdapterRegistry
from bot.core.enums import Mode
from bot.core.journal import EventType, Journal, NewEvent
from bot.core.secrets import Secret, redact_secret_patterns

__all__ = ["BrokerConnector", "ConnectError", "explain_failure", "load_copy"]

PENDING_TTL = timedelta(minutes=10)
MAX_VALUE = 4096
COPY_FILE = Path(__file__).parent / "static" / "brokers.json"

# what a failure means, in plain words. Checked in order; a broker's own entries in brokers.json go first.
GENERIC_FIXES: list[tuple[str, str]] = [
    (
        "unauthorized|forbidden|401|403|invalid.*(key|token|credential)|authenticat|login failed|bad credentials",
        "The broker didn't accept these details. Check that you copied each one fully with no spaces, that they are from the same "
        "kind of account (practice or real), and that the key hasn't been deleted or expired.",
    ),
    (
        "permission|not allowed|scope|not enabled|insufficient",
        "The key doesn't have a permission it needs. Open the key's settings on your broker's site and turn on trading and reading "
        "orders. Leave withdrawals off.",
    ),
    (
        "whitelist|not registered|ip address|ip not|allowed ip",
        "The broker only accepts requests from a registered address. Register this computer's public address with your broker, "
        "then test again.",
    ),
    (
        "expired|token.*(invalid|old)|session.*(invalid|ended)",
        "The login has expired. Log in to your broker again to get a fresh one, then test again.",
    ),
    (
        "rate limit|too many requests|429",
        "The broker is limiting how fast requests can be made. Wait a minute and test again.",
    ),
    (
        "timeout|timed out|connect|network|dns|unreachable|refused",
        "The bot couldn't reach the broker. Check your internet connection and the broker's status page, then test again.",
    ),
]
FALLBACK_FIX = "The broker answered with something unexpected. If it happens again, check the broker's status page or ask the seller."


_SIMULATORS = ("paper", "perps_practice")  # nothing to connect: there is no broker behind them


class AccountSink(Protocol):
    """Where a newly connected broker is recorded as one of the customer's accounts (the licence is checked first)."""

    def check(self, label: str, adapter: str, live: bool) -> str | None:
        """Why another account cannot be added (``None`` when it can)."""
        ...

    def add(self, label: str, adapter: str, live: bool, user: str, at: datetime) -> None: ...


class ConnectError(RuntimeError):
    """A problem the customer can fix; the message is safe to show (it never contains a credential)."""


@dataclass
class _Pending:
    user: str
    adapter: str
    label: str
    live: bool
    credentials: dict[str, Any]
    account_id: str
    currency: str
    expires: datetime
    values: list[str] = field(default_factory=list)


def load_copy() -> dict[str, dict[str, Any]]:
    """The editable broker copy (``static/brokers.json``), by adapter name."""
    return {b["id"]: b for b in json.loads(COPY_FILE.read_text(encoding="utf-8"))["brokers"]}


def explain_failure(adapter: str, message: str, extra: list[dict[str, str]] | None = None) -> str:
    """A plain fix for an error message. The broker's own entries come first, then the general ones."""
    import re  # noqa: PLC0415

    text = message.lower()
    for entry in extra or []:
        if re.search(entry["match"], text):
            return entry["fix"]
    for pattern, fix in GENERIC_FIXES:
        if re.search(pattern, text):
            return fix
    return FALLBACK_FIX


def _mask(account_id: str) -> str:
    tail = account_id[-4:] if len(account_id) > 4 else account_id
    return f"ending {tail}" if len(account_id) > 4 else tail


class BrokerConnector:
    def __init__(
        self,
        registry: AdapterRegistry,
        *,
        config_path: Path,
        write_secret: Callable[[str, str], None],
        specs_of: Callable[[type], list[Any]],
        name_secret: Callable[[str, str], str],
        now: Callable[[], datetime],
        journal: Journal | None = None,
        license_problem: Callable[[str], str | None] | None = None,
        public_ip: Callable[[], Awaitable[str | None]] | None = None,
        timeout: float = 25.0,
        accounts: AccountSink | None = None,
    ) -> None:
        self._accounts = accounts
        self.registry, self.config_path, self._write_secret, self._now = (
            registry,
            Path(config_path),
            write_secret,
            now,
        )
        self.journal, self._license_problem, self._public_ip, self._timeout = (
            journal,
            license_problem,
            public_ip,
            timeout,
        )
        self._specs_of, self._name_secret = (
            specs_of,
            name_secret,
        )  # injected: the runtime layer owns how adapters declare their details
        self._copy = load_copy()
        self._pending: dict[str, _Pending] = {}

    # ------------------------------------------------------------------ the catalogue
    def catalog(self) -> list[dict[str, Any]]:
        """Every broker that exists in the code, with its plain-language copy and the details it needs."""
        out = []
        for name in self.registry.names:
            if name in _SIMULATORS:
                continue
            cls = self.registry.adapter_class(name)
            specs = self._specs_of(cls) if cls else []
            copy = self._copy.get(name, {})
            helps = copy.get("fields", {})
            out.append({
                "id": name, "name": copy.get("name", name.replace("_", " ").title()), "regions": copy.get("regions", ["global"]),
                "summary": copy.get("summary", ""), "needs": copy.get("needs", []), "maturity": copy.get("maturity", ""),
                "portal": copy.get("portal"), "steps": copy.get("steps", []),
                "fields": [
                    {"name": s.parameter, "secret": s.secret, "required": s.required,
                     "label": helps.get(s.parameter, {}).get("label", s.parameter.replace("_", " ").capitalize()),
                     "help": helps.get(s.parameter, {}).get("help", ""), "soft_pattern": helps.get(s.parameter, {}).get("soft_pattern"),
                     "soft_hint": helps.get(s.parameter, {}).get("soft_hint")}
                    for s in specs
                ],
            })  # fmt: skip
        return out

    async def public_ip(self) -> str | None:
        return await self._public_ip() if self._public_ip else None

    # ------------------------------------------------------------------ step 1: test (saves nothing)
    def _clean(self, adapter: str, credentials: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        cls = self.registry.adapter_class(adapter)
        specs = {s.parameter: s for s in self._specs_of(cls)} if cls else {}
        unknown = set(credentials) - set(specs)
        if unknown:
            raise ConnectError(
                "These details aren't used by this broker: " + ", ".join(sorted(unknown))
            )
        clean: dict[str, Any] = {}
        values: list[str] = []
        for name, spec in specs.items():
            raw = credentials.get(name)
            value = "" if raw is None else str(raw).strip()
            if len(value) > MAX_VALUE:
                raise ConnectError(f"{name.replace('_', ' ').capitalize()} is too long.")
            if not value:
                if spec.required:
                    raise ConnectError(f"{name.replace('_', ' ').capitalize()} is needed.")
                continue
            clean[name] = Secret(value) if spec.secret else value
            values.append(value)
        return clean, values

    @staticmethod
    def _scrub(text: str, values: list[str]) -> str:
        for v in sorted(values, key=len, reverse=True):
            if len(v) >= 4:
                text = text.replace(v, "[hidden]")
        return redact_secret_patterns(text)

    async def test(
        self, *, user: str, adapter: str, label: str, live: bool, credentials: dict[str, Any]
    ) -> dict[str, Any]:
        if adapter not in self.registry.names or adapter in _SIMULATORS:
            raise ConnectError("That broker isn't available.")
        label = (label or adapter).strip().lower()
        if not label.replace("_", "").replace("-", "").isalnum() or len(label) > 32:
            raise ConnectError("Use a short name with letters and numbers only.")
        if live and self._license_problem and (problem := self._license_problem(adapter)):
            raise ConnectError(
                f"{problem}. Choose another broker, or ask the seller to extend the license."
            )
        clean, values = self._clean(adapter, credentials)
        copy = self._copy.get(adapter, {})
        checks: list[dict[str, str]] = []
        account = None
        built = None
        try:
            built = self.registry.create_for_mode(
                adapter, Mode.LIVE if live else Mode.PAPER, **clean
            )
            await asyncio.wait_for(built.connect(), self._timeout)
            health = await asyncio.wait_for(built.health(), self._timeout)
            if not health.ok:
                raise AdapterError(f"{adapter} is reachable but not healthy: {health.detail}")
            checks.append(_check("connection", "Connection", "pass", "Connected."))
            account = await asyncio.wait_for(built.account_summary(), self._timeout)
        except (AdapterError, TimeoutError, TypeError, ValueError, OSError) as exc:
            message = self._scrub(str(exc) or type(exc).__name__, values)
            fix = explain_failure(adapter, message, copy.get("fixes"))
            checks.append(_check("connection", "Connection", "fail", fix, raw=message))
            return {"ok": False, "checks": checks, "pending": None}
        finally:
            if built is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(built.disconnect(), 5)
        if not account.account_id:
            checks.append(
                _check(
                    "account",
                    "Your account",
                    "fail",
                    "The broker returned no account number. Contact your broker.",
                )
            )
            return {"ok": False, "checks": checks, "pending": None}
        checks.append(
            _check(
                "account",
                "Your account",
                "pass",
                f"Found an account {_mask(str(account.account_id))} at {account.broker}.",
            )
        )
        currency = str(
            getattr(getattr(account, "equity", None), "currency", "")
            or getattr(account, "currency", "")
            or ""
        )
        if currency:
            checks.append(_check("currency", "Account currency", "pass", currency))
        is_paper_env = bool(getattr(built, "paper", False))
        if live and is_paper_env:
            checks.append(
                _check(
                    "environment",
                    "Practice or real",
                    "fail",
                    "These details are for a practice account, but you chose real money. Use real-account details, or choose practice.",
                )
            )
        elif not live and not is_paper_env:
            checks.append(
                _check(
                    "environment",
                    "Practice or real",
                    "fail",
                    "These details are for a real account, but you chose practice. Use practice details, or choose real money on purpose.",
                )
            )
        else:
            checks.append(
                _check(
                    "environment",
                    "Practice or real",
                    "pass",
                    "Real account." if live else "Practice account: no real money.",
                )
            )
        probe = getattr(built, "account_profile", None)
        if probe is None:
            checks.append(
                _check(
                    "permissions",
                    "What the key may do",
                    "warn",
                    "This broker doesn't say what a key is allowed to do.",
                    how="On your broker's site, check that the key can trade and read orders.",
                )
            )
        else:
            try:
                profile = await asyncio.wait_for(probe(), self._timeout)
                ok = bool(getattr(profile, "trading_allowed", False))
                checks.append(
                    _check(
                        "permissions",
                        "What the key may do",
                        "pass" if ok else "fail",
                        "Trading is enabled." if ok else "This account isn't enabled for trading.",
                        how="" if ok else "Ask your broker to enable trading on the account.",
                    )
                )
            except Exception as exc:
                checks.append(
                    _check(
                        "permissions", "What the key may do", "warn", self._scrub(str(exc), values)
                    )
                )
        checks.append(
            _check(
                "withdrawals",
                "Withdrawals",
                "warn",
                "This can't be checked from here.",
                how="On your broker's site, make sure this key can't withdraw money.",
            )
        )
        ok = not any(c["status"] == "fail" for c in checks)
        token = None
        if ok:
            token = pysecrets.token_urlsafe(24)
            self._sweep()
            self._pending[token] = _Pending(
                user,
                adapter,
                label,
                live,
                dict(clean),
                str(account.account_id),
                currency,
                self._now() + PENDING_TTL,
                values,
            )
        return {
            "ok": ok,
            "checks": checks,
            "pending": token,
            "account_hint": _mask(str(account.account_id)),
            "currency": currency,
            "live": live,
            "label": label,
        }

    def _sweep(self) -> None:
        now = self._now()
        for key in [k for k, p in self._pending.items() if p.expires <= now]:
            self._pending.pop(key).credentials.clear()

    # ------------------------------------------------------------------ step 2: save (only after a passing test)
    def save(
        self, *, user: str, pending: str, instruments: list[str], owner_attested: bool = False
    ) -> dict[str, Any]:
        self._sweep()
        p = self._pending.get(pending)
        if p is None or p.user != user:
            raise ConnectError("That test has expired. Test the connection again, then save.")
        if self._accounts is not None:
            if p.live and not owner_attested:
                raise ConnectError(
                    "Please confirm that this account is yours and that you are trading your own money."
                )
            refusal = self._accounts.check(p.label, p.adapter, p.live)
            if refusal:
                raise ConnectError(refusal)  # nothing has been stored yet
        cleaned = [i.strip() for i in instruments if i.strip()]
        if len(cleaned) > 200 or any(
            len(i) > 64 or not all(c.isalnum() or c in ":-._/" for c in i) for i in cleaned
        ):
            raise ConnectError("Instruments are written like XNAS:AAPL, separated by commas.")
        try:
            for name, value in p.credentials.items():
                self._write_secret(
                    self._name_secret(p.label, name),
                    value.reveal() if isinstance(value, Secret) else str(value),
                )
        except Exception as exc:
            raise ConnectError(
                "The details could not be stored safely, so nothing was saved: "
                + self._scrub(str(exc), p.values)
            ) from None
        first_broker = self._upsert_broker(
            {
                "name": p.label,
                "adapter": p.adapter,
                "account_id": p.account_id,
                "instruments": cleaned,
            },
            practice=not p.live,
        )
        if self._accounts is not None:
            self._accounts.add(p.label, p.adapter, p.live, user, self._now())
        if self.journal is not None:
            self.journal.append(
                NewEvent(
                    event_type=EventType.CONFIG_CHANGE,
                    account_id=p.label,
                    payload={
                        "broker_connected": {
                            "label": p.label,
                            "adapter": p.adapter,
                            "live": p.live,
                            "account": _mask(p.account_id),
                            "by": user,
                        }
                    },
                )
            )
        self._pending.pop(pending).credentials.clear()
        return {
            "saved": True,
            "label": p.label,
            "restart_needed": True,
            "mode_set_to_paper": first_broker and not p.live,
        }

    def _upsert_broker(self, entry: dict[str, Any], *, practice: bool) -> bool:
        """Add or replace the broker in ``config.yaml`` (atomic write, other settings untouched). Returns True when it also set
        paper mode because this was the first broker. A live broker never changes the mode."""
        doc: dict[str, Any] = {}
        if self.config_path.exists():
            doc = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
        brokers = [b for b in doc.get("brokers", []) if b.get("name") != entry["name"]]
        set_paper = practice and not brokers and "mode" not in doc
        brokers.append(entry)
        doc["brokers"] = brokers
        if set_paper:
            doc["mode"] = "paper"
        fd, tmp = tempfile.mkstemp(
            dir=self.config_path.parent or ".", prefix=".config-", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                yaml.safe_dump(doc, fh, sort_keys=False)
            if self.config_path.exists():
                os.chmod(tmp, self.config_path.stat().st_mode & 0o777)
            os.replace(tmp, self.config_path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
        return set_paper


def _check(
    name: str, title: str, status: str, detail: str, *, how: str = "", **extra: str
) -> dict[str, str]:
    return {"name": name, "title": title, "status": status, "detail": detail, "how": how, **extra}

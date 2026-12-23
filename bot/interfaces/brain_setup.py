"""Choosing your own AI model from the dashboard: your key, any model.

Two steps, like connecting a broker (:mod:`bot.interfaces.connect`):

1. ``test``: one small request to the chosen service with the key typed in.  Nothing is saved.
2. ``save``: only for a test that just passed.  The key goes to the OS keychain or the owner-only
   secrets file, never to ``config.yaml``; the choice of model goes into ``ai.hamza``.  It takes
   effect when the bot restarts.

Safeguards, each covered by a test:

* The dashboard requires a signed-in session, a CSRF token and a fresh authenticator code to test.
* A key never appears in an answer, an error, a log line or the journal.  A stored key is never
  sent to an address it was not saved for.
* Nothing here changes the trading mode, writes ``live``, or switches the desk on.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets as pysecrets
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from bot.ai.client import AnthropicClient, LlmClient, LlmError, LlmRequest
from bot.ai.compatible import OPENAI_URL, CompatibleClient
from bot.ai.config import ModelPrice
from bot.ai.gemini import GeminiClient
from bot.ai.openrouter import OpenRouterClient
from bot.ai.providers import PROVIDERS, Provider, check_base_url, check_model, read_price
from bot.ai.schemas import MalformedOutput, extract_json_object
from bot.core.enums import Timeframe
from bot.core.journal import EventType, Journal, NewEvent
from bot.core.secrets import Secret, redact_secret_patterns

__all__ = ["BrainSetup", "SetupError"]

PENDING_TTL = timedelta(minutes=10)
_PROBE_SYSTEM = 'Answer with exactly this JSON object and nothing else: {"ok": true}'

# What the person must know about each service before giving the desk their key.  Read 2026-12-23;
# the service's own terms are what count.
TERMS = {
    "gemini": (
        "Google says the Gemini API is for professional or business use, not consumer use, and "
        "not to rely on it for financial advice. You must be 18 or older. Free-tier prompts may "
        "be used by Google and read by people. In the EEA, Switzerland and the UK only the paid "
        "tier may be used.",
        "https://ai.google.dev/gemini-api/terms",
    ),
    "claude": (
        "Anthropic's usage policy says a qualified person must review a buy or sell "
        "recommendation before it is acted on, and that the person affected is told AI was used. "
        "Trading on its own with real money does not do that.",
        "https://www.anthropic.com/legal/aup",
    ),
    "openai": (
        "OpenAI's usage policies do not allow automating high-stakes financial actions without "
        "human review, or advice that needs a licence without a licensed person involved.",
        "https://openai.com/policies/usage-policies/",
    ),
    "openrouter": (
        "OpenRouter gives no warranty for financial use and you are responsible for checking "
        "answers. You must be 18 or older. Each model also has its maker's terms, and free "
        "models may keep and train on prompts.",
        "https://openrouter.ai/terms",
    ),
    "custom": (
        "Read the terms of the service or model you connect. You are responsible for how you use "
        "its answers.",
        "",
    ),
}


class SetupError(RuntimeError):
    """A problem the person can fix; the message is safe to show (it never contains a key)."""


@dataclass
class _Pending:
    user: str
    provider: str
    model: str
    base_url: str
    price: ModelPrice | None
    key: Secret | None  # None: use the key already stored
    expires: datetime


class BrainSetup:
    def __init__(
        self,
        *,
        config_path: Path,
        write_secret: Callable[[str, str], None],
        read_secret: Callable[[str], Secret | None],
        now: Callable[[], datetime],
        journal: Journal | None = None,
        client_for: Callable[[str, Secret | None, str], LlmClient] | None = None,
        timeout: float = 45.0,
    ) -> None:
        self.config_path = Path(config_path)
        self._write_secret, self._read_secret, self._now = write_secret, read_secret, now
        self.journal, self._timeout = journal, timeout
        self._client_for = client_for or _client_for
        self._pending: dict[str, _Pending] = {}

    def _config(self) -> dict[str, Any]:
        if not self.config_path.exists():
            return {}
        doc = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
        return doc if isinstance(doc, dict) else {}

    def options(self) -> dict[str, Any]:
        """What the screen shows: the services, the current choice and the connected accounts.
        Whether a key is stored is said; the key itself is never returned."""
        doc = self._config()
        ai = doc.get("ai") or {}
        desk = ai.get("hamza") or {}
        brokers = doc.get("brokers") or []
        return {
            "providers": [
                {
                    "key": p.key,
                    "label": p.label,
                    "default_model": p.default_model,
                    "key_needed": p.key_needed,
                    "has_key": self._read_secret(p.secret) is not None,
                    "terms": TERMS[p.key][0],
                    "terms_url": TERMS[p.key][1],
                }
                for p in PROVIDERS.values()
            ],
            "current": {
                "enabled": bool(ai.get("enabled")) and bool(desk),
                "provider": desk.get("brain", "gemini") if desk else None,
                "model": desk.get("model", ""),
                "base_url": desk.get("base_url", ""),
                "price_per_million": desk.get("price_per_million"),
                "instruments": desk.get("instruments") or [],
                "account": desk.get("account", ""),
                "timeframe": desk.get("timeframe", "1h"),
                "live": desk.get("live") is True,
            },
            "accounts": [
                {"name": b.get("name"), "instruments": b.get("instruments") or []}
                for b in brokers
                if isinstance(b, dict) and b.get("name")
            ],
            "timeframes": [t.value for t in Timeframe],
        }

    # ------------------------------------------------------------------ step 1: test (saves nothing)
    async def test(
        self,
        *,
        user: str,
        provider: str,
        model: str,
        base_url: str = "",
        api_key: str = "",
        price: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        found = PROVIDERS.get(provider)
        if found is None:
            raise SetupError("Choose a service from the list.")
        try:
            model = check_model(model or found.default_model)
            base_url = check_base_url(base_url) if provider == "custom" else ""
            asked = read_price(price)
        except ValueError as exc:
            text = str(exc)
            raise SetupError(text[0].upper() + text[1:] + ".") from None
        typed = api_key.strip()
        if len(typed) > 4096 or any(c.isspace() for c in typed):
            raise SetupError("That key has a space or line break in it. Paste it again.")
        key = Secret(typed) if typed else None
        using = key or self._stored_key(found, base_url)
        if using is None and found.key_needed:
            raise SetupError("Paste your API key.")
        request = LlmRequest(model, _PROBE_SYSTEM, "Reply now.", 2000, cache_system=False)
        try:
            client = self._client_for(provider, using, base_url)
            answer = await asyncio.wait_for(
                client.complete(request, timeout=self._timeout), self._timeout
            )
        except (LlmError, TimeoutError) as exc:
            message = str(exc) or "no answer in time"
            if using is not None:
                message = message.replace(using.reveal(), "[hidden]")
            return {
                "ok": False,
                "detail": redact_secret_patterns(message)[:300],
                "pending": None,
            }
        try:
            extract_json_object(answer.text)
            note = ""
        except MalformedOutput:
            note = (
                "It answered, but not in the form the desk reads. Its trade ideas may be ignored; "
                "try another model."
            )
        self._sweep()
        token = pysecrets.token_urlsafe(24)
        self._pending[token] = _Pending(
            user, provider, model, base_url, asked, key, self._now() + PENDING_TTL
        )
        return {"ok": True, "detail": note, "model": answer.model, "pending": token}

    def _stored_key(self, provider: Provider, base_url: str) -> Secret | None:
        if provider.key == "custom":  # only to the address it was saved for
            desk = (self._config().get("ai") or {}).get("hamza") or {}
            if str(desk.get("base_url", "")).rstrip("/") != base_url:
                return None
        return self._read_secret(provider.secret)

    def _sweep(self) -> None:
        now = self._now()
        for token in [t for t, p in self._pending.items() if p.expires <= now]:
            del self._pending[token]

    # ------------------------------------------------------------------ step 2: save
    def save(
        self,
        *,
        user: str,
        pending: str,
        account: str,
        instruments: list[str],
        timeframe: str,
        accepted_terms: bool,
    ) -> dict[str, Any]:
        self._sweep()
        p = self._pending.get(pending)
        if p is None or p.user != user:
            raise SetupError("That test has expired. Test again, then save.")
        if not accepted_terms:
            raise SetupError("Read the service's terms note and tick the box first.")
        cleaned = [i.strip() for i in instruments if i.strip()]
        if not cleaned or len(cleaned) > 20 or not all(_instrument(i) for i in cleaned):
            raise SetupError("List up to 20 instruments, written like BINANCE:BTC/USDT.")
        if timeframe not in {t.value for t in Timeframe}:
            raise SetupError("Choose a timeframe from the list.")
        doc = self._config()
        names = [b.get("name") for b in doc.get("brokers") or [] if isinstance(b, dict)]
        if account not in names:
            raise SetupError("Connect a broker first, then choose its account here.")
        provider = PROVIDERS[p.provider]
        desk = (doc.get("ai") or {}).get("hamza") or {}
        if desk.get("live") is True and desk.get("account") != account:
            raise SetupError(
                "Real-money trading is set up for another account. Change it in config.yaml."
            )
        orphaned = (  # an old key saved for another address must not start going to this one
            p.provider == "custom"
            and p.key is None
            and self._stored_key(provider, p.base_url) is None
            and self._read_secret(provider.secret) is not None
        )
        if orphaned:
            raise SetupError("The stored key is for another address. Paste the key for this one.")
        if p.key is not None:
            try:
                self._write_secret(provider.secret, p.key.reveal())
            except Exception:
                raise SetupError(
                    "The key could not be stored safely, so nothing was saved."
                ) from None
            stored = self._read_secret(provider.secret)
            if stored is None or stored != p.key:
                raise SetupError(
                    f"Another value named {provider.secret} (an environment variable or Docker "
                    "secret) is used before the saved one. Remove it, then save again."
                )
        ai = dict(doc.get("ai") or {})
        desk = dict(ai.get("hamza") or {})
        for name in ("model", "base_url", "price_per_million"):
            desk.pop(name, None)
        desk.update(brain=p.provider, model=p.model, instruments=cleaned)
        desk.update(account=account, timeframe=timeframe)
        if p.base_url:
            desk["base_url"] = p.base_url
        if p.price is not None:
            desk["price_per_million"] = {"input": str(p.price.input), "output": str(p.price.output)}
        ai.update(enabled=True, hamza=desk)
        doc["ai"] = ai
        self._write_config(doc)
        if self.journal is not None:
            self.journal.append(
                NewEvent(
                    event_type=EventType.CONFIG_CHANGE,
                    payload={
                        "ai_model_saved": {"provider": p.provider, "model": p.model, "by": user}
                    },
                )
            )
        del self._pending[pending]
        return {"saved": True, "restart_needed": True}

    def _write_config(self, doc: dict[str, Any]) -> None:
        """Atomic, keeping the file's permissions."""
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


def _instrument(text: str) -> bool:
    return len(text) <= 64 and ":" in text and all(c.isalnum() or c in ":-._/" for c in text)


def _client_for(provider: str, key: Secret | None, base_url: str) -> LlmClient:
    reveal: Any = key.reveal if key is not None else None
    if provider == "gemini":
        return GeminiClient(reveal)
    if provider == "claude":
        return AnthropicClient(reveal)
    if provider == "openrouter":
        return OpenRouterClient(reveal)
    return CompatibleClient(
        reveal, base_url=base_url or OPENAI_URL, label=PROVIDERS[provider].label
    )

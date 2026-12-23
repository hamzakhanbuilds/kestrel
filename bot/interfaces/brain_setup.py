"""Choosing your own AI model from the dashboard: your key, any model.

Two steps, like connecting a broker (:mod:`bot.interfaces.connect`):

1. ``test``: one small request to the chosen service with the key typed in.  Nothing is saved.
2. ``save``: only for a test that just passed.  The key goes to the OS keychain or the owner-only
   secrets file, never to ``config.yaml``; the choice of model goes into ``ai.hamza``.  The desk
   takes it at once; if that is not possible, at the next restart.

``use`` goes back to a service connected before, without typing its key again.

Safeguards, each covered by a test:

* The dashboard requires a signed-in session, a CSRF token and a fresh authenticator code to test.
* A key never appears in an answer, an error, a log line or the journal.  A stored key is never
  sent to an address it was not saved for.
* Nothing here changes the trading mode, writes ``live``, or switches the desk on.
* The model can be changed only while the desk is OFF.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets as pysecrets
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import yaml

from bot.ai.claude_cli import ClaudeCliClient
from bot.ai.client import AnthropicClient, LlmClient, LlmError, LlmRequest
from bot.ai.compatible import OPENAI_URL, CompatibleClient
from bot.ai.config import ModelPrice
from bot.ai.gemini import GeminiClient
from bot.ai.openrouter import OpenRouterClient
from bot.ai.providers import (
    CHOICES,
    LOCAL_URLS,
    NEEDS_ADDRESS,
    PROVIDERS,
    XAI_URL,
    Provider,
    check_base_url,
    check_key,
    check_model,
    read_price,
)
from bot.ai.schemas import MalformedOutput, extract_json_object
from bot.core.clock import SystemClock
from bot.core.enums import Timeframe
from bot.core.journal import EventType, Journal, NewEvent
from bot.core.secrets import Secret, redact_secret_patterns

__all__ = ["BrainSetup", "SetupError"]

PENDING_TTL = timedelta(minutes=10)
_PER_SERVICE = ("model", "base_url", "price_per_million")
_LOG = logging.getLogger(__name__)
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
    "claude_code": (
        "This uses your own Claude plan. Anthropic's consumer terms say not to rely on Claude to "
        "buy or sell securities, and not to use it through a bot or script without an API key "
        "unless Anthropic permits it. Your account may be limited or closed. An Anthropic API key "
        "is the other way to use Claude.",
        "https://www.anthropic.com/legal/consumer-terms",
    ),
    "xai": (
        "xAI's acceptable use policy does not allow unlawful trading or advice on securities "
        "outside the rules, or high-stakes automated decisions that affect a person's money "
        "rights or well-being. Check it before using Grok with real money.",
        "https://x.ai/legal/acceptable-use-policy",
    ),
    "local": (
        "The model runs on this computer, so nothing is sent away. Read the licence of the model "
        "you downloaded. Small models can give poor or unreadable ideas.",
        "",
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
        blocked: Callable[[], str] = lambda: "",
        apply: Callable[[], None] | None = None,
        local_models: Callable[[str], Awaitable[list[str]]] | None = None,
    ) -> None:
        """``blocked`` says why the model cannot change now; ``apply`` hands a saved choice to the
        running desk."""
        self._blocked, self._apply = blocked, apply
        self._local_models = local_models or _local_models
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
        chosen = desk.get("brain", "gemini") if desk else None
        connected = desk.get("connected") or {}
        return {
            "available": True,
            "providers": [
                {
                    "key": p.key,
                    "label": p.label,
                    "default_model": p.default_model,
                    "key_needed": p.key_needed,
                    "has_key": bool(p.secret) and self._read_secret(p.secret) is not None,
                    "connected": p.key == chosen or p.key in connected,
                    "keys_url": p.keys_url,
                    "blurb": p.blurb,
                    "suggested": p.suggested,
                    "model": desk.get("model", "")
                    if p.key == chosen
                    else (connected.get(p.key) or {}).get("model", ""),
                    "terms": TERMS[p.key][0],
                    "terms_url": TERMS[p.key][1],
                }
                for p in CHOICES.values()
            ],
            "local_urls": LOCAL_URLS,
            "blocked": self._blocked(),
            "current": {
                "enabled": bool(ai.get("enabled")) and bool(desk),
                "provider": chosen,
                "chosen": bool(desk),
                "label": CHOICES[chosen].label if chosen in CHOICES else "",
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
        found = CHOICES.get(provider)
        if found is None:
            raise SetupError("Choose a service from the list.")
        try:
            model = check_model(model or found.default_model)
            base_url = check_base_url(base_url) if provider in NEEDS_ADDRESS else ""
            asked = read_price(price)
            typed = api_key.strip() if found.secret else ""
            if typed:
                check_key(found, typed)
        except ValueError as exc:
            raise SetupError(_sentence(str(exc))) from None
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
            detail, link, link_text = _why(found, exc)
            if using is not None:
                detail = detail.replace(using.reveal(), "[hidden]")
            return {
                "ok": False,
                "detail": redact_secret_patterns(detail)[:300],
                "link": link,
                "link_text": link_text,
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

    def _desk(self) -> dict[str, Any]:
        return dict((self._config().get("ai") or {}).get("hamza") or {})

    def _stored_key(self, provider: Provider, base_url: str) -> Secret | None:
        if not provider.secret:
            return None
        if provider.key in NEEDS_ADDRESS:  # only to the address it was saved for
            saved = _entries(self._desk()).get(provider.key) or {}
            if str(saved.get("base_url", "")).rstrip("/") != base_url:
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
        self._check_free()
        doc = self._config()
        names = [b["name"] for b in _brokers(doc)]
        cleaned = [i.strip() for i in instruments if i.strip()]
        if names:  # before the first broker there is nothing to trade yet: only the brain is kept
            if not cleaned or len(cleaned) > 20 or not all(_instrument(i) for i in cleaned):
                raise SetupError("List up to 20 instruments, written like BINANCE:BTC/USDT.")
            if timeframe not in {t.value for t in Timeframe}:
                raise SetupError("Choose a timeframe from the list.")
            if account not in names:
                raise SetupError("Connect a broker first, then choose its account here.")
        provider = CHOICES[p.provider]
        desk = (doc.get("ai") or {}).get("hamza") or {}
        if names and desk.get("live") is True and desk.get("account") != account:
            raise SetupError(
                "Real-money trading is set up for another account. Change it in config.yaml."
            )
        orphaned = (  # an old key saved for another address must not start going to this one
            p.provider in NEEDS_ADDRESS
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
        entry: dict[str, Any] = {"model": p.model}
        if p.base_url:
            entry["base_url"] = p.base_url
        if p.price is not None:
            entry["price_per_million"] = {
                "input": str(p.price.input),
                "output": str(p.price.output),
            }
        desk = _chosen(dict((doc.get("ai") or {}).get("hamza") or {}), p.provider, entry)
        ai = dict(doc.get("ai") or {})
        ai["hamza"] = desk
        if names:
            desk.update(instruments=cleaned, account=account, timeframe=timeframe)
            ai["enabled"] = True
        doc["ai"] = ai
        self._write_config(doc)
        self._record(p.provider, p.model, user)
        del self._pending[pending]
        return self._saved(bool(names) or bool(ai.get("enabled")))

    # ------------------------------------------------------------------ back to a connected one
    def use(self, *, user: str, provider: str) -> dict[str, Any]:
        """Switch to a service connected before.  Nothing is typed again."""
        self._check_free()
        doc = self._config()
        desk = dict((doc.get("ai") or {}).get("hamza") or {})
        entry = _entries(desk).get(provider)
        found = CHOICES.get(provider)
        if found is None or entry is None:
            raise SetupError("Connect that service first.")
        if found.key_needed and self._read_secret(found.secret) is None:
            raise SetupError("Its key is no longer saved. Connect it again.")
        desk = _chosen(desk, provider, entry)
        ai = {**(doc.get("ai") or {}), "hamza": desk}
        brokers = _brokers(doc)
        if brokers and not (ai.get("enabled") and desk.get("account")):
            # chosen before the first broker was connected: it starts on that account now
            desk.setdefault("account", brokers[0]["name"])
            if not desk.get("instruments"):
                desk["instruments"] = next(
                    (b.get("instruments") or [] for b in brokers if b["name"] == desk["account"]),
                    [],
                )
            if not desk["instruments"]:
                raise SetupError("Say what it trades: connect it again and list the instruments.")
            ai["enabled"] = True
        doc["ai"] = ai
        self._write_config(doc)
        self._record(provider, entry["model"], user)
        return self._saved(bool(brokers) or bool(ai.get("enabled")))

    def remember(self, provider: str) -> None:
        """Keep a choice made on the desk for the next start.  The desk already has it."""
        doc = self._config()
        desk = dict((doc.get("ai") or {}).get("hamza") or {})
        entry = _entries(desk).get(provider)
        if entry is None and provider in CHOICES and CHOICES[provider].default_model:
            entry = {"model": CHOICES[provider].default_model}
        if not desk or entry is None:
            return
        doc["ai"] = {**(doc.get("ai") or {}), "hamza": _chosen(desk, provider, entry)}
        self._write_config(doc)

    async def local_models(self) -> list[dict[str, Any]]:
        """The models that Ollama or LM Studio on this computer offer.  Only these two fixed
        addresses are asked."""
        found = []
        for name, url in LOCAL_URLS.items():
            models = await self._local_models(url)
            if models:
                found.append({"name": name, "base_url": url, "models": models})
        return found

    def _saved(self, has_broker: bool) -> dict[str, Any]:
        """What the screen is told.  Without a broker there is no desk to hand the choice to."""
        if not has_broker:
            return {"saved": True, "restart_needed": False, "needs_broker": True}
        return {"saved": True, "restart_needed": not self._hand_over()}

    def _check_free(self) -> None:
        why = self._blocked()
        if why:
            raise SetupError(_sentence(why))

    def _hand_over(self) -> bool:
        """Give the saved choice to the running desk.  ``False``: it waits for a restart."""
        if self._apply is None:
            return False
        try:
            self._apply()
        except Exception:  # it is saved, so a restart picks it up
            _LOG.warning("the new model could not be applied while running", exc_info=True)
            return False
        return True

    def _record(self, provider: str, model: str, user: str) -> None:
        if self.journal is None:
            return
        self.journal.append(
            NewEvent(
                event_type=EventType.CONFIG_CHANGE,
                payload={"ai_model_saved": {"provider": provider, "model": model, "by": user}},
            )
        )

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


def _brokers(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [b for b in doc.get("brokers") or [] if isinstance(b, dict) and b.get("name")]


def _instrument(text: str) -> bool:
    return len(text) <= 64 and ":" in text and all(c.isalnum() or c in ":-._/" for c in text)


def _entries(desk: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Every service connected so far, the one in use included."""
    found = {k: dict(v) for k, v in (desk.get("connected") or {}).items()}
    if not desk:
        return found
    name = desk.get("brain", "gemini")
    entry = {k: desk[k] for k in _PER_SERVICE if k in desk}
    default = CHOICES[name].default_model if name in CHOICES else ""
    if entry.get("model") or default:
        found[name] = {"model": default, **entry}
    return found


def _chosen(desk: dict[str, Any], provider: str, entry: dict[str, Any]) -> dict[str, Any]:
    """``ai.hamza`` with ``provider`` in use, keeping what was entered for every other one."""
    connected = _entries(desk)
    connected[provider] = dict(entry)
    for name in _PER_SERVICE:
        desk.pop(name, None)
    desk.update(brain=provider, **entry)
    desk["connected"] = connected
    return desk


def _sentence(text: str) -> str:
    return text[0].upper() + text[1:] + "."


def _why(provider: Provider, exc: Exception) -> tuple[str, str, str]:
    """A failed test in plain words, with the page where the person can put it right."""
    name = provider.label
    kind = getattr(exc, "kind", "")
    if provider.key == "claude_code":
        return str(exc) or "Claude Code did not answer.", provider.keys_url, "About Claude Code"
    if kind == "billing":
        return (
            f"Your key is read, but your {name} account has no credit, so it cannot answer. Add "
            "credit, then test again. API credit is separate from a chat subscription.",
            provider.billing_url,
            f"Add credit at {name}",
        )
    if kind == "key":
        return (
            f"{name} refused this key. Copy the whole key again, or make a new one.",
            provider.keys_url,
            "Get a key",
        )
    if kind == "limit":
        return (
            f"{name} says a request limit is used up. Wait a while, or check your plan.",
            provider.billing_url,
            "Check your plan",
        )
    if kind == "model":
        return f"{name} does not know that model name. Check how the service writes it.", "", ""
    if kind == "offline" or isinstance(exc, TimeoutError):
        if provider.key == "local":
            return "Nothing answered. Start Ollama or LM Studio, then test again.", "", ""
        return f"{name} could not be reached. Check your internet connection.", "", ""
    return str(exc) or "There was no answer in time.", "", ""


async def _local_models(base_url: str) -> list[str]:
    try:
        async with httpx.AsyncClient() as http:
            res = await http.get(f"{base_url}/models", timeout=2.0)
        return [str(m["id"]) for m in res.json()["data"]][:100] if res.status_code == 200 else []
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return []  # not running


def _client_for(provider: str, key: Secret | None, base_url: str) -> LlmClient:
    if provider == "claude_code":
        return ClaudeCliClient(SystemClock(), program=shutil.which("claude") or "claude")
    reveal: Any = key.reveal if key is not None else None
    if provider == "gemini":
        return GeminiClient(reveal)
    if provider == "claude":
        return AnthropicClient(reveal)
    if provider == "openrouter":
        return OpenRouterClient(reveal)
    url = base_url or (XAI_URL if provider == "xai" else OPENAI_URL)
    return CompatibleClient(reveal, base_url=url, label=PROVIDERS[provider].label)

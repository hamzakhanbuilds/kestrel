"""The AI services a person can bring their own key for, and what each needs.

One list shared by the desk's rules, its wiring and the set-up screen.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from bot.ai.config import ModelPrice

__all__ = ["PROVIDERS", "UNKNOWN_PRICE", "Provider", "check_base_url", "check_model", "read_price"]


@dataclass(frozen=True)
class Provider:
    key: str
    label: str
    secret: str
    default_model: str  # empty: the person names the model
    every_minutes: int
    key_needed: bool = True


PROVIDERS: dict[str, Provider] = {
    p.key: p
    for p in (
        # Gemini's free tier allows about 500 Flash-Lite requests a day (not published by Google);
        # every 10 minutes uses 144.
        Provider("gemini", "Google Gemini", "gemini_api_key", "gemini-3.5-flash-lite", 10),
        Provider("claude", "Anthropic Claude", "anthropic_api_key", "claude-opus-5-6", 30),
        Provider("openai", "OpenAI", "openai_api_key", "", 30),
        Provider("openrouter", "OpenRouter", "openrouter_api_key", "", 30),
        Provider("custom", "Other OpenAI-compatible", "custom_ai_api_key", "", 30, False),
    )
}

# US dollars per million tokens, assumed when the person gives no price: on the high side, so the
# daily cap and the survival budget stop early rather than late.
UNKNOWN_PRICE = ModelPrice(input=Decimal(5), output=Decimal(25))

_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\-]{0,99}")


def check_model(model: str) -> str:
    """A model name is put into a web address for some services, so its shape is checked."""
    model = model.strip()
    if not _MODEL.fullmatch(model) or ".." in model:
        raise ValueError("write the model name as the service writes it, without spaces")
    return model


def check_base_url(url: str) -> str:
    """``https`` anywhere, or plain ``http`` to this computer or the home network only: the key and
    the prompts must not cross the internet unprotected."""
    url = url.strip().rstrip("/")
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme not in ("https", "http") or not host or parts.username or parts.password:
        raise ValueError("the address must look like https://host/v1, with no user name in it")
    if parts.query or parts.fragment:
        raise ValueError("the address must not contain ? or #")
    if parts.scheme == "http" and host != "localhost":
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is None or not (address.is_loopback or address.is_private):
            raise ValueError("use https:// for a service that is not on your own network")
    return url


def read_price(given: object) -> ModelPrice | None:
    """``{input: .., output: ..}`` in US dollars per million tokens, or ``None`` if not given."""
    if given is None or given == {}:
        return None
    try:
        found = dict(given)  # type: ignore[call-overload]
        values = [Decimal(str(found[name])) for name in ("input", "output")]
        if not all(v.is_finite() and v >= 0 for v in values):
            raise ValueError
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise ValueError("a price needs input and output, each 0 or more") from None
    return ModelPrice(input=values[0], output=values[1])

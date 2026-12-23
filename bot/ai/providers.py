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

__all__ = [
    "CHOICES",
    "LOCAL_URLS",
    "NEEDS_ADDRESS",
    "PROVIDERS",
    "UNKNOWN_PRICE",
    "XAI_URL",
    "Provider",
    "check_base_url",
    "check_key",
    "check_model",
    "read_price",
]


@dataclass(frozen=True)
class Provider:
    key: str
    label: str
    secret: str
    default_model: str  # empty: the person names the model
    every_minutes: int
    key_needed: bool = True
    prefixes: tuple[str, ...] = ()  # how this service's keys start; empty: any
    keys_url: str = ""  # where a person gets a key
    billing_url: str = ""  # where a person adds credit
    blurb: str = ""  # one plain line for the person choosing
    suggested: str = ""  # a model the screen fills in; the person can change it


PROVIDERS: dict[str, Provider] = {
    p.key: p
    for p in (
        # Gemini's free tier allows about 500 Flash-Lite requests a day (not published by Google);
        # every 10 minutes uses 144.
        Provider(
            "gemini",
            "Google Gemini",
            "gemini_api_key",
            "gemini-3.5-flash-lite",
            10,
            prefixes=("AIza", "AQ."),
            blurb="Google's model. Has a free tier.",
            suggested="gemini-3.5-flash-lite",
            keys_url="https://aistudio.google.com/apikey",
            billing_url="https://aistudio.google.com/billing",
        ),
        Provider(
            "claude",
            "Anthropic Claude",
            "anthropic_api_key",
            "claude-opus-5-6",
            30,
            prefixes=("sk-ant-",),
            blurb="Claude with an API key. Paid by use.",
            suggested="claude-opus-5-6",
            keys_url="https://platform.claude.com/settings/keys",
            billing_url="https://platform.claude.com/settings/billing",
        ),
        Provider(
            "openai",
            "OpenAI",
            "openai_api_key",
            "",
            30,
            prefixes=("sk-",),
            blurb="The maker of ChatGPT, with an API key. Paid by use.",
            suggested="gpt-6-luna",
            keys_url="https://platform.openai.com/api-keys",
            billing_url="https://platform.openai.com/settings/organization/billing",
        ),
        Provider(
            "xai",
            "Grok",
            "xai_api_key",
            "",
            30,
            prefixes=("xai-",),
            blurb="xAI's model, with an API key. Paid by use.",
            suggested="grok-4.7",
            keys_url="https://console.x.ai",
            billing_url="https://console.x.ai",
        ),
        Provider(
            "openrouter",
            "OpenRouter",
            "openrouter_api_key",
            "",
            30,
            prefixes=("sk-or-",),
            blurb="One key for many models, open-weight ones included. Some are free.",
            suggested="openrouter/free",
            keys_url="https://openrouter.ai/settings/keys",
            billing_url="https://openrouter.ai/settings/credits",
        ),
        Provider(
            "local",
            "Model on this computer",
            "local_ai_api_key",
            "",
            30,
            False,
            blurb="Open-weight, in Ollama or LM Studio. Free and private.",
        ),
        Provider(
            "custom",
            "Another service",
            "custom_ai_api_key",
            "",
            30,
            False,
            blurb="Any service that works like OpenAI's. You give its address.",
        ),
    )
}

# Claude through the Claude Code already installed and signed in here.  No key, so it is not in
# PROVIDERS, but a person picks it the same way.
CLAUDE_CODE = Provider(
    "claude_code",
    "Claude Code",
    "",
    "claude-opus-5-6",
    30,
    False,
    keys_url="https://claude.com/claude-code",
    blurb="Your own Claude plan, through Claude Code installed and signed in on this computer.",
    suggested="claude-opus-5-6",
)
CHOICES: dict[str, Provider] = {**PROVIDERS, CLAUDE_CODE.key: CLAUDE_CODE}

XAI_URL = "https://api.x.ai/v1"
# where Ollama and LM Studio listen on this computer
LOCAL_URLS = {"Ollama": "http://localhost:11434/v1", "LM Studio": "http://localhost:1234/v1"}
NEEDS_ADDRESS = ("custom", "local")


def check_key(provider: Provider, key: str) -> None:
    """Catch what is clearly not this service's key before it is sent anywhere or saved."""
    if any(c.isspace() for c in key):
        raise ValueError(
            "that is not a key: it has spaces or line breaks, like a copied command. Copy only "
            "the key"
        )
    if len(key) > 4096 or (provider.prefixes and len(key) < 20):
        raise ValueError("that is too long or too short to be a key. Copy it again")
    # the longest start wins: an OpenRouter or Claude key also begins like an OpenAI one
    found = max(
        ((len(x), p) for p in PROVIDERS.values() for x in p.prefixes if key.startswith(x)),
        key=lambda match: match[0],
        default=None,
    )
    mine = any(key.startswith(x) for x in provider.prefixes)
    if found is not None and found[1].key != provider.key and provider.prefixes:
        raise ValueError(f"that looks like a key for {found[1].label}, not {provider.label}")
    if provider.prefixes and not mine:
        starts = " or ".join(provider.prefixes)
        raise ValueError(f"a {provider.label} key starts with {starts}. This one does not")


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

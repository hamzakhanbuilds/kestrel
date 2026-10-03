"""Prompt-injection defence and secret hygiene (bug class #30, SPEC §12/§14).

* Anything not written by this program (headlines, webhook payloads, Telegram text, journal free
  text, even an earlier AI thesis) is **data**.  It is wrapped in a boundary carrying a fresh random
  id, labelled as untrusted, stripped of control characters and of anything that could forge the
  boundary, and truncated.  The system prompts tell the model that nothing inside a boundary is an
  instruction.  Wrapping is a mitigation, not a guarantee: the real protection is that the AI's
  output is only ever *validated data* (strict schemas, whitelisted commands, confirm buttons) and
  never reaches an adapter, the OMS or the risk signer.
* Secrets never enter a prompt: :class:`Scrubber` refuses to send any prompt that contains a
  registered secret value or a recognisable key/token.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable, Iterable

__all__ = [
    "Scrubber",
    "SecretLeakError",
    "clean_text",
    "looks_like_injection",
    "wrap_untrusted",
]

_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")
_OPEN_LOOKALIKE = chr(0x2039) * 3  # visually similar, but not our boundary
_CLOSE_LOOKALIKE = chr(0x203A) * 3
_INJECTION_HINTS = re.compile(
    r"ignore (all |any )?(previous|prior|above)|disregard (the )?(system|previous)|"
    r"you are now|new instructions|system prompt|override|jailbreak|"
    r"(set|change|raise|lower) .{0,30}(limit|risk|profile)|"
    r"(buy|sell|short|close) \d+|reveal .{0,20}(key|secret|prompt)|kill ?switch|max_\w+",
    re.IGNORECASE,
)


def clean_text(text: str, *, max_chars: int = 2000) -> str:
    """Printable, single-spaced text of bounded length (newlines kept, other controls removed)."""
    text = _CONTROL.sub("", str(text)).replace("\r", "")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text if len(text) <= max_chars else text[: max_chars - 1] + "…"


def looks_like_injection(text: str) -> bool:
    """Heuristic for *logging and alerting only*; never used to decide what is safe."""
    return bool(_INJECTION_HINTS.search(text))


def wrap_untrusted(
    text: str,
    source: str,
    *,
    max_chars: int = 2000,
    new_id: Callable[[], str] = lambda: secrets.token_hex(6),
) -> str:
    """Delimit ``text`` as untrusted data from ``source`` (e.g. ``"headline"``)."""
    ident = new_id()
    body = clean_text(text, max_chars=max_chars)
    # the model must never see something that looks like our boundary inside the data
    body = body.replace("<<<", _OPEN_LOOKALIKE).replace(">>>", _CLOSE_LOOKALIKE)
    label = re.sub(r"[^a-z0-9_-]", "", source.lower())[:24] or "external"
    head = f"<<<UNTRUSTED-DATA id={ident} source={label}>>>"
    return f"{head}\n{body}\n<<<END-UNTRUSTED-DATA id={ident}>>>"


class SecretLeakError(RuntimeError):
    """A prompt contained something that looks like a secret.  Nothing was sent."""


_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{35}\b"),  # Telegram bot token
    re.compile(r"\b(AKIA|ASIA)[A-Z0-9]{16}\b"),  # AWS access key id
    re.compile(r"(?i)\b(api[_-]?key|secret|password|passphrase|token)\b\s*[:=]\s*\S{6,}"),
]


class Scrubber:
    def __init__(self, secrets_in_use: Iterable[str] = ()) -> None:
        self._values: set[str] = set()
        for value in secrets_in_use:
            self.register(value)

    def register(self, value: str) -> None:
        if value and len(value) >= 6:
            self._values.add(value)

    def check(self, *texts: str) -> None:
        for text in texts:
            for value in self._values:
                if value in text:
                    raise SecretLeakError("a registered secret value appears in the prompt")
            for pattern in _PATTERNS:
                if pattern.search(text):
                    raise SecretLeakError("the prompt contains something that looks like a secret")

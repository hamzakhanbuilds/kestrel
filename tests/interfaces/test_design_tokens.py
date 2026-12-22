"""Design tokens (Task 8, DESIGN.md): colours live only in tokens.css, both themes meet WCAG AA, and the two dark blocks agree."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "bot" / "interfaces" / "static"
TOKENS = (STATIC / "tokens.css").read_text(encoding="utf-8")
COLOUR = re.compile(r"#[0-9A-Fa-f]{3,8}\b|\brgba?\(|\bhsla?\(")

# (foreground, background, minimum ratio). 4.5 is WCAG AA for body text; every pair here carries text.
PAIRS = [
    ("--c-text", "--c-bg", 4.5),
    ("--c-text", "--c-surface", 4.5),
    ("--c-text", "--c-surface-2", 4.5),
    ("--c-muted", "--c-bg", 4.5),
    ("--c-muted", "--c-surface", 4.5),
    ("--c-muted", "--c-surface-2", 4.5),
    ("--c-accent-text", "--c-bg", 4.5),
    ("--c-accent-text", "--c-surface", 4.5),
    ("--c-on-accent", "--c-accent", 4.5),
    ("--c-on-ink", "--c-ink", 4.5),
    ("--c-on-ink", "--c-ink-2", 4.5),
    ("--c-on-ink-muted", "--c-ink", 4.5),
    ("--c-on-ink-muted", "--c-ink-2", 4.5),
    ("--c-on-paper", "--c-paper", 4.5),
    ("--c-on-live", "--c-live", 4.5),
    ("--c-live-text", "--c-bg", 4.5),
    ("--c-live-text", "--c-surface", 4.5),
    ("--c-ok", "--c-surface", 4.5),
    ("--c-warn", "--c-surface", 4.5),
    ("--c-on-freeze", "--c-freeze", 4.5),
    ("--c-freeze", "--c-ink", 4.5),  # the Kill shortcut on the phone bar
]


def _block(selector_pattern: str) -> dict[str, str]:
    match = re.search(selector_pattern + r"\s*\{(.*?)\n\s*\}", TOKENS, re.S | re.M)
    assert match, selector_pattern
    return dict(re.findall(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", match.group(1)))


LIGHT = _block(r"^:root")
DARK_SYSTEM = _block(r':root:not\(\[data-theme="light"\]\)')
DARK_CHOSEN = _block(r':root\[data-theme="dark"\]')
DESK = _block(r"^:root\[data-desk\]")
THEMES = {
    "light": LIGHT,
    "dark": {**LIGHT, **DARK_CHOSEN},
    "desk": {**LIGHT, **DARK_CHOSEN, **DESK},
}


def _luminance(hex_colour: str) -> float:
    value = hex_colour.strip().lstrip("#")
    channels = [int(value[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _ratio(a: str, b: str) -> float:
    la, lb = _luminance(a), _luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


@pytest.mark.parametrize("theme", sorted(THEMES))
@pytest.mark.parametrize(("fg", "bg", "minimum"), PAIRS)
def test_every_text_pair_meets_wcag_aa(theme: str, fg: str, bg: str, minimum: float) -> None:
    tokens = THEMES[theme]
    ratio = _ratio(tokens[fg], tokens[bg])
    assert ratio >= minimum, f"{theme}: {fg} on {bg} is {ratio:.2f}:1, needs {minimum}:1"


def test_the_system_dark_theme_and_the_chosen_dark_theme_are_the_same() -> None:
    assert DARK_SYSTEM == DARK_CHOSEN


def test_dark_is_designed_not_just_the_light_values() -> None:
    changed = [k for k in DARK_CHOSEN if DARK_CHOSEN[k] != LIGHT.get(k)]
    assert {
        "--c-bg",
        "--c-surface",
        "--c-text",
        "--c-muted",
        "--c-accent-text",
        "--c-live-text",
    } <= set(changed)


@pytest.mark.parametrize(
    "name",
    [
        "style.css",
        "components.css",
        "design.css",
        "app.js",
        "components.js",
        "design.js",
        "shell.js",
        "shell.css",
        "accounts.css",
        "easy.js",
        "learn.js",
        "safety.js",
        "connect.js",
        "ask.js",
        "gate.js",
        "moments.js",
        "i18n.js",
        "accounts.js",
        "index.html",
        "offline.html",
        "design.html",
    ],
)
def test_no_colour_outside_the_token_file(name: str) -> None:
    text = (STATIC / name).read_text(encoding="utf-8")
    # the browser-chrome colour can't be a CSS variable; it must equal the ink token
    text = text.replace(f'<meta name="theme-color" content="{LIGHT["--c-ink"]}">', "")
    found = COLOUR.findall(text)
    assert not found, f"{name} hard-codes colours {found}; use a token from tokens.css"


def test_every_token_a_stylesheet_uses_is_defined() -> None:
    used: set[str] = set()
    for name in (
        "style.css",
        "components.css",
        "design.css",
        "shell.css",
        "accounts.css",
        "accounts.js",
        "components.js",
        "design.js",
        "shell.js",
        "easy.js",
        "ask.js",
        "learn.js",
        "safety.js",
        "connect.js",
    ):
        used |= set(re.findall(r"var\((--[a-z0-9-]+)", (STATIC / name).read_text(encoding="utf-8")))
    assert used - set(LIGHT) == set()


def test_reduced_motion_zeroes_every_duration() -> None:
    block = re.search(r"prefers-reduced-motion: reduce\)\s*\{\s*:root\s*\{([^}]*)\}", TOKENS)
    assert block
    durations = {k for k in LIGHT if k.startswith("--m-")}
    zeroed = set(re.findall(r"(--m-[a-z]+)\s*:\s*0ms", block.group(1)))
    assert durations == zeroed

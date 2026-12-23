"""Optional dependency sets (``pyproject.toml``): the message shown when one is not installed."""

from __future__ import annotations

__all__ = ["missing_extra"]


def missing_extra(extra: str, what: str) -> str:
    return f"{what} is not installed. Run `uv sync --extra {extra}` (or `--extra all`) and restart."

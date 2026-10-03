"""Template for a new broker adapter.  Copy this package to ``bot/brokers/<yourbroker>/`` and follow
``docs/adapter-sdk.md``.  Nothing here is imported by the application."""

from bot.brokers._template.adapter import TemplateAdapter

__all__ = ["TemplateAdapter"]

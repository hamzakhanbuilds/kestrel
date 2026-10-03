"""Assembly: one :class:`AiService` with every AI feature wired to a shared gateway."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bot.ai.budget import JournalUsageStore, MemoryUsageStore, TokenBudget, UsageStore
from bot.ai.client import AnthropicClient, LlmClient
from bot.ai.commands import CommandExecutor, NaturalLanguageControl
from bot.ai.config import AiConfig
from bot.ai.gateway import AiGateway
from bot.ai.headlines import HeadlineTagger
from bot.ai.lessons import LessonStore
from bot.ai.reflection import ReflectionWriter
from bot.ai.research import ResearchAssistant
from bot.ai.reviewer import JournalVerdictSink, TradeReviewer, VerdictSink
from bot.ai.safety import Scrubber
from bot.core.clock import Clock

__all__ = ["AiService", "build_ai_service"]


@dataclass
class AiService:
    gateway: AiGateway
    lessons: LessonStore
    reviewer: TradeReviewer
    reflection: ReflectionWriter
    research: ResearchAssistant
    headlines: HeadlineTagger
    control: NaturalLanguageControl


def build_ai_service(
    config: AiConfig,
    *,
    executor: CommandExecutor,
    clock: Clock,
    api_key: Callable[[], str] | None = None,
    client: LlmClient | None = None,
    journal: Any = None,
    usage_store: UsageStore | None = None,
    lessons_path: Path | str = ":memory:",
    secrets_in_use: Iterable[str] = (),
    verdict_sink: VerdictSink | None = None,
) -> AiService:
    """``api_key`` is a callable (the caller reads the key from the keychain); the AI package never
    does.  Pass ``client`` to inject a fake in tests."""
    if client is None:
        if api_key is None:
            raise ValueError("an api_key callable or a client is required")
        client = AnthropicClient(api_key)
    store = usage_store or (
        JournalUsageStore(journal) if journal is not None else MemoryUsageStore()
    )
    scrubber = Scrubber(secrets_in_use)
    gateway = AiGateway(client, config, TokenBudget(config, store), scrubber, clock)
    lessons = LessonStore(lessons_path)
    sink = verdict_sink or (JournalVerdictSink(journal) if journal is not None else None)
    return AiService(
        gateway=gateway,
        lessons=lessons,
        reviewer=TradeReviewer(gateway, lessons, sink),
        reflection=ReflectionWriter(gateway, lessons),
        research=ResearchAssistant(gateway),
        headlines=HeadlineTagger(gateway),
        control=NaturalLanguageControl(gateway, executor),
    )

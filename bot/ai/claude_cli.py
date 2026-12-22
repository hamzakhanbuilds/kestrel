"""The owner's installed Claude Code as an :class:`~bot.ai.client.LlmClient`, for the Hamza desk.

It runs ``claude -p`` with the sign-in already on the machine.  The bot never reads, copies or
passes on that login: the program finds it itself.  Every run has no tools, no MCP servers, no
customisations and an empty temporary folder, and gets none of the bot's environment, so it can
only answer.  An API key in the environment is left out too, so a run cannot be billed to one.

Docs read 2026-12-22 (code.claude.com/docs/en/headless and the Agent SDK's message types):
``--output-format stream-json`` gives ``rate_limit_event`` messages (``allowed``,
``allowed_warning``, ``rejected``) before the ``result``; ``--bare`` must not be used, because it
ignores the sign-in.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any

from bot.ai.client import (
    BatchItem,
    BatchOutcome,
    BatchStatus,
    LlmError,
    LlmRequest,
    LlmResponse,
    LlmTimeout,
    Usage,
)
from bot.ai.gemini import LlmQuota
from bot.core.clock import Clock

__all__ = ["ClaudeCliClient"]

# what the program needs to start and to find its own sign-in; nothing else is passed on
_ENV = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "CLAUDE_CONFIG_DIR")
_FLAGS = (
    "-p",
    "--output-format=stream-json",
    "--verbose",
    "--tools=",  # no built-in tools at all
    "--strict-mcp-config",
    "--safe-mode",
    "--setting-sources=",
    "--disable-slash-commands",
    "--no-session-persistence",
)


class ClaudeCliClient:
    def __init__(self, clock: Clock, *, program: str = "claude", daily_limit: int = 100) -> None:
        """``daily_limit`` keeps the desk from using up the plan the owner also works with."""
        self.clock, self.program, self.daily_limit = clock, program, daily_limit
        self._day: date | None = None
        self.used = 0
        self.warning = ""  # the latest thing to tell the owner about the plan's limits
        self._blocked_until: datetime | None = None

    async def complete(self, request: LlmRequest, *, timeout: float | None = None) -> LlmResponse:
        now = self.clock.now()
        if now.date() != self._day:
            self._day, self.used = now.date(), 0
        if self._blocked_until is not None and now < self._blocked_until:
            raise LlmQuota("Claude Code's plan limit is used up", retryable=True)
        if self.used >= self.daily_limit:
            self.warning = f"The desk has used its {self.daily_limit} Claude Code requests today."
            raise LlmQuota(self.warning, retryable=True)
        self.used += 1
        lines = await self._run(request, timeout)
        return self._read(lines, request.model)

    async def _run(self, request: LlmRequest, timeout: float | None) -> list[dict[str, Any]]:
        env = {k: os.environ[k] for k in _ENV if k in os.environ}
        with tempfile.TemporaryDirectory() as folder:
            try:
                process = await asyncio.create_subprocess_exec(
                    self.program,
                    *_FLAGS,
                    f"--model={request.model}",
                    f"--system-prompt={request.system}",
                    cwd=folder,
                    env=env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
            except OSError as exc:
                raise LlmError("Claude Code is not installed or cannot be started") from exc
            try:
                out, _ = await asyncio.wait_for(
                    process.communicate(request.user.encode()), timeout=timeout
                )
            except TimeoutError as exc:
                raise LlmTimeout("Claude Code did not answer in time", retryable=True) from exc
            finally:
                if process.returncode is None:  # also when the caller gave up waiting
                    process.kill()
                    await process.wait()
        lines = []
        for raw in out.decode("utf-8", "replace").splitlines():
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if isinstance(line, dict):
                lines.append(line)
        return lines

    def _read(self, lines: list[dict[str, Any]], model: str) -> LlmResponse:
        rejected = False
        for line in lines:
            started = line.get("type") == "system" and line.get("subtype") == "init"
            if started and (line.get("tools") or line.get("mcp_servers")):
                raise LlmError("Claude Code started with tools, so its answer is not used")
            if line.get("type") == "rate_limit_event":
                rejected = self._limit(line.get("rate_limit_info") or {}) or rejected
        result = next((x for x in reversed(lines) if x.get("type") == "result"), None)
        if result is None or result.get("is_error") or not isinstance(result.get("result"), str):
            said = str((result or {}).get("result") or "").lower()
            if rejected or "limit" in said:
                raise LlmQuota("Claude Code's plan limit is used up", retryable=True)
            if "log in" in said or "login" in said:
                raise LlmError("Claude Code is not signed in: run `claude` once and sign in")
            raise LlmError("Claude Code did not give an answer")
        usage = result.get("usage") or {}
        return LlmResponse(
            result["result"],
            model,
            Usage(
                input_tokens=int(usage.get("input_tokens") or 0),
                output_tokens=int(usage.get("output_tokens") or 0),
                cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
                cache_write_tokens=int(usage.get("cache_creation_input_tokens") or 0),
            ),
            "end_turn",
        )

    def _limit(self, info: dict[str, Any]) -> bool:
        """Note what the plan says about its limits; ``True`` if this request was refused."""
        status = info.get("status")
        resets = info.get("resetsAt")
        until = datetime.fromtimestamp(resets, UTC) if isinstance(resets, int | float) else None
        if status == "rejected":
            self._blocked_until = until
            self.warning = "Claude Code's plan limit is used up." + _resets(until, self.clock.now())
            return True
        if status == "allowed_warning":
            used = info.get("utilization")
            share = f" ({round(used * 100)}% used)" if isinstance(used, int | float) else ""
            self.warning = (
                f"Claude Code is close to your plan's limit{share}. Your own use of Claude "
                "counts against the same limit." + _resets(until, self.clock.now())
            )
        elif status == "allowed":
            self.warning, self._blocked_until = "", None
        return False

    async def submit_batch(self, items: Sequence[BatchItem]) -> str:
        raise LlmError("batches are not used with Claude Code")

    async def batch_status(self, batch_id: str) -> BatchStatus:
        raise LlmError("batches are not used with Claude Code")

    async def batch_results(self, batch_id: str) -> list[BatchOutcome]:
        raise LlmError("batches are not used with Claude Code")


def _resets(until: datetime | None, now: datetime) -> str:
    if until is None or until <= now:
        return ""
    hours, minutes = divmod(int((until - now).total_seconds() // 60), 60)
    return f" It resets in {hours} h {minutes} min."

"""Claude Code as the desk's brain, against a stand-in program.  The real one is never run."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bot.ai.claude_cli import ClaudeCliClient
from bot.ai.client import LlmError, LlmRequest, LlmTimeout
from bot.ai.gemini import LlmQuota
from bot.core.clock import FixedClock

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
REQUEST = LlmRequest("claude-opus-5-6", "the rules", "the market", 100)
INIT = {"type": "system", "subtype": "init", "tools": [], "mcp_servers": []}
OK = {
    "type": "result",
    "is_error": False,
    "result": '{"action": "pass", "reason": "quiet"}',
    "usage": {"input_tokens": 10, "output_tokens": 5},
}


pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the stand-in program is a Unix script"
)


def program(tmp_path: Path, *lines: object, wait: int = 0) -> str:
    """A stand-in that writes down what it was given and prints ``lines``."""
    seen = tmp_path / "seen.json"
    out = "\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines)
    path = tmp_path / "claude"
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        f"json.dump({{'argv': sys.argv[1:], 'env': sorted(os.environ), 'cwd': os.listdir('.'),"
        f" 'stdin': sys.stdin.read()}}, open({str(seen)!r}, 'w'))\n"
        f"time.sleep({wait})\n"
        f"print({out!r})\n",
        encoding="utf-8",
    )
    path.chmod(0o700)
    return str(path)


def client(path: str, **kwargs: int) -> ClaudeCliClient:
    return ClaudeCliClient(FixedClock(NOW), program=path, **kwargs)


async def test_it_runs_with_no_tools_an_empty_folder_and_none_of_the_bots_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-to-be-passed-on")
    monkeypatch.setenv("BOT_SECRET", "nor-this")
    out = await client(program(tmp_path, "noise", INIT, OK)).complete(REQUEST, timeout=20)
    assert out.text.startswith('{"action": "pass"') and out.usage.total == 15
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert "--tools=" in seen["argv"] and "--safe-mode" in seen["argv"]
    assert "--bare" not in seen["argv"]
    assert seen["cwd"] == [] and seen["stdin"] == "the market"
    assert "ANTHROPIC_API_KEY" not in seen["env"] and "BOT_SECRET" not in seen["env"]


async def test_an_answer_from_a_run_that_had_tools_is_thrown_away(tmp_path: Path) -> None:
    started = {**INIT, "tools": ["Bash"]}
    with pytest.raises(LlmError, match="tools"):
        await client(program(tmp_path, started, OK)).complete(REQUEST, timeout=20)


@pytest.mark.parametrize(
    ("said", "why"),
    [("Not logged in · Please run /login", "not signed in"), ("boom", "did not give an answer")],
)
async def test_failures_are_named(tmp_path: Path, said: str, why: str) -> None:
    failed = {"type": "result", "is_error": True, "result": said}
    with pytest.raises(LlmError, match=why):
        await client(program(tmp_path, INIT, failed)).complete(REQUEST, timeout=20)


async def test_a_refused_request_is_a_quota_and_it_waits_for_the_reset(tmp_path: Path) -> None:
    resets = int((NOW + timedelta(hours=2, minutes=5)).timestamp())
    refused = {
        "type": "rate_limit_event",
        "rate_limit_info": {"status": "rejected", "resetsAt": resets},
    }
    cli = client(program(tmp_path, INIT, refused, {"type": "result", "is_error": True}))
    with pytest.raises(LlmQuota):
        await cli.complete(REQUEST, timeout=20)
    assert "resets in 2 h 5 min" in cli.warning
    (tmp_path / "seen.json").unlink()
    with pytest.raises(LlmQuota):
        await cli.complete(REQUEST, timeout=20)
    assert not (tmp_path / "seen.json").exists()  # it did not knock again


async def test_it_warns_near_the_limit_and_stops_at_the_desks_own_daily_cap(
    tmp_path: Path,
) -> None:
    near = {
        "type": "rate_limit_event",
        "rate_limit_info": {"status": "allowed_warning", "utilization": 0.85},
    }
    cli = client(program(tmp_path, INIT, near, OK), daily_limit=1)
    await cli.complete(REQUEST, timeout=20)
    assert "85% used" in cli.warning
    with pytest.raises(LlmQuota, match="1 Claude Code requests"):
        await cli.complete(REQUEST, timeout=20)


async def test_a_missing_or_slow_program_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(LlmError, match="not installed"):
        await client(str(tmp_path / "nothing")).complete(REQUEST, timeout=5)
    with pytest.raises(LlmTimeout):
        await client(program(tmp_path, OK, wait=30)).complete(REQUEST, timeout=0.5)
    for call in (
        client("x").submit_batch([]),
        client("x").batch_status("b"),
        client("x").batch_results("b"),
    ):
        with pytest.raises(LlmError, match="batches"):
            await call

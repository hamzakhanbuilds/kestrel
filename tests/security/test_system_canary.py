"""Canary secrets through the whole running bot: they must not appear in logs, files, messages, exports, reports or prompts."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from bot.core.logging import get_logger
from bot.core.secrets import EnvSecrets
from bot.interfaces.ops import Caller, run_op
from bot.risk.alerts import AlertLevel
from tests.ai.fakes import FakeLlm
from tests.interfaces.test_telegram_notify import FakeApi
from tests.runtime.test_feeds_app import make_app

OWNER = 4242
# built at run time so this file itself holds no secret-shaped literal
ANTHROPIC_CANARY = "sk-ant-" + "api03-CANARYa1b2c3d4e5f6g7h8i9j0"  # secret-scan: allow (canary)
TELEGRAM_CANARY = (
    "987654321:" + "AAcanaryXYZ0123456789abcdefghijklmn"
)  # secret-scan: allow (canary)
BACKUP_CANARY = "canary-backup-" + "passphrase-0123456789"  # secret-scan: allow (canary)
CANARIES = (ANTHROPIC_CANARY, TELEGRAM_CANARY, BACKUP_CANARY)


def everything_on_disk(root: Path) -> bytes:
    blobs = []
    for path in root.rglob("*"):
        if path.is_file():
            try:
                blobs.append(path.read_bytes())
            except OSError:
                continue
    return b"\n".join(blobs)


async def test_canary_secrets_never_leave_the_running_bot(
    tmp_path: Path,
    registry: Any,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.DEBUG)
    api = FakeApi()
    llm = FakeLlm('{"answer": "all quiet"}')
    app, _ = make_app(
        tmp_path,
        registry,
        secrets=EnvSecrets(
            {
                "BOT_SECRET_ANTHROPIC_API_KEY": ANTHROPIC_CANARY,
                "BOT_SECRET_TELEGRAM_BOT_TOKEN": TELEGRAM_CANARY,
                "BOT_SECRET_BACKUP_PASSPHRASE": BACKUP_CANARY,
            }
        ),
        telegram_api=api,
        llm_client=llm,
        config={
            "ai": {"enabled": True},
            "telegram": {"enabled": True, "allowed_user_ids": [OWNER]},
            "backup": {"enabled": True},
        },
    )
    result = await app.start()
    try:
        assert result.trading
        # a careless code path (or a hostile broker error) that puts a secret into an alert, a log line and a user's question
        app.oms.alert(
            AlertLevel.WARNING,
            "test.canary",
            f"broker said: key {ANTHROPIC_CANARY} and token {TELEGRAM_CANARY}",
        )
        get_logger("test").warning(
            "structured", api_key=ANTHROPIC_CANARY, note=f"token {TELEGRAM_CANARY}"
        )
        logging.getLogger("bot.plain").warning(
            "credentials were %s and %s", ANTHROPIC_CANARY, TELEGRAM_CANARY
        )
        assert (
            await app.backup_once() is not None
        )  # G-02: the passphrase must not leak from this path either
        caller = Caller("alice", "dashboard")
        try:
            await run_op(
                app.plane,
                "ask",
                {"question": f"my key is {ANTHROPIC_CANARY}, what is the status?"},
                caller,
            )
        except (
            Exception
        ) as exc:  # a refusal is the right outcome; what matters is that nothing leaks
            assert not any(c in str(exc) for c in CANARIES)
        await app.telegram.push(
            f"alert: {ANTHROPIC_CANARY} {TELEGRAM_CANARY}"
        ) if app.telegram else None
        for op in (
            "status",
            "pnl",
            "positions",
            "risk",
            "journal",
            "alerts",
            "report_daily",
            "report_monthly",
        ):
            blob = repr(await run_op(app.plane, op, {}, caller))
            assert not any(c in blob for c in CANARIES), f"{op} leaked a secret"
    finally:
        await app.stop()

    console = capsys.readouterr()
    seen_by_the_world = "\n".join(
        [
            caplog.text,
            console.out,
            console.err,
            *(text for _, text, _ in api.sent),
            *(repr(r) for r in llm.requests),
        ]
    )
    for canary in CANARIES:
        assert canary not in seen_by_the_world, "a secret reached a log, a message or a prompt"
        assert canary.encode() not in everything_on_disk(tmp_path), "a secret was written to disk"

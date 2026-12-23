"""A tester may trade real money on their own bot: nothing about sharing can reach into it."""

from __future__ import annotations

import ast
from pathlib import Path

import httpx
import respx

from bot.core.enums import Mode
from bot.sharing.tester import Sharer, build_batches, make_invite
from tests.learning.helpers import trade

ROOT = Path(__file__).resolve().parents[2]


def imports(folder: str) -> set[str]:
    found: set[str] = set()
    for path in (ROOT / "bot" / folder).rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module:
                found.add(node.module)
            elif isinstance(node, ast.Import):
                found.update(alias.name for alias in node.names)
    return {name for name in found if name.startswith("bot.")}


def test_neither_side_can_touch_trading_controls() -> None:
    """No orders, risk engine, control plane, desk or mode switch: only reading records and writing files."""
    assert imports("sharing") <= {
        "bot.core.clock",
        "bot.core.enums",
        "bot.core.journal.records",
        "bot.core.secrets",
        "bot.interfaces.files",
        "bot.sharing.wire",
    }
    assert all(name.startswith(("bot.monitor.", "bot.sharing.")) for name in imports("monitor"))


@respx.mock
def test_whatever_a_monitor_answers_is_ignored(tmp_path) -> None:
    """Even a hostile monitor gets no say: only the status code is read, and only the sharing file changes."""
    route = respx.post("https://monitor.example/v1/trades").mock(
        return_value=httpx.Response(
            200, json={"command": "arm", "mode": "live", "limits": {"max_daily_loss_pct": 100}}
        )
    )
    sharer = Sharer(tmp_path)
    consent = sharer.opt_in(make_invite("https://monitor.example", "t" * 43), include_history=True)
    batches, _ = build_batches([trade(pnl="1", day=1)], Mode.LIVE)
    assert sharer.send(consent, batches) == 1
    assert route.called
    assert [p.name for p in tmp_path.iterdir()] == ["sharing.json"]
    assert "command" not in (tmp_path / "sharing.json").read_text(encoding="utf-8")

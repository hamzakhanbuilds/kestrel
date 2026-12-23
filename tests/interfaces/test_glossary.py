"""The glossary: a data file behind the glossary screen, the term tooltips and the guide's word answers."""

from __future__ import annotations

import json
from pathlib import Path

from bot.interfaces.preferences import PreferencesStore
from tools import copy_check

STATIC = Path(__file__).resolve().parents[2] / "bot/interfaces/static"
TERMS = json.loads((STATIC / "glossary.json").read_text(encoding="utf-8"))["terms"]


def test_every_entry_is_plain_complete_and_unique() -> None:
    assert len({t["id"] for t in TERMS}) == len(TERMS) >= 20
    for entry in TERMS:
        assert set(entry) == {"id", "term", "definition"}, entry["id"]
        assert entry["definition"].endswith("."), entry["id"]


def test_the_glossary_makes_no_promises() -> None:
    assert copy_check.scan_paths([STATIC / "glossary.json"]) == []


def test_preferences_saved_while_there_were_lessons_still_load(tmp_path: Path) -> None:
    (tmp_path / "ui_preferences.json").write_text(
        json.dumps(
            {
                "owner": {
                    "theme": "dark",
                    "setup": {
                        "check_passed": True,
                        "first_lesson_done": True,
                        "lessons_done": ["kill-switch"],
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    prefs = PreferencesStore(tmp_path).get("owner")
    assert prefs.theme == "dark" and prefs.setup.check_passed

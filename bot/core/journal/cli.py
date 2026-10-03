"""Journal maintenance CLI:  ``python -m bot.core.journal.cli {upgrade|verify} --mode paper``."""

from __future__ import annotations

import argparse
import sys

from bot.core.config import load_config
from bot.core.enums import Mode
from bot.core.journal.journal import Journal


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bot.core.journal.cli")
    parser.add_argument("command", choices=["upgrade", "verify"])
    parser.add_argument("--mode", choices=[m.value for m in Mode], default=None)
    parser.add_argument("--config", default=None, help="path to config.yaml")
    args = parser.parse_args(argv)
    config = load_config(args.config)
    mode = Mode(args.mode) if args.mode else config.mode
    journal = Journal.open(config, mode)  # opening applies pending migrations
    try:
        if args.command == "upgrade":
            print(f"{mode.value} journal is at the latest schema")  # noqa: T201
            return 0
        result = journal.verify_chain()
        print(result.detail)  # noqa: T201
        return 0 if result.ok else 1
    finally:
        journal.dispose()


if __name__ == "__main__":
    sys.exit(main())

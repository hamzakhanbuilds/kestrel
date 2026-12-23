"""``bot share``: a beta tester's opt-in (in-process; the running bot picks the choice up by itself).

bot share preview          # exactly what would be sent
bot share on [--history]   # asks for the invite, shows the fields, asks you to agree
bot share status | send | off
"""

from __future__ import annotations

import argparse
import getpass
import json
from collections.abc import Callable
from typing import TextIO

from bot.core.config import AppConfig, ConfigError, load_config
from bot.core.journal import Journal
from bot.sharing.tester import ShareError, Sharer, build_batches, parse_invite

__all__ = ["cli_share"]

WHAT_IS_SHARED = """\
If you agree, your bot sends this for each CLOSED trade, and nothing else:
  symbol, side, quantity, entry price, exit price, open and close time,
  profit or loss, costs, currency, paper or live, and a scrambled trade number.
Never sent: API keys, passwords, secrets, broker or account numbers, balances, open
positions, orders, settings, strategy or AI text, logs, or anything about your computer.
`bot share off` stops it. Trades already sent stay with the monitor's owner until
you ask them to delete them.
"""


def cli_share(
    ns: argparse.Namespace,
    out: TextIO,
    err: TextIO,
    *,
    config: AppConfig | None = None,
    ask: Callable[[str], str] = input,
    ask_invite: Callable[[str], str] = getpass.getpass,
) -> int:
    try:
        config = config or load_config()
    except ConfigError as exc:
        err.write(f"error: {exc}\n")
        return 1
    sharer = Sharer(config.data_dir)
    consent = sharer.consent()

    if ns.action == "off":
        out.write("Sharing is off.\n" if sharer.opt_out() else "Sharing was already off.\n")
        return 0
    if ns.action == "status":
        if consent is None:
            out.write("Sharing is OFF. Nothing is sent.\n")
        else:
            out.write(
                f"Sharing is ON, to {consent.url}. Last sent: {consent.last_sent or 'never'}.\n"
            )
        return 0
    if ns.action == "on":
        invite = ns.invite or ask_invite("Paste the invite (it stays hidden): ")
        try:
            url, _ = parse_invite(invite)
        except ShareError as exc:
            err.write(f"error: {exc}\n")
            return 1
        out.write(WHAT_IS_SHARED)
        out.write(
            "Past trades: "
            + ("INCLUDED.\n" if ns.history else "not included, only trades closed from now.\n")
        )
        if not ns.yes and ask(f"Share with {url}? Type yes: ").strip().lower() != "yes":
            out.write(
                "Nothing was changed. Sharing is not on.\n"
                if consent is None
                else "Nothing was changed.\n"
            )
            return 1
        sharer.opt_in(invite, include_history=ns.history)
        out.write("Sharing is ON. Trades are sent while the bot runs.\n")
        return 0

    # preview and send read the journal of the configured mode
    journal = Journal.open(config)
    try:
        floor = consent.floor(journal.mode) if consent else None
        trades = journal.trades(since=floor)
        if consent:
            trades = consent.unsent(trades, journal.mode)
        batches, skipped = build_batches(trades, journal.mode)
    finally:
        journal.dispose()
    if skipped:
        out.write(f"{skipped} trade(s) do not fit the shared format and are left out.\n")
    if ns.action == "preview":
        if consent is None:
            out.write("Sharing is OFF. This is what your past trades would look like:\n")
        out.write(json.dumps([b.model_dump() for b in batches], indent=2) + "\n")
        return 0
    if consent is None:
        err.write("error: sharing is off (bot share on)\n")
        return 1
    try:
        sent = sharer.send(consent, batches)
    except ShareError as exc:
        err.write(f"error: {exc}\n")
        return 1
    out.write(f"Sent {sent} trade(s) ({journal.mode.value}).\n")
    return 0

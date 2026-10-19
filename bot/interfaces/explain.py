"""The explain layer's deterministic half (Task 8, Phase 5.1): every journal event becomes one plain sentence, a "why this
happened" paragraph and a "what you can do" line, with no AI involved.

Rules the templates keep:

* They fill from structured fields only (instrument, side, quantity, the check that fired). Nothing is parsed out of free text.
  The Risk Engine's own wording is shown as *quoted data* ("the check said: ..."), never rewritten into numbers.
* A missing field falls back to safe wording ("this order"), never a blank and never a guessed figure.
* The same tone for gains and losses: a closed trade reads "closed up" or "closed down", with the amount in the text.
* No advice, no prediction, no promise: copy_check scans this file like every other customer-facing string.

The AI guide (``bot.ai``-side, Phase 5.2) may rephrase these, but it receives this template as its source and any figure it
quotes must appear in it; if it doesn't, the template is shown instead.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from bot.core.journal.events import EventType

__all__ = [
    "CHECKS",
    "PREFLIGHT",
    "Explanation",
    "check_names_with_templates",
    "describe_preflight",
    "explain_event",
]


@dataclass(frozen=True)
class Explanation:
    seq: int
    ts: str
    event_type: str
    category: str  # "trade" | "safety" | "system" | "settings"
    tone: str  # "info" | "ok" | "attention"  (never "gain" or "loss")
    summary: str
    why: str
    what_to_do: str
    facts: tuple[tuple[str, str], ...] = ()
    lesson: str | None = None  # id of the Learn lesson that covers this
    hidden: bool = False  # bookkeeping events kept out of the feed by default
    source: dict[str, Any] = field(
        default_factory=dict
    )  # {"seq": n, "type": "..."}: the "based on" link


# ------------------------------------------------------------------ what each Risk Engine check protects
# name -> (what it checks, why it exists, what the customer can do). All wording is general: the numbers come from the event.
CHECKS: dict[str, tuple[str, str, str, str | None]] = {
    "inputs": (
        "the order's details didn't add up",
        "Before anything is sent, the bot checks that the order, the account data and the clock are complete and sensible. If something is missing or inconsistent it refuses rather than guesses.",
        "Usually this clears by itself on the next update. If it repeats, open Safety and run the start-up check.",
        "why-orders-get-rejected",
    ),
    "mode_and_state": (
        "trading is stopped, frozen or blocked right now",
        "New orders are only allowed while the kill switch is armed, the account is reconciled and margin is not too high. This check enforces that.",
        "Look at the status card on Home. If you froze trading, you can re-arm it with your authenticator code.",
        "kill-switch",
    ),
    "instrument": (
        "this market isn't open to new orders right now",
        "The bot only opens positions in instruments that are tradable and have fresh prices, and not in the first or last minutes of a session.",
        "Nothing is needed. The bot tries again when the market is in a normal state.",
        "why-orders-get-rejected",
    ),
    "market_rules": (
        "the order didn't follow the market's own rules",
        "Every market has rules about price steps, lot sizes and price bands. An order that breaks them would be rejected by the broker anyway.",
        "Nothing is needed. If it repeats for one instrument, check its settings with your broker.",
        "why-orders-get-rejected",
    ),
    "stop": (
        "a safe protective stop could not be set",
        "Every new position needs a stop-loss that limits what it can lose. If a sensible stop can't be placed, the bot doesn't open the position.",
        "Nothing is needed. The bot never opens a position without a stop.",
        "stop-losses",
    ),
    "sizing": (
        "the position would have been too small or too large for your risk limit",
        "The bot sizes each position so that hitting its stop costs about your chosen share of the account. If that works out to nothing, it skips the trade.",
        "Nothing is needed. A larger account or a different risk profile changes this.",
        "position-size",
    ),
    "exposure": (
        "it would have put too much of your account into one place",
        "Your limits cap how much can be held in total, in one instrument, in one sector and in open positions at once. This keeps one idea from dominating the account.",
        "Nothing is needed. The order is allowed again when positions close and room frees up.",
        "risk-per-trade",
    ),
    "margin": (
        "the broker's margin requirement would have been too high",
        "Margin is money the broker sets aside against leveraged positions. The bot stops short of using too much of it.",
        "Nothing is needed. Margin frees up as positions close.",
        "margin",
    ),
    "cash_settlement": (
        "there wasn't enough settled cash for it",
        "Some markets need cash that has finished settling before it can be used again. The bot waits instead of risking a failed order.",
        "Nothing is needed. Cash settles on its own in a day or two.",
        "margin",
    ),
    "fat_finger": (
        "the price looked too far from the market",
        "A price far from the current one is often a typo or a bad data point. The bot refuses it to protect you from a costly mistake.",
        "Nothing is needed. The bot will propose a new price on the next signal.",
        "why-orders-get-rejected",
    ),
    "order_rate": (
        "too many orders were being sent too quickly",
        "A cap on orders per minute protects against a runaway loop and against your broker's own rate limits.",
        "Nothing is needed. It clears within a minute.",
        "why-orders-get-rejected",
    ),
    "account": (
        "the order named a different account from the one it was checked for",
        "Every order belongs to exactly one account, and its approval only works there. This is a safety check and should never show up in normal use.",
        "Nothing is needed. If you see it often, tell support.",
        "why-orders-get-rejected",
    ),
    "duplicate": (
        "it matched an order that was already sent",
        "The bot never sends the same order twice. This protects against double trades after a reconnect.",
        "Nothing is needed.",
        "why-orders-get-rejected",
    ),
    "event_blackout": (
        "a scheduled market event is close",
        "Around major scheduled announcements prices can jump. Your limits keep the bot from opening new positions in that window.",
        "Nothing is needed. New orders are allowed again after the event.",
        "why-orders-get-rejected",
    ),
    "correlation": (
        "it was too similar to positions already held",
        "Holding several things that move together is the same bet repeated. A limit keeps the account from piling into one.",
        "Nothing is needed. It is allowed again if the existing positions close.",
        "risk-per-trade",
    ),
    "options": (
        "options aren't switched on for this setup",
        "Options can lose money in ways ordinary positions can't, so they stay off unless a profile and a strategy are both set up for them.",
        "Nothing is needed. Options are off by default and only the Aggressive profile can turn them on.",
        "risk-profiles",
    ),
    "exit_state": (
        "the bot could not safely send an exit just now",
        "Exits that protect a position are allowed through almost everything, but not while the connection to the broker is blocked or unverified.",
        "Check the broker connection at the top of the page. Stops already at the broker stay in place.",
        "why-orders-get-rejected",
    ),
    "exit_integrity": (
        "the exit didn't match the position",
        "An exit must only reduce a position that exists. This stops an exit from accidentally opening a new one.",
        "Nothing is needed. The bot rechecks its record against the broker's.",
        "why-orders-get-rejected",
    ),
    "flatten_state": (
        "a close-everything order arrived outside a flatten",
        "Close-everything orders are only accepted while the kill switch is in its flattening state.",
        "Nothing is needed.",
        "kill-switch",
    ),
    "spread_structure": (
        "the option spread wasn't one the bot supports",
        "Only spreads with a known, limited maximum loss are allowed.",
        "Nothing is needed.",
        "risk-profiles",
    ),
    "approval": (
        "the approval could not be issued",
        "Every order needs a signed approval from the Risk Engine. If one can't be created, nothing is sent.",
        "Nothing is needed. If it repeats, run the start-up check in Safety.",
        "why-orders-get-rejected",
    ),
    "journal": (
        "the record of the decision could not be saved",
        "The bot never acts on something it can't write down. This keeps a complete record of every decision.",
        "Check free disk space on the computer the bot runs on.",
        "why-orders-get-rejected",
    ),
}


def check_names_with_templates() -> set[str]:
    return set(CHECKS)


# ------------------------------------------------------------------ small helpers
def _text(value: Any, fallback: str) -> str:
    return str(value) if value not in (None, "", {}) else fallback


def _num(value: Any) -> str | None:
    """A number for display: the exact digits the bot recorded, trimmed of noise. None when absent or not a number."""
    try:
        from decimal import Decimal  # noqa: PLC0415

        d = Decimal(str(value))
    except Exception:
        return None
    text = format(d.normalize(), "f")
    if "." in text:
        whole, frac = text.split(".", 1)
        text = whole + "." + frac[:4]
    return text


def _money(amount: Any, currency: str) -> str | None:
    n = _num(amount)
    if n is None:
        return None
    try:
        from decimal import ROUND_HALF_EVEN, Decimal  # noqa: PLC0415

        n = format(Decimal(n).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN), ",f")
    except Exception:
        return None
    return f"{n} {currency}".strip()


def _sign(value: Any) -> int | None:
    """1, -1 or 0 for a number; None when it isn't one."""
    n = _num(value)
    if n is None:
        return None
    from decimal import Decimal  # noqa: PLC0415

    d = Decimal(n)
    return (d > 0) - (d < 0)


def _instrument(payload: Mapping[str, Any]) -> str:
    req = (payload.get("inputs") or {}).get("request") or {}
    inst = req.get("instrument")
    if isinstance(inst, Mapping) and inst.get("symbol"):
        return str(inst["symbol"])
    ctx = (payload.get("inputs") or {}).get("context") or {}
    if ctx.get("instrument"):
        return str(ctx["instrument"]).split(":", 1)[-1]
    return _text(payload.get("instrument"), "this instrument").split(":", 1)[-1]


def _side(payload: Mapping[str, Any]) -> str | None:
    req = (payload.get("inputs") or {}).get("request") or {}
    side = req.get("side") or payload.get("side")
    return str(side).upper() if side else None


def _verb(side: str | None, past: bool = False) -> str:
    if side == "BUY":
        return "bought" if past else "buy"
    if side == "SELL":
        return "sold" if past else "sell"
    return "traded" if past else "trade"


# ------------------------------------------------------------------ per type explainers
Facts = list[tuple[str, str]]


def _risk_decision(e: Mapping[str, Any], cur: str) -> dict[str, Any]:
    p = e.get("payload") or {}
    d = p.get("decision") or {}
    kind = d.get("kind") or "entry"
    inst = _instrument(p)
    side = _side(p)
    orders = d.get("orders") or []
    qty = _num(orders[0].get("quantity")) if orders else None
    sizing = p.get("sizing") or {}
    facts: Facts = []
    if d.get("approved"):
        if kind == "entry":
            what = f"{qty} " if qty else ""
            summary = f"Approved a {_verb(side)} of {what}{inst}."
            risk = _money(sizing.get("risk_at_stop"), cur)
            budget = _money(sizing.get("risk_budget"), cur)
            if risk:
                facts.append(("Most this trade can lose at its stop", risk))
            if budget:
                facts.append(("Your risk budget per trade", budget))
            why = "The order passed every check against your limits. The size was set so that hitting the protective stop costs about your chosen share of the account."
            todo = "Nothing is needed. A protective stop is placed with the order."
            lesson = "risk-per-trade"
        elif kind == "exit":
            summary = f"Approved closing {('' + qty + ' ') if qty else ''}{inst}."
            why = "Exits that reduce a position pass a shorter set of checks, because protecting an open position comes first."
            todo = "Nothing is needed."
            lesson = "stop-losses"
        else:
            summary = f"Approved an order for {inst}."
            why = "The order passed every check against your limits."
            todo = "Nothing is needed."
            lesson = None
        return {
            "category": "trade",
            "tone": "ok",
            "summary": summary,
            "why": why,
            "what_to_do": todo,
            "facts": facts,
            "lesson": lesson,
        }
    # a rejection
    name = d.get("rejected_by") or "inputs"
    title, why, todo, lesson = CHECKS.get(
        name,
        (
            f"a safety check ({name}) stopped it",
            "A safety check stopped this order before it was sent.",
            "Nothing is needed.",
            "why-orders-get-rejected",
        ),
    )
    reason = d.get("reason")
    if reason:
        facts.append(("The check said", str(reason)))
    facts.append(("Check", name.replace("_", " ")))
    action = {"exit": "exit", "flatten": "close-out", "spread": "option spread"}.get(kind, "order")
    summary = (
        f"Didn't {_verb(side)} {inst}: {title}."
        if kind == "entry"
        else f"Didn't send the {action} for {inst}: {title}."
    )
    tone = "attention" if d.get("fault") else "info"
    return {
        "category": "safety",
        "tone": tone,
        "summary": summary,
        "why": why,
        "what_to_do": todo,
        "facts": facts,
        "lesson": lesson,
    }


def _order_submit(e: Mapping[str, Any], cur: str) -> dict[str, Any]:
    p = e.get("payload") or {}
    phase = str(e.get("phase") or "")
    inst = _text(p.get("instrument"), "an instrument").split(":", 1)[-1]
    side = str(p.get("side") or "").upper() or None
    qty = _num(p.get("quantity"))
    if phase.endswith("intent"):
        what = f"{qty} " if qty else ""
        return {
            "category": "trade",
            "tone": "info",
            "hidden": True,
            "summary": f"Sending a {_verb(side)} order for {what}{inst} to your broker.",
            "why": "The bot writes down what it is about to do before it does it, so nothing is ever lost if the power goes out.",
            "what_to_do": "Nothing is needed.",
            "facts": [],
        }
    status = str(p.get("status") or "").replace("_", " ").lower()
    summary = (
        f"Your broker accepted the order ({status})."
        if status
        else "Your broker answered the order."
    )
    if phase.endswith("failed"):
        return {
            "category": "trade",
            "tone": "attention",
            "summary": "The order did not go through.",
            "why": "The broker did not accept the order, so no position was opened or changed.",
            "what_to_do": "Check the connection pill at the top of the page. The bot retries on its own when it is safe.",
            "facts": [],
        }
    return {
        "category": "trade",
        "tone": "info",
        "hidden": True,
        "summary": summary,
        "why": "The broker confirmed it received the order.",
        "what_to_do": "Nothing is needed.",
        "facts": [],
    }


def _fill(e: Mapping[str, Any], cur: str) -> dict[str, Any]:
    p = e.get("payload") or {}
    inst = _text(p.get("instrument_key"), "an instrument").split(":", 1)[-1]
    side = str(p.get("side") or "").upper() or None
    qty, price = _num(p.get("quantity")), _num(p.get("price"))
    facts: Facts = []
    fee = p.get("fees")
    if isinstance(fee, Mapping) and _money(fee.get("amount"), str(fee.get("currency") or cur)):
        facts.append(("Fee", _money(fee.get("amount"), str(fee.get("currency") or cur)) or ""))
    at = f" at {price}" if price else ""
    summary = f"{(_verb(side, True)).capitalize()} {qty + ' ' if qty else ''}{inst}{at}."
    return {
        "category": "trade",
        "tone": "info",
        "summary": summary,
        "why": "The broker filled the order, so the position now exists (or is smaller) in your account.",
        "what_to_do": "Nothing is needed. Every position keeps its protective stop.",
        "facts": facts,
        "lesson": "stop-losses",
    }


def _system(e: Mapping[str, Any], cur: str) -> dict[str, Any]:
    p = e.get("payload") or {}
    et = str(e.get("entity_type") or "")
    if p.get("kind") == "trade_closed" or et == "trade":
        pnl = p.get("pnl_base") or {}
        amount = _money(pnl.get("amount"), str(pnl.get("currency") or cur))
        sign = _sign(pnl.get("amount"))
        direction = {1: "up", -1: "down", 0: "level"}.get(sign) if sign is not None else None
        facts: Facts = [("Result", amount)] if amount else []
        word = {"up": "closed up", "down": "closed down", "level": "closed level"}.get(
            direction or "", "closed"
        )
        return {
            "category": "trade",
            "tone": "info",
            "summary": f"A trade {word}" + (f": {amount}." if amount else "."),
            "why": "A position was fully closed, so its result is final. Results are shown the same way whichever direction they go.",
            "what_to_do": "Nothing is needed. Your daily and weekly loss limits count every closed trade.",
            "facts": facts,
            "lesson": "drawdown",
        }
    if et == "exit":
        inst = _text(p.get("instrument"), "an instrument").split(":", 1)[-1]
        return {
            "category": "trade",
            "tone": "info",
            "summary": f"The bot sent an exit for {inst}.",
            "why": f"Reason recorded: {_text(p.get('reason'), 'an exit rule fired')}.",
            "what_to_do": "Nothing is needed.",
            "facts": [("Reason", _text(p.get("reason"), "—"))],
            "lesson": "stop-losses",
        }
    if p.get("ready") is True:
        failed = p.get("failed_adapters") or []
        if failed:
            return {
                "category": "system",
                "tone": "attention",
                "summary": "The bot started, but some broker connections need attention.",
                "why": "On start-up the bot checks its records against each broker. These connections didn't answer: "
                + ", ".join(map(str, failed))
                + ".",
                "what_to_do": "Check the broker pills at the top of the page and your internet connection.",
                "facts": [("Not answering", ", ".join(map(str, failed)))],
            }
        return {
            "category": "system",
            "tone": "ok",
            "summary": "The bot started and its records match your brokers.",
            "why": "On start-up the bot compares its own records with each broker's before it allows new orders.",
            "what_to_do": "Nothing is needed.",
        }
    if "control" in p:
        action = str(p.get("control"))
        by = _text(p.get("by"), "someone")
        words = {
            "freeze": "Trading was frozen",
            "flatten": "Every position was closed",
            "rearm": "Trading was re-armed",
            "pause": "A strategy was paused",
            "resume": "A strategy was resumed",
        }
        return {
            "category": "settings",
            "tone": "info",
            "summary": f"{words.get(action, action.replace('_', ' ').capitalize())} by {by}.",
            "why": "You (or someone signed in as you) used a control. Every control action is recorded.",
            "what_to_do": "If this wasn't you, change your password and authenticator right away.",
            "facts": [("Source", _text(p.get("source"), "—"))],
            "lesson": "kill-switch" if action in ("freeze", "flatten", "rearm") else None,
        }
    if "preflight" in p:
        return {
            "category": "system",
            "tone": "info",
            "hidden": True,
            "summary": "A routine check that the record can be written.",
            "why": "Part of the start-up check.",
            "what_to_do": "Nothing is needed.",
        }
    return {
        "category": "system",
        "tone": "info",
        "hidden": True,
        "summary": "A routine bookkeeping entry.",
        "why": "The bot records internal steps so every action can be traced.",
        "what_to_do": "Nothing is needed.",
    }


def _state_change(e: Mapping[str, Any], cur: str) -> dict[str, Any]:
    return {
        "category": "system",
        "tone": "info",
        "hidden": True,
        "summary": "The bot saved its running totals.",
        "why": "Daily and weekly totals are saved so your loss limits are still counted after a restart.",
        "what_to_do": "Nothing is needed.",
    }


def _reconciliation(e: Mapping[str, Any], cur: str) -> dict[str, Any]:
    p = e.get("payload") or {}
    if p.get("resolved") == "accept_broker":
        return {
            "category": "safety",
            "tone": "info",
            "summary": "You accepted your broker's record of a position.",
            "why": "The bot's record and the broker's disagreed. You chose to treat the broker's as correct.",
            "what_to_do": "Nothing is needed.",
            "lesson": "why-orders-get-rejected",
        }
    if "unattributed_fill" in p:
        return {
            "category": "safety",
            "tone": "attention",
            "summary": "A trade appeared at your broker that the bot didn't send.",
            "why": "A fill arrived that doesn't match any order the bot placed. It may have been placed by hand on the broker's site.",
            "what_to_do": "Check the position on your broker's own site, then review it in Standard under Reconciliation.",
        }
    n = len(p.get("mismatches") or [])
    return {
        "category": "safety",
        "tone": "attention",
        "summary": "The bot's record and your broker's don't match."
        + (f" ({n} difference{'s' if n != 1 else ''}.)" if n else ""),
        "why": "The bot compares its book with each broker's. When they differ it stops opening new positions there until it is sorted out, so it never acts on a wrong picture.",
        "what_to_do": "Open Standard, then Reconciliation, check the position on your broker's site, and accept the broker's record if it is right.",
        "lesson": "why-orders-get-rejected",
    }


def _preflight(e: Mapping[str, Any], cur: str) -> dict[str, Any]:
    p = e.get("payload") or {}
    results = p.get("results") or []
    failed = [
        r.get("name")
        for r in results
        if isinstance(r, Mapping) and str(r.get("status")).lower() == "fail"
    ]
    if p.get("passed"):
        return {
            "category": "system",
            "tone": "ok",
            "summary": "The start-up check passed.",
            "why": "Before live trading the bot checks the broker, the clock, its records and its safety limits.",
            "what_to_do": "Nothing is needed.",
        }
    return {
        "category": "system",
        "tone": "attention",
        "summary": "The start-up check found something to fix."
        + (f" ({len(failed)} item{'s' if len(failed) != 1 else ''}.)" if failed else ""),
        "why": "Live trading doesn't start until every check passes. This protects you from a faulty set-up.",
        "what_to_do": "Open Safety and run the check again to see exactly what to fix.",
        "facts": [("Needs fixing", ", ".join(map(str, failed)))] if failed else [],
    }


def _config_change(e: Mapping[str, Any], cur: str) -> dict[str, Any]:
    p = e.get("payload") or {}
    if "mode_switch" in p:
        entry = p.get("mode_switch") or {}
        to = _text(entry.get("to") or entry.get("target"), "another mode")
        return {
            "category": "settings",
            "tone": "info",
            "summary": f"The mode was switched to {to}.",
            "why": "Switching between paper (practice money) and live (real money) is recorded, and needs your authenticator code.",
            "what_to_do": "If this wasn't you, change your password right away.",
            "lesson": "paper-vs-live",
        }
    if "wizard" in p:
        return {
            "category": "settings",
            "tone": "info",
            "summary": "A set-up step was completed.",
            "why": "The set-up guide records each step it finishes.",
            "what_to_do": "Nothing is needed.",
        }
    return {
        "category": "settings",
        "tone": "info",
        "summary": "A setting changed.",
        "why": "Every settings change is recorded so it can be traced.",
        "what_to_do": "If you didn't expect this, review your settings.",
    }


def _ai_verdict(e: Mapping[str, Any], cur: str) -> dict[str, Any]:
    p = e.get("payload") or {}
    decision = str(p.get("decision") or p.get("verdict") or "").lower()
    word = {
        "approve": "agreed with",
        "reject": "advised against",
        "reduce": "advised a smaller size for",
    }.get(decision, "gave an opinion on")
    return {
        "category": "safety",
        "tone": "info",
        "summary": f"The AI reviewer {word} a trade.",
        "why": "An optional AI reviewer reads trades the rules already allowed and can say no or ask for less. It can never place or enlarge an order.",
        "what_to_do": "Nothing is needed. You can turn the reviewer off per strategy.",
        "lesson": "what-the-bot-does",
    }


def _corporate_action(e: Mapping[str, Any], cur: str) -> dict[str, Any]:
    return {
        "category": "system",
        "tone": "info",
        "summary": "A company event (such as a split or dividend) was applied to your positions.",
        "why": "When a company changes its shares, the bot adjusts quantities, prices and stops so your positions stay consistent.",
        "what_to_do": "Nothing is needed.",
    }


def _position_snapshot(e: Mapping[str, Any], cur: str) -> dict[str, Any]:
    return {
        "category": "system",
        "tone": "info",
        "hidden": True,
        "summary": "The bot recorded a snapshot of your positions.",
        "why": "Snapshots let the bot compare its book with your broker's.",
        "what_to_do": "Nothing is needed.",
    }


def _generic(
    summary: str,
    why: str,
    todo: str,
    *,
    category: str = "system",
    hidden: bool = False,
    tone: str = "info",
    lesson: str | None = None,
) -> Callable[[Mapping[str, Any], str], dict[str, Any]]:
    def build(e: Mapping[str, Any], cur: str) -> dict[str, Any]:
        p = e.get("payload") or {}
        message = p.get("message") or p.get("reason")
        facts: Facts = [("Recorded", str(message))] if message else []
        return {
            "category": category,
            "tone": tone,
            "hidden": hidden,
            "summary": summary,
            "why": why,
            "what_to_do": todo,
            "facts": facts,
            "lesson": lesson,
        }

    return build


# every EventType has an explainer; a test fails if one is added without a template
EXPLAINERS: dict[EventType, Callable[[Mapping[str, Any], str], dict[str, Any]]] = {
    EventType.RISK_DECISION: _risk_decision,
    EventType.ORDER_SUBMIT: _order_submit,
    EventType.FILL: _fill,
    EventType.SYSTEM: _system,
    EventType.STATE_CHANGE: _state_change,
    EventType.RECONCILIATION: _reconciliation,
    EventType.PREFLIGHT: _preflight,
    EventType.CONFIG_CHANGE: _config_change,
    EventType.AI_VERDICT: _ai_verdict,
    EventType.CORPORATE_ACTION: _corporate_action,
    EventType.POSITION_SNAPSHOT: _position_snapshot,
    EventType.SIGNAL: _generic(
        "A strategy suggested a trade.",
        "Strategies suggest trades; the Risk Engine decides whether each one is allowed.",
        "Nothing is needed.",
        category="trade",
        hidden=True,
        lesson="what-the-bot-does",
    ),
    EventType.ORDER_TRANSITION: _generic(
        "An order changed state at your broker.",
        "Orders move from sent to accepted to filled (or cancelled). Each step is recorded.",
        "Nothing is needed.",
        category="trade",
        hidden=True,
    ),
    EventType.ORDER_CANCEL: _generic(
        "An order was cancelled.",
        "Orders are cancelled when they are no longer wanted, for example after you freeze trading.",
        "Nothing is needed.",
        category="trade",
    ),
    EventType.PARAMETER_CHANGE: _generic(
        "A strategy setting changed.",
        "Changes to a strategy's settings go through a review step and are recorded.",
        "If you didn't expect this, review your strategies in Standard.",
        category="settings",
    ),
    EventType.KILL_SWITCH: _generic(
        "The kill switch was used.",
        "Freeze stops new orders; flatten also closes every position. Re-arming needs your authenticator code.",
        "Open the status card on Home to see where things stand.",
        category="safety",
        tone="attention",
        lesson="kill-switch",
    ),
    EventType.BREAKER: _generic(
        "A loss limit was reached, so new trading paused.",
        "Daily, weekly and drawdown limits stop new orders after the account has lost a set share. They are limits you chose, doing their job.",
        "Nothing is needed. Trading resumes at the next session or when you re-arm.",
        category="safety",
        tone="attention",
        lesson="drawdown",
    ),
    EventType.ALERT: _generic(
        "The bot raised an alert.",
        "Alerts tell you about things that need a look, such as a dropped connection.",
        "Read the message and check the connection pills at the top of the page.",
        category="system",
        tone="attention",
    ),
}


def explain_event(event: Mapping[str, Any], *, currency: str = "") -> Explanation:
    """Explain one stored journal event (``{"seq", "ts", "type", "payload", ...}``). Never raises: a template that can't be
    filled falls back to a safe generic sentence so the feed never breaks."""
    type_name = str(event.get("type") or event.get("event_type") or "")
    seq = int(event.get("seq") or 0)
    ts = str(event.get("ts") or "")
    try:
        kind = EventType(type_name)
        parts = EXPLAINERS[kind](
            {
                **event,
                "payload": event.get("payload") or {},
                "phase": event.get("phase"),
                "entity_type": event.get("entity_type"),
            },
            currency,
        )
    except Exception:
        parts = {
            "category": "system",
            "tone": "info",
            "summary": "The bot recorded an event.",
            "why": "Every action and decision is written down so it can be traced.",
            "what_to_do": "Nothing is needed.",
        }
    return Explanation(
        seq=seq,
        ts=ts,
        event_type=type_name,
        category=parts["category"],
        tone=parts["tone"],
        summary=parts["summary"],
        why=parts["why"],
        what_to_do=parts["what_to_do"],
        facts=tuple(parts.get("facts") or ()),
        lesson=parts.get("lesson"),
        hidden=bool(parts.get("hidden", False)),
        source={"seq": seq, "type": type_name},
    )


# ------------------------------------------------------------------ the start-up check as a friendly checklist
# check name -> (what it looks at, what to do when it fails). The engine's own `detail` and `fix` are shown beside these as data.
PREFLIGHT: dict[str, tuple[str, str]] = {
    "license": (
        "Your license",
        "Check that your license file is in place and hasn't expired, or contact the seller.",
    ),
    "account": (
        "Your broker account",
        "Check that the account number you entered matches the account the keys belong to.",
    ),
    "environment": (
        "Practice or real account",
        "Use keys from the same kind of account (practice or real) as the mode you chose.",
    ),
    "base_currency": ("Account currency", "Check the account's currency with your broker."),
    "funds": (
        "Money in the account",
        "Check that the account has funds, or that the broker's practice account is set up.",
    ),
    "permissions": (
        "What the keys are allowed to do",
        "On your broker's site, make sure the key can trade and read orders, and cannot withdraw.",
    ),
    "market_data": (
        "Prices for what you trade",
        "Pick the instruments to trade, or check that your price subscription covers them.",
    ),
    "clock": ("Your computer's clock", "Turn on automatic time in your computer's settings."),
    "reconciliation": (
        "Records match your broker",
        "Open Standard, then Reconciliation, and check the position on your broker's site.",
    ),
    "risk_limits": (
        "Your safety limits",
        "Choose a risk profile again in Safety so the limits are saved and signed.",
    ),
    "static_ip": (
        "Your registered network address",
        "Register this computer's public address with your broker, or use the address you registered.",
    ),
    "instrument_master": (
        "Today's instrument list",
        "Check your internet connection; the list refreshes each day.",
    ),
    "calendar": (
        "Today's market hours",
        "Check your internet connection; the market calendar refreshes each day.",
    ),
    "event_calendar": (
        "Scheduled market events",
        "Install the bundled event calendar that ships with each release.",
    ),
    "event_calendar_local": (
        "Your own event dates",
        "Check the dates you added to your own event calendar file, and that the file has not expired.",
    ),
    "disk_space": (
        "Free space on this computer",
        "Free some disk space; the bot needs room to keep its records.",
    ),
    "data_dir": (
        "A place to keep records",
        "Check that the bot's data folder exists and can be written to.",
    ),
    "journal": (
        "The record of decisions",
        "Check free disk space and the data folder's permissions.",
    ),
    "session": ("Your broker login", "Log in to your broker again; the login has expired."),
}


def describe_preflight(results: Any) -> list[dict[str, str]]:
    """The start-up check as plain rows: ``{name, title, status, detail, fix, how}``. ``status`` is ``pass``, ``warn`` or ``fail``.
    ``detail`` and ``fix`` are the check's own wording (data); ``how`` is the plain-language next step for a failure."""
    rows = []
    for r in results:
        name = str(getattr(r, "name", ""))
        status = str(getattr(getattr(r, "status", ""), "value", getattr(r, "status", ""))).lower()
        if name.startswith("broker:"):
            title, how = (
                f"Connection to {name.split(':', 1)[1]}",
                "Check your internet connection and that the broker is up. If a login expired, log in again.",
            )
        else:
            title, how = PREFLIGHT.get(
                name,
                (
                    name.replace("_", " ").capitalize() or "A check",
                    "Read the detail beside it and fix that item, then run the check again.",
                ),
            )
        rows.append(
            {
                "name": name,
                "title": title,
                "status": status,
                "detail": str(getattr(r, "detail", "")),
                "fix": str(getattr(r, "fix", "") or ""),
                "how": how if status != "pass" else "",
            }
        )
    return rows

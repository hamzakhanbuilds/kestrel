"""White-box strategy documentation (TASK 5 Part A, India): for each strategy, its logic, parameters and risk controls.

The Indian retail algo framework expects a strategy's logic to be explainable to the exchange through the broker.  This export
writes, for every strategy the customer runs: what it does (the strategy's own documentation), every parameter with its current
value, default and allowed range, what it needs, and the risk controls that bound it (the signed limits in force and the
protections that apply to every strategy).  It is generated from the code and the live configuration, so it cannot drift from what
actually runs.
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from bot.core.dataio import dump_json
from bot.risk.limits import RiskLimits
from bot.strategies.registry import CATALOGUE

__all__ = ["StrategyDoc", "build_docs", "render_json", "render_markdown"]

ROOT = Path(__file__).resolve().parents[2]
UNIVERSAL_CONTROLS = (
    "Every order is approved by the Risk Engine and carries a signed, single-use, 30-second approval token; no other path can send an order.",
    "Every entry has a protective stop covering its whole filled quantity; the stop is resized on every fill and never loosened.",
    "Risk per trade, daily and weekly loss, drawdown, exposure, leverage, position count and order rate are capped by signed limits; "
    "a breaker stops new entries when a loss limit is reached, and a drawdown halt needs a person with two-factor authentication to re-arm.",
    "Stale market data, an unreconciled broker, a missing heartbeat or a clock drift above 500 ms stop new entries.",
    "A kill switch can freeze new orders or flatten every position from the dashboard, Telegram, the command line and a local hotkey.",
    "A strategy cannot change its own risk limits, and neither can the AI layer or the learning loop.",
)


@dataclass(frozen=True)
class StrategyDoc:
    strategy_id: str
    version: str
    status: str
    summary: str
    description: str
    parameters: tuple[dict[str, str], ...]
    requirements: dict[str, Any]
    risk_controls: tuple[str, ...]
    algo_id: str | None = None


def _description(strategy_id: str) -> str:
    entry = CATALOGUE[strategy_id]
    path = ROOT / entry.doc
    if path.exists():
        return path.read_text(encoding="utf-8")
    return inspect.getdoc(entry.cls) or entry.summary


def build_docs(
    strategies: Sequence[tuple[str, str, Mapping[str, Decimal]]],
    limits: RiskLimits,
    *,
    algo_ids: Mapping[str, str] | None = None,
) -> list[StrategyDoc]:
    """``strategies``: (id, version in use, parameters in use) for every strategy the customer runs."""
    docs: list[StrategyDoc] = []
    ids = algo_ids or {}
    for sid, version, params in strategies:
        entry = CATALOGUE[sid]
        space = entry.cls.parameters()
        req = entry.cls.requirements()
        rows = tuple(
            {
                "name": name,
                "value": format(params.get(name, p.default), "f"),
                "default": format(p.default, "f"),
                "min": format(p.low, "f"),
                "max": format(p.high, "f"),
                "step": format(p.step, "f"),
                "meaning": p.description,
            }
            for name, p in space.items()
        )
        docs.append(
            StrategyDoc(
                sid,
                version,
                entry.status,
                entry.summary,
                _description(sid),
                rows,
                {
                    "exchanges": sorted(req.exchanges) or "any",
                    "timeframes": sorted(t.value for t in req.timeframes),
                    "min_history_bars": req.min_history_bars,
                },
                (
                    *UNIVERSAL_CONTROLS,
                    f"Limits in force (profile {limits.profile.value}): risk per trade {limits.risk_per_trade_pct}% of equity, daily loss "
                    f"{limits.max_daily_loss_pct}%, weekly loss {limits.max_weekly_loss_pct}%, drawdown {limits.max_drawdown_pct}%, "
                    f"gross exposure {limits.max_gross_exposure}x, leverage {limits.max_leverage}x, {limits.max_open_positions} open positions, "
                    f"{limits.max_per_instrument_pct}% in one instrument.",
                ),
                ids.get(sid) or ids.get("*"),
            )
        )
    return docs


def render_markdown(docs: Sequence[StrategyDoc]) -> str:
    out = [
        "# Strategy documentation",
        "",
        "Generated from the running configuration. Simulated or past results are not a forecast.",
        "",
    ]
    for d in docs:
        out += [f"## {d.strategy_id} (version {d.version}, {d.status})", "", d.summary, ""]
        if d.algo_id:
            out += [f"Exchange Algo-ID recorded: `{d.algo_id}`", ""]
        out += [
            d.description.strip(),
            "",
            "### Parameters in use",
            "",
            "| name | value | default | range | meaning |",
            "|---|---|---|---|---|",
        ]
        out += [
            f"| {p['name']} | {p['value']} | {p['default']} | {p['min']} to {p['max']} (step {p['step']}) | {p['meaning']} |"
            for p in d.parameters
        ]
        out += ["", f"Needs: {dump_json(d.requirements)}", "", "### Risk controls", ""]
        out += [f"- {c}" for c in d.risk_controls] + [""]
    return "\n".join(out)


def render_json(docs: Sequence[StrategyDoc]) -> str:
    return dump_json(
        [
            {
                "strategy_id": d.strategy_id, "version": d.version, "status": d.status, "summary": d.summary,
                "description": d.description, "parameters": list(d.parameters), "requirements": d.requirements,
                "risk_controls": list(d.risk_controls), "algo_id": d.algo_id,
            }
            for d in docs
        ]
    )  # fmt: skip

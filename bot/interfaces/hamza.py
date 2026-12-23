"""The Hamza desk: the AI trades on its own while a person has it switched on.

The person holds the switch.  OFF is the starting state and works at once: no new trades, and
entry orders that have not filled are cancelled, while open positions keep their stops and
targets.  In LIVE the desk must also be armed with a 2FA code first, and nothing the AI does can
arm it or switch it on.  Arming and ON are held in memory: a restart, a mode change, any use of
the kill switch, a hit daily loss limit or too many losses in a row end both.

Every trade goes through the same preview and single-use send as the manual ticket, so the Risk
Engine sizes it and can veto it.
"""

from __future__ import annotations

import asyncio
import secrets
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from bot.ai.budget import BudgetExhausted
from bot.ai.client import LlmError, LlmQuota
from bot.ai.config import Role
from bot.ai.lessons import LessonStore
from bot.ai.openrouter import FREE_ROUTER
from bot.ai.proposer import ProposalInput, TradeProposer
from bot.ai.providers import (
    NEEDS_ADDRESS,
    PROVIDERS,
    check_base_url,
    check_model,
    read_price,
)
from bot.ai.schemas import ProposalOutput
from bot.core.enums import Mode
from bot.core.money import Money
from bot.interfaces.hamza_agent import Brain, ChatError, DeskChat
from bot.interfaces.hamza_feed import FeedStore
from bot.interfaces.hamza_gate import GateStore
from bot.interfaces.hamza_guard import CostedClient, DeskLedger, money_left, trade_entries
from bot.interfaces.hamza_learning import DeskLearning, as_prompt, learning_curve
from bot.interfaces.service import ControlError, ControlPlane
from bot.interfaces.tickets import TicketError
from bot.markets.localtime import day_and_time_left
from bot.risk.switch_state import KillSwitchState

__all__ = ["ENTRY_TTL", "STRATEGY_ID", "DeskRules", "HamzaDesk", "desk_rules"]

STRATEGY_ID = "ai_hamza"
ENTRY_TTL = timedelta(minutes=15)  # an entry not filled by then was priced on stale news
QUOTA_WAIT = timedelta(hours=1)  # after "quota used up", don't keep knocking
# brain -> (default model, default minutes between looks).  An empty model must be named.
BRAINS = {
    **{key: (p.default_model, p.every_minutes) for key, p in PROVIDERS.items()},
    "claude_code": ("claude-opus-5-6", 30),  # the owner's Claude Code sign-in; off unless set up
}
_USER = "hamza-desk"


@dataclass(frozen=True)
class DeskRules:
    """The desk's own stops, on top of the Risk Engine's limits."""

    live: bool = False  # the opt-in to real money
    daily_loss_limit_pct: Decimal = Decimal(2)
    max_risk_per_trade_pct: Decimal = Decimal(1)
    max_losses_in_a_row: int = 3
    every_minutes: int = 10
    brain: str = "gemini"
    model: str = "gemini-3.5-flash-lite"
    # Trading losses and AI costs together, in the base currency.  LIVE needs one.
    survival_budget: Decimal | None = None


def training_cutoffs(settings: Mapping[str, Any]) -> dict[str, date]:
    """``ai.hamza.training_cutoffs``: the last date each model may have learned prices from."""
    raw = settings.get("training_cutoffs") or {}
    try:
        return {str(k): date.fromisoformat(str(v)) for k, v in raw.items()}
    except (AttributeError, ValueError):
        raise ValueError(
            "ai.hamza.training_cutoffs must map a model to a YYYY-MM-DD date"
        ) from None


def desk_rules(settings: Mapping[str, Any]) -> DeskRules:
    """Read ``ai.hamza``.  A value that cannot be understood stops the start: it is never guessed."""
    base = DeskRules()

    def pct(name: str, default: Decimal) -> Decimal:
        try:
            value = Decimal(str(settings.get(name, default)))
            if not Decimal(0) < value <= Decimal(100):
                raise ValueError
        except (InvalidOperation, ValueError):
            raise ValueError(f"ai.hamza.{name} must be a percentage above 0") from None
        return value

    def whole(name: str, default: int) -> int:
        value = settings.get(name, default)
        if type(value) is not int or value < 1:
            raise ValueError(f"ai.hamza.{name} must be a whole number, 1 or more")
        return value

    brain = settings.get("brain", base.brain)
    if brain not in BRAINS:
        raise ValueError(f"ai.hamza.brain must be one of: {', '.join(BRAINS)}")
    model = str(settings.get("model") or BRAINS[brain][0])
    if not model:
        raise ValueError(f"ai.hamza.model is needed with brain: {brain}")
    try:
        check_model(model)
        if brain in NEEDS_ADDRESS:
            check_base_url(str(settings.get("base_url") or ""))
        read_price(settings.get("price_per_million"))
    except ValueError as exc:
        raise ValueError(f"ai.hamza: {exc}") from None
    budget = None
    if settings.get("survival_budget") is not None:
        try:
            budget = Decimal(str(settings["survival_budget"]))
            if not (budget.is_finite() and budget > 0):
                raise ValueError
        except (InvalidOperation, ValueError):
            raise ValueError("ai.hamza.survival_budget must be an amount above 0") from None
    training_cutoffs(settings)  # a date that cannot be read stops the start
    live = settings.get("live", False)
    if type(live) is not bool:
        raise ValueError("ai.hamza.live must be true or false")
    if live and not settings.get("account"):
        raise ValueError("ai.hamza.live needs ai.hamza.account: name the account that may trade")
    return DeskRules(
        live=live,
        daily_loss_limit_pct=pct("daily_loss_limit_pct", base.daily_loss_limit_pct),
        max_risk_per_trade_pct=pct("max_risk_per_trade_pct", base.max_risk_per_trade_pct),
        max_losses_in_a_row=whole("max_losses_in_a_row", base.max_losses_in_a_row),
        every_minutes=whole("every_minutes", BRAINS[brain][1]),
        brain=brain,
        model=model,
        survival_budget=budget,
    )


@dataclass
class Idea:
    """A trade the Risk Engine passed: what would be sent, and why."""

    form: dict[str, str]
    reason: str
    switched: tuple[Any, ...]  # the switch-on that found it
    model: str
    used: str  # the lessons the model was shown
    row: Mapping[str, Any]  # the preview: size and money at risk
    expires_at: datetime
    id: str = field(default_factory=lambda: secrets.token_urlsafe(8))


class HamzaDesk:
    def __init__(
        self,
        *,
        plane: ControlPlane,
        proposer: TradeProposer,
        market: Callable[[str, str], Awaitable[ProposalInput | None]],
        instruments: Sequence[str],
        account: str,
        rules: DeskRules = DeskRules(),  # noqa: B008 - frozen
        brains: Mapping[str, Brain] | None = None,
        gate: GateStore | None = None,
        backtester: Callable[[TradeProposer, str], Coroutine[Any, Any, dict[str, Any]]]
        | None = None,
        lessons: LessonStore | None = None,
        live_autonomous: Callable[[], bool] = lambda: False,
        feed: FeedStore | None = None,
    ) -> None:
        """``market(instrument_key, account)`` returns the current prices and recent bars.

        ``live_autonomous`` says whether an armed desk may send real-money trades by itself.  Unless it
        says yes, each one waits for the person's approval.  Practice trades never wait."""
        self.live_autonomous = live_autonomous
        self._waiting: Idea | None = None  # a real-money trade not yet approved
        self.plane, self.proposer, self.market = plane, proposer, market
        self.instruments, self.account, self.rules = list(instruments), account, rules
        self._store = feed or FeedStore(None)
        self._feed: deque[dict[str, Any]] = deque(maxlen=200)
        for item in self._store.load():  # what it said before the restart
            self._feed.appendleft(item)
        self._lock = asyncio.Lock()
        self._next = 0
        self._on: tuple[Any, ...] | None = None  # what was true when a person switched it on
        self._armed: tuple[Any, ...] | None = None  # the same, for arming LIVE
        self._since = plane.clock.now()  # losses in a row are counted from here
        self._next_look = self._since
        self._warned = ""
        self._resting: dict[str, datetime] = {}  # brain -> not to be asked again before this
        self._said_quota = False
        self._told: set[str] = set()  # closed trades already explained
        self._started = self._since
        self.brains = dict(brains or {})
        self.chat = DeskChat(plane.clock, self._chat_facts)
        self.ledger = DeskLedger(lambda: plane.journal, plane.clock)
        self.gate, self.backtester = gate, backtester
        self._backtest: asyncio.Task[None] | None = None
        self.backtest_error: str | None = None
        self._count_costs()
        self.learning = DeskLearning(lessons or LessonStore(), STRATEGY_ID)
        if not self._feed:
            self._recall()

    # ------------------------------------------------------------------ helpers
    def _note(self, who: str, text: str, **extra: Any) -> None:
        item = {"at": self.plane.clock.now(), "who": who, "text": text, **extra}
        self._feed.appendleft(item)
        self._store.add(item)

    # ------------------------------------------------------------------ costs, survival, journal
    def _count_costs(self) -> None:
        """Every desk request is counted, whichever brain makes it."""
        gateways = [self.proposer.gateway]
        for brain in self.brains.values():
            gateways += [brain.proposer.gateway] if brain.proposer else []
            gateways += [brain.chat] if brain.chat else []
        for gateway in gateways:
            if not isinstance(gateway.client, CostedClient):
                gateway.client = CostedClient(gateway.client, gateway.config, self.ledger)

    def _base_amount(self, amount: Decimal, currency: str) -> Decimal:
        """``amount`` in the base currency.  With no rate the number is counted as it is."""
        base = self.plane.system.base_currency
        fx = self.plane.oms.fx
        if currency == base or fx is None or not amount:
            return amount
        try:
            return fx.convert(Money(amount=amount, currency=currency), base).amount
        except Exception:
            return amount

    def money_left(self) -> Decimal | None:
        """What is left of the survival budget; ``None`` when no budget is set."""
        budget = self.rules.survival_budget
        if budget is None:
            return None
        state = self.ledger.read()
        trades = self.plane.journal.trades(strategy_id=STRATEGY_ID, since=self.ledger.since)
        open_loss = sum(
            (
                p["pnl"]
                for p in self._positions()[0]
                if p["instrument"] in self.instruments and p["pnl"] is not None
            ),
            Decimal(0),
        )
        return money_left(
            budget,
            [t.pnl_base.amount for t in trades],
            self._base_amount(Decimal(state["cost_usd"]), "USD"),
            open_loss,
        )

    def _dead(self) -> str | None:
        if self.rules.survival_budget is None:
            return None
        if self.ledger.read()["dead"] is None:
            left = self.money_left()
            if left is None or left > 0:
                return None
            self.ledger.shut_down()
            self.plane.record("hamza_dead", by=_USER, source="ai", left=left)
        return (
            "the survival budget is used up, so the desk is shut down until you reset it "
            "with `bot desk-reset`"
        )

    def reset(self, code: str, *, by: str, source: str) -> None:
        """A person starts the survival budget again.  Needs a 2FA code the AI does not have."""
        self.plane.confirm_person("hamza_reset", user=by, code=code, source=source)
        self._on = self._armed = None
        self.ledger.reset()
        self._note("You", "Reset the survival budget. Auto trading is OFF.")

    def journal_entries(self, limit: int = 50) -> list[dict[str, Any]]:
        return trade_entries(self.plane.journal, STRATEGY_ID)[-limit:][::-1]

    def _recall(self) -> None:
        """With no saved feed, show the last trades from the journal."""
        for e in trade_entries(self.plane.journal, STRATEGY_ID)[-20:]:
            self._feed.appendleft(
                {
                    "at": e["at"],
                    "who": "Trade",
                    "text": f"Earlier: {e['side']} {e['instrument']}. Entry {e['entry']}, stop "
                    f"{e['stop']}, target {e['target']}. Why, from {e['model']}: {e['reason']}",
                    "model": e["model"],
                }
            )

    def report(self) -> dict[str, Any]:
        """Survival budget, AI costs and backtest results, for ``bot desk``."""
        costs = self.ledger.read()
        today = self.plane.clock.now().date().isoformat()
        return {
            "survival_budget": self.rules.survival_budget,
            "survival_left": self.money_left(),
            "shut_down": self._dead() is not None,
            "since": costs["since"],
            "ai_calls": costs["calls"],
            "ai_tokens": costs["tokens"],
            "ai_cost_usd": Decimal(costs["cost_usd"]),
            "ai_cost_today_usd": Decimal(costs["day_cost_usd"] if costs["day"] == today else "0"),
            "ai_by_model": costs["by_model"],
            "learning": learning_curve(
                trade_entries(self.plane.journal, STRATEGY_ID), self.learning.count()
            ),
            "backtests": self.gate.all() if self.gate else {},
            "backtest_running": self._backtest is not None and not self._backtest.done(),
            "backtest_error": self.backtest_error,
        }

    # ------------------------------------------------------------------ the backtest gate
    def start_backtest(self, *, by: str, source: str, stand_in: bool = False) -> str:
        """Test the chosen model, or the stand-in, on recent bars, in the background."""
        brain = self._brain()
        if stand_in:
            found = next((b for b in self.brains.values() if b.stand_in), None)
            if found is None:
                raise ControlError("there is no stand-in model on this desk")
            if found.model == FREE_ROUTER:
                raise ControlError(
                    f"{FREE_ROUTER} picks a different model each time, so it cannot be backtested. "
                    "Set ai.hamza.openrouter_model to one model first"
                )
            brain = found
        if self.backtester is None or self.gate is None or brain.proposer is None:
            raise ControlError(brain.missing or "the backtest is not set up on this desk")
        if self._backtest is not None and not self._backtest.done():
            raise ControlError("a backtest is already running")
        if self.is_on:
            raise ControlError("turn auto trading OFF before running a backtest")
        problem = self._dead()
        if problem:
            raise ControlError(problem)
        self.plane.record("hamza_backtest", by=by, source=source, model=brain.model)
        self.backtest_error = None
        self._backtest = asyncio.create_task(self._run_backtest(brain.proposer, brain.model))
        self._note("Desk", f"Backtest of {brain.model} started.")
        return brain.model

    async def _run_backtest(self, proposer: TradeProposer, model: str) -> None:
        assert self.backtester is not None and self.gate is not None
        try:
            result = await self.backtester(proposer, model)
            self.gate.save(result)
        except Exception as exc:  # the person must see why there is no result
            self.backtest_error = str(exc) or type(exc).__name__
            self._note("Desk", f"Backtest of {model} stopped: {self.backtest_error}")
            return
        verdict = "passed" if result["passed"] else "did not pass: " + "; ".join(result["reasons"])
        self._note(
            "Desk",
            f"Backtest of {model} {verdict}. {result['trades']} trades, result {result['net']} "
            f"{result['currency']} after fees. This does not predict profit.",
        )

    async def backtest_done(self) -> None:
        if self._backtest is not None:
            await self._backtest

    # ------------------------------------------------------------------ brain and chat
    @property
    def changing_blocked(self) -> str:
        """Why the model cannot be changed right now, or empty."""
        if self.is_on or self._lock.locked():
            return "turn auto trading OFF before changing the model"
        return ""

    def reconfigure(
        self,
        brains: Mapping[str, Brain],
        rules: DeskRules,
        instruments: Sequence[str],
        account: str,
    ) -> None:
        """Take a newly connected model without a restart.  Only the model, its pace and what it
        watches change: the stops, the budget and whether real money is allowed stay as they were,
        and a person has to arm again."""
        if self.changing_blocked:
            raise ControlError(self.changing_blocked)
        brain = brains[rules.brain]
        if brain.proposer is None:
            raise ControlError(brain.missing)
        self._armed = None
        self.brains = dict(brains)
        self.proposer = brain.proposer
        self.rules = replace(
            self.rules,
            brain=rules.brain,
            model=rules.model,
            every_minutes=rules.every_minutes,
        )
        self.instruments, self.account = list(instruments), account
        self._resting.clear()
        self._count_costs()
        self._note("You", f"Connected {brain.label}, {brain.model}.")

    def _brain(self) -> Brain:
        found = self.brains.get(self.rules.brain)
        if found is not None:
            return found
        model = self.proposer.gateway.config.model_for(Role.PROPOSER)
        return Brain(
            self.rules.brain,
            self.rules.brain.title(),
            model,
            self.rules.every_minutes,
            self.proposer,
            self.proposer.gateway,
        )

    def set_brain(self, key: str, *, by: str, source: str) -> None:
        """A person picks which model decides.  Only while auto trading is off."""
        brain = self.brains.get(key)
        if brain is None or brain.stand_in:
            raise ControlError("there is no such model on this desk")
        if brain.proposer is None:
            raise ControlError(brain.missing)
        if self.is_on or self._lock.locked():
            raise ControlError("turn auto trading OFF before changing the model")
        self.plane.record("hamza_brain", by=by, source=source, brain=key, model=brain.model)
        self.proposer = brain.proposer
        self.rules = replace(
            self.rules, brain=key, model=brain.model, every_minutes=brain.every_minutes
        )
        self._note("You", f"Changed the model to {brain.model}.")

    async def ask(self, text: str) -> None:
        dead = self._dead()
        if dead:
            raise ChatError(f"No answer: {dead}.")
        brain = self._brain()
        if self._is_resting(brain):
            raise ChatError("The free quota is used up, so there is no answer now.")
        await self.chat.ask(text, brain, self._fallback(brain))

    async def _chat_facts(self) -> str:
        """What the chat may see.  No balances: on a free tier the provider may read this."""
        on, armed, problem = self._state_now()
        lines = [
            f"mode={self.plane.current_mode().value} auto_trading={'on' if on else 'off'} "
            f"armed={armed} blocked={problem or 'no'}",
            f"instruments: {', '.join(self.instruments)}",
            f"daily loss stop {self.rules.daily_loss_limit_pct}%, stops after "
            f"{self.rules.max_losses_in_a_row} losses in a row, Risk Engine can veto",
            "open positions:",
        ]
        lines += [
            f"{p['instrument']} qty={p['quantity']} avg={p['avg_price']} stop={p['stop_price']} "
            f"open_result={p['pnl']}"
            for p in self._positions()[0]
        ] or ["none"]
        lines.append("recent feed, newest first:")
        lines += [f"{f['who']}: {f['text']}" for f in list(self._feed)[:12]] or ["nothing yet"]
        for key in self.instruments[:3]:
            try:
                data = await self.market(key, self.account)
            except Exception:  # the chat answers without prices rather than not at all
                data = None
            if data is not None:
                lines.append(f"{key} bid={data.bid} ask={data.ask} last={data.last}")
                lines.append("recent closes: " + ", ".join(str(b.close) for b in data.bars[-12:]))
        return "\n".join(lines)

    def _usage(self) -> dict[str, Any]:
        brain = self._brain()
        if brain.meter is not None:
            return brain.meter.view()
        gateway = self.proposer.gateway
        return {
            "kind": "spend",
            "used": gateway.budget.used(self.plane.clock.now().date()).cost_usd,
            "limit": gateway.config.daily_cost_cap_usd,
        }

    def _key(self) -> tuple[Any, ...]:
        """Changes whenever a switch-on or an arming must stop counting."""
        history = self.plane.system.kill_holder.history
        state = self.plane.modes.state()
        return (self.plane.current_mode(), state.changed_at, history[-1] if history else None)

    def _problem(self) -> str | None:
        """Why the desk must not trade at all right now, switched on or not."""
        mode = self.plane.current_mode()
        dead = self._dead()  # first, so running out is recorded whatever else is wrong
        if dead:
            return dead
        if mode is Mode.LIVE and not self.rules.live:
            return "the bot is in live mode, and this desk is set up for practice money only"
        if mode is Mode.LIVE:
            if self.rules.survival_budget is None:
                return (
                    "live trading needs ai.hamza.survival_budget: set what you can afford to lose"
                )
            gate = self._gate_problem(self._brain().model)
            if gate:
                return gate
        if self.plane.system.kill_holder.state is not KillSwitchState.ARMED:
            return "the kill switch is on"
        account = self.plane.accounts.get(self.account) if self.plane.accounts else None
        if account is None or account.mode is not mode:
            return f"{self.account} is not a {mode.value} account"
        limits = self.plane.system.effective_limits()
        for name, engine, desk in (
            ("daily loss limit", limits.max_daily_loss_pct, self.rules.daily_loss_limit_pct),
            ("risk per trade", limits.risk_per_trade_pct, self.rules.max_risk_per_trade_pct),
        ):
            if engine > desk:
                return (
                    f"the Risk Engine's {name} is {engine}% and this desk allows {desk}% at most. "
                    "Lower it on the main dashboard first"
                )
        day = self.plane.today()
        if any(
            s.daily_halt
            for s in (
                self.plane.system.breaker_state(day),
                self.plane.system.account_breaker_state(self.account, day),
            )
        ):
            return "today's loss limit has been hit, so there are no new trades until tomorrow"
        return None

    def _gate_problem(self, model: str) -> str | None:
        if self.gate is None:
            return f"{model} has no backtest yet"
        return self.gate.problem(model, self.instruments, self.plane.clock.now())

    def _fallback(self, brain: Brain) -> Brain | None:
        """The stand-in for ``brain``.  With real money it needs its own passing backtest."""
        other = self.brains.get(brain.fallback)
        if other is None or other.proposer is None:
            return None
        if self.plane.current_mode() is Mode.LIVE and (
            other.model == FREE_ROUTER or self._gate_problem(other.model)
        ):
            return None
        if other.paid and self._spent_today() >= other.proposer.gateway.config.daily_cost_cap_usd:
            return None
        return other

    def _spent_today(self) -> Decimal:
        costs = self.ledger.read()
        today = self.plane.clock.now().date().isoformat()
        return Decimal(costs["day_cost_usd"] if costs["day"] == today else "0")

    def _is_resting(self, brain: Brain) -> bool:
        until = self._resting.get(brain.key)
        return until is not None and self.plane.clock.now() < until

    def _rest(self, brain: Brain, exc: LlmQuota) -> None:
        """Its limit is used up: leave it alone until the limit starts again."""
        wait = timedelta(seconds=exc.retry_after) if exc.retry_after else QUOTA_WAIT
        if exc.daily:  # Google's day ends at midnight Pacific
            wait = day_and_time_left(self.plane.clock.now(), "America/Los_Angeles")[1]
        self._resting[brain.key] = self.plane.clock.now() + wait

    async def _propose(self, data: ProposalInput, lessons: str) -> tuple[ProposalOutput, str]:
        """The idea, and the model that had it.  At most one stand-in is asked, once."""
        brain = self._brain()
        other = self._fallback(brain)
        if other is not None and self._is_resting(other):
            other = None
        try:
            if self._is_resting(brain):
                if other is None or other.proposer is None:
                    raise LlmQuota(f"{brain.label}'s quota is used up")
            else:
                try:
                    out = await self.proposer.propose(data, lessons=lessons)
                    self._said_quota = False
                    return out, self.proposer.last_model
                except LlmError as exc:
                    if isinstance(exc, LlmQuota):
                        self._rest(brain, exc)
                    if other is None or other.proposer is None:
                        raise
                    why = str(exc) if brain.key == "claude_code" else type(exc).__name__
                    if isinstance(exc, LlmQuota):
                        why = "its free quota is used up"
                    self._note(
                        "Desk", f"{brain.label} could not answer ({why}). Asking {other.label}."
                    )
            try:
                out = await other.proposer.propose(data, lessons=lessons)
            except LlmQuota as exc:
                self._rest(other, exc)
                raise
            return out, other.proposer.last_model
        finally:
            self._pass_on_warning(brain)

    def _pass_on_warning(self, brain: Brain) -> None:
        warning = brain.warning() if brain.warning else ""
        # once per kind of warning, not once per change of the countdown
        if warning and warning.split(".")[0] != self._warned:
            self._note("Desk", warning)
        self._warned = warning.split(".")[0]

    def _losing_streak(self) -> bool:
        need = self.rules.max_losses_in_a_row
        trades = self.plane.journal.trades(strategy_id=STRATEGY_ID, since=self._since)
        return len(trades) >= need and all(t.pnl_base.amount < 0 for t in trades[-need:])

    def _state_now(self) -> tuple[bool, bool, str | None]:
        """``(on, armed, problem)``, ending ON and arming first if something has ended them."""
        live = self.plane.current_mode() is Mode.LIVE
        problem = self._problem()
        if self._on is not None or self._armed is not None:
            key = self._key()
            why = None
            if (self._on or self._armed) != key:
                why = "the mode or the kill switch changed"
            elif self._losing_streak():
                why = f"{self.rules.max_losses_in_a_row} losses in a row"
            elif problem:
                why = problem
            if why:
                self._on = self._armed = None
                self._note("Desk", f"Auto trading is OFF: {why}.")
        armed = self._armed is not None
        self._drop_stale_idea()
        return self._on is not None and (armed or not live), armed, problem

    def _drop_stale_idea(self) -> None:
        """A waiting trade ends with the switch-on that found it, or after ``ENTRY_TTL``."""
        idea = self._waiting
        if idea is None:
            return
        if idea.switched is not self._on:
            self._waiting = None
        elif self.plane.clock.now() >= idea.expires_at:
            self._waiting = None
            key = idea.form["instrument_key"]
            self._note("Desk", f"{key}: not approved in time, so nothing was sent.")

    def _each_trade(self) -> bool:
        """Whether real-money trades wait for a person."""
        return not self.live_autonomous()

    @property
    def is_on(self) -> bool:
        return self._state_now()[0]

    def _positions(self) -> tuple[list[dict[str, Any]], Decimal | None]:
        """Open positions and their open result in the base currency (``None`` if any is unpriced)."""
        base = self.plane.system.base_currency
        rows: list[dict[str, Any]] = []
        total: Decimal | None = Decimal(0)
        for p in self.plane.positions():
            pnl = p.unrealized_pnl
            spec = self.plane.oms.spec_for(p.instrument_key)
            if pnl is not None and spec is not None:
                try:
                    ccy = spec.instrument.currency
                    if ccy != base:
                        fx = self.plane.oms.fx
                        pnl = (
                            fx.convert(Money(amount=pnl, currency=ccy), base).amount if fx else None
                        )
                except Exception:  # no fresh rate: show no number rather than a wrong one
                    pnl = None
            total = None if total is None or pnl is None else total + pnl
            rows.append(
                {
                    "instrument": p.instrument_key,
                    "quantity": p.quantity,
                    "avg_price": p.avg_price,
                    "mark_price": p.mark_price,
                    "stop_price": p.stop_price,
                    "pnl": pnl,
                }
            )
        return rows, total

    def state(self) -> dict[str, Any]:
        self._explain_closed()
        on, armed, problem = self._state_now()
        mode = self.plane.current_mode()
        positions, open_pnl = self._positions()
        day = self.plane.system.breaker_state(self.plane.today())
        brains = [
            {
                "key": b.key,
                "label": b.label,
                "model": b.model,
                "available": b.proposer is not None,
                "missing": b.missing,
            }
            for b in (self.brains.values() or [self._brain()])
            if not b.stand_in
        ]
        return {
            "mode": mode.value,
            "brain": self.rules.brain,
            "brains": brains,
            "usage": self._usage(),
            "chat": list(self.chat.history),
            "day_start_equity": day.day_start_equity,
            "engine_daily_loss_pct": self.plane.system.effective_limits().max_daily_loss_pct,
            "kill_switch": self.plane.system.kill_holder.state.value,
            "on": on,
            "armed": armed,
            "blocked": problem,
            "needs_arming": mode is Mode.LIVE and not armed and problem is None,
            "live_approval": "each_trade" if self._each_trade() else "automatic",
            "waiting": self._waiting_view(),
            "daily_loss_limit_pct": self.rules.daily_loss_limit_pct,
            "max_losses_in_a_row": self.rules.max_losses_in_a_row,
            "every_minutes": self.rules.every_minutes,
            "model": self.proposer.gateway.config.model_for(Role.PROPOSER),
            "instruments": self.instruments,
            "feed": list(self._feed),
            "positions": positions,
            "open_pnl": open_pnl,
            "currency": self.plane.system.base_currency,
        }

    # ------------------------------------------------------------------ the person's switch
    def _switch_on(self) -> None:
        self._on = self._key()
        self._next_look = self.plane.clock.now()
        self._note("You", "Switched auto trading ON.")

    def on(self, *, by: str, source: str) -> None:
        problem = self._problem()
        if problem:
            raise ControlError(f"not switched on: {problem}")
        live = self.plane.current_mode() is Mode.LIVE
        if live and not self._state_now()[1]:
            raise ControlError("not switched on: arm live trading with your code first")
        self.plane.record("hamza_on", by=by, source=source)
        if not live:
            self._since = self.plane.clock.now()
        self._switch_on()

    def arm(self, code: str, *, by: str, source: str) -> None:
        """A person allows real money, and switches on.  Nothing the AI does reaches this."""
        if self.plane.current_mode() is not Mode.LIVE:
            raise ControlError("there is nothing to arm: the bot is in paper mode")
        problem = self._problem()
        if problem:
            raise ControlError(f"not armed: {problem}")
        self.plane.confirm_person("hamza_arm", user=by, code=code, source=source)
        self._armed, self._since = self._key(), self.plane.clock.now()
        asks = " Each real-money trade will wait for your approval." if self._each_trade() else ""
        self._note("You", f"Armed live trading.{asks}")
        self._switch_on()

    async def off(self, *, by: str, source: str) -> None:
        self._on = None  # first, so nothing new starts while the rest happens
        self.plane.record("hamza_off", by=by, source=source)
        self._note("You", "Switched auto trading OFF. Open positions keep their stops and targets.")
        await self._cancel_entries()

    async def disarm(self, *, by: str, source: str) -> None:
        self._armed = None
        await self.off(by=by, source=source)

    async def _cancel_entries(self, *, older_than: timedelta = timedelta(0)) -> None:
        """Cancel the desk's entries that have not filled.  Stops and targets are never touched."""
        oms, now = self.plane.oms, self.plane.clock.now()
        for kind in ("entry", "parent"):
            for meta, order in oms.store.orders_of_kind(kind):
                if (
                    meta.strategy_id != STRATEGY_ID
                    or order.status.is_terminal
                    or now - order.created_at < older_than
                ):
                    continue
                try:
                    await oms.cancel(meta.client_order_id)
                    self._note("Desk", f"Cancelled the unfilled {meta.instrument_key} order.")
                except Exception as exc:  # the person must know it may still fill
                    self._note(
                        "Desk",
                        f"Could not cancel the {meta.instrument_key} order "
                        f"({type(exc).__name__}). Check it on the main dashboard.",
                    )

    def _working(self, key: str) -> bool:
        if any(p.instrument_key == key and p.quantity for p in self.plane.oms.positions()):
            return True
        return any(
            meta.strategy_id == STRATEGY_ID
            and meta.instrument_key == key
            and not order.status.is_terminal
            for kind in ("entry", "parent")
            for meta, order in self.plane.oms.store.orders_of_kind(kind)
        )

    # ------------------------------------------------------------------ real money, one at a time
    def _hold(self, idea: Idea) -> None:
        self._waiting = idea
        form, row, model, reason = idea.form, idea.row, idea.model, idea.reason
        verb = "Buy" if form["side"] == "buy" else "Sell"
        self._note(
            "Desk",
            f"Waiting for your approval: {verb} {row['quantity']} {form['instrument_key']}, about "
            f"{row['risk_at_stop']} {row['currency']} at risk. Why, from {model}: {reason}",
            model=model,
        )

    def _waiting_view(self) -> dict[str, Any] | None:
        idea = self._waiting
        if idea is None:
            return None
        form, row = idea.form, idea.row
        return {
            "id": idea.id,
            "instrument": form["instrument_key"],
            "side": form["side"],
            "quantity": row["quantity"],
            "entry": form["limit_price"],
            "stop": form["stop_price"],
            "target": form["target_price"],
            "risk": row["risk_at_stop"],
            "currency": row["currency"],
            "reason": idea.reason,
            "model": idea.model,
            "expires_at": idea.expires_at,
        }

    def _take_idea(self, idea_id: str) -> Idea:
        self._state_now()  # drops one that has expired or been switched off
        idea = self._waiting
        if idea is None or idea.id != idea_id:
            raise ControlError("that trade is no longer waiting")
        return idea

    async def approve(self, idea_id: str, code: str, *, by: str, source: str) -> None:
        """A person sends one waiting real-money trade, with a fresh authenticator code.

        The Risk Engine looks at it again first, and a trade that has grown is shown again instead."""
        async with self._lock:
            idea = self._take_idea(idea_id)
            tickets = self.plane.tickets
            if not self.is_on or tickets is None:
                raise ControlError("that trade is no longer waiting")
            form, seen = idea.form, idea.row
            key = form["instrument_key"]
            result = tickets.preview(form, [self.account], user=by, idea=(STRATEGY_ID, idea.reason))
            row = result["accounts"][0]
            why: str | None
            if not result["ticket_id"]:
                why = f"The Risk Engine now vetoes it: {row['plain'] or row['reason']}"
            elif self._working(key):
                why = f"There is already a position or order in {key}."
            else:
                why = self._budget_problem(row)
            if why:
                self._waiting = None
                self._note("Desk", f"{key}: not sent. {why}")
                raise ControlError(why)
            if any(
                Decimal(str(row[k])) > Decimal(str(seen[k])) for k in ("quantity", "risk_at_stop")
            ):
                idea.id, idea.row = secrets.token_urlsafe(8), row
                raise ControlError(
                    "the trade is now larger than the one you saw. Check the new numbers and "
                    "approve again"
                )
            # a refused code raises here, and the trade keeps waiting
            basket = await self.plane.ticket_send(
                result["ticket_id"], by=by, source=source, code=code
            )
            self._waiting = None
            self._note("You", f"Approved the {key} trade.")
            await self._record_sent(basket, replace(idea, row=row))

    def skip(self, idea_id: str, *, by: str, source: str) -> None:
        """A person says no to a waiting trade."""
        key = self._take_idea(idea_id).form["instrument_key"]
        self._waiting = None
        self.plane.record("hamza_skip", by=by, source=source, instrument=key)
        self._note("You", f"Skipped the {key} trade.")

    # ------------------------------------------------------------------ the loop
    def _explain_closed(self) -> None:
        for t in self.plane.journal.trades(strategy_id=STRATEGY_ID, since=self._started):
            if t.trade_id in self._told:
                continue
            self._told.add(t.trade_id)
            amount = t.pnl_base.amount
            self._note(
                "Desk",
                f"Closed {t.instrument_key}: {'profit' if amount >= 0 else 'loss'} of "
                f"{abs(amount):.2f} {t.pnl_base.currency} ({t.exit_reason}).",
            )

    async def tick(self) -> None:
        """Called often: apply the stops, tidy old orders, and look for a trade when due."""
        self._explain_closed()
        on = self.is_on  # also ends ON after a loss stop
        await self._cancel_entries(older_than=ENTRY_TTL if on else timedelta(0))
        now = self.plane.clock.now()
        if on and now >= self._next_look:
            self._next_look = now + timedelta(minutes=self.rules.every_minutes)
            await self._learn()  # at most one review per look, so retries are spread out
            await self.think()

    async def _learn(self) -> None:
        """Review one closed trade.  A lesson that cannot be written never stops trading."""
        async with self._lock:
            if self._is_resting(self._brain()):
                return
            trade = self.learning.next_to_review(self.plane.journal.trades(strategy_id=STRATEGY_ID))
            if trade is None:
                return
            reason = next(
                (
                    e["reason"]
                    for e in trade_entries(self.plane.journal, STRATEGY_ID)
                    if e["instrument"] == trade.instrument_key and e["closed_at"] == trade.closed_at
                ),
                None,
            )
            written = await self.learning.review(self.proposer.gateway, trade, reason)
            other = self._fallback(self._brain())
            if not written and other is not None and other.proposer and not other.stand_in:
                written = await self.learning.review(other.proposer.gateway, trade, reason)
            if written:
                self._note("Desk", f"Wrote a lesson from the closed {trade.instrument_key} trade.")

    async def think(self) -> None:
        """One look at one instrument, and the trade if the Risk Engine passes it."""
        async with self._lock:
            if not self.is_on or not self.instruments or self._waiting is not None:
                return  # one trade at a time waits for the person, and nothing is asked meanwhile
            switched = self._on
            key = self.instruments[self._next % len(self.instruments)]
            self._next += 1
            if self._working(key):
                self._note("Desk", f"Already in {key}, so no new trade for it.")
                return
            try:
                data = await self.market(key, self.account)
                if data is None:
                    self._note("Desk", f"No fresh prices for {key}.")
                    return
                lessons = self.learning.relevant(key)
                out, model = await self._propose(data, as_prompt(lessons))
            except LlmQuota:
                if not self._said_quota:  # once, not at every look until it starts again
                    self._note("Desk", "The AI's free quota is used up, so no new trades for now.")
                self._said_quota = True
                return
            except BudgetExhausted:
                self._note("Desk", "Today's AI budget is used up, so no new trades are looked for.")
                return
            except Exception as exc:  # AI or data feed failed: no trade, nothing else changes
                self._note("Desk", f"No look at {key}: {type(exc).__name__}.")
                return
            if switched is None or not self.is_on or self._on is not switched:
                return  # switched off while the AI was thinking
            used = ""
            if lessons:
                used = (
                    " Lessons shown to it: " + ", ".join(f"#{x.lesson_id}" for x in lessons) + "."
                )
            if out.action != "propose":
                self._note(
                    "AI",
                    f"{key}: passed. {out.reason} ({model}){used}",
                    model=model,
                )
                return
            assert out.side and out.entry and out.stop and out.target
            form = {
                "instrument_key": key,
                "side": out.side,
                "limit_price": str(out.entry),
                "stop_price": str(out.stop),
                "target_price": str(out.target),
            }
            try:
                await self._trade(form, out.reason, switched, model, used)
            except (ControlError, TicketError) as exc:
                self._note("Desk", f"{key}: not sent. {exc}")

    async def _trade(
        self,
        form: dict[str, str],
        reason: str,
        switched: tuple[Any, ...],
        model: str,
        used: str,
    ) -> None:
        tickets = self.plane.tickets
        if tickets is None:
            raise ControlError("the trade ticket is not set up in this installation")
        key, side = form["instrument_key"], form["side"]
        result = tickets.preview(form, [self.account], user=_USER, idea=(STRATEGY_ID, reason))
        row = result["accounts"][0]
        if not result["ticket_id"]:
            self._note(
                "Risk Engine",
                f"Vetoed the {side} {key} idea: {row['plain'] or row['reason']} "
                f"{model}'s reason was: {reason}",
                model=model,
            )
            return
        short = self._budget_problem(row)
        if short:
            self._note("Desk", f"{key}: not sent. {short}")
            return
        expires = self.plane.clock.now() + ENTRY_TTL
        idea = Idea(form, reason, switched, model, used, row, expires)
        if self.plane.current_mode() is Mode.LIVE and self._each_trade():
            self._hold(idea)
            return
        basket = await self.plane.hamza_send(result["ticket_id"], by=_USER)
        await self._record_sent(basket, idea)

    def _budget_problem(self, row: Mapping[str, Any]) -> str | None:
        left = self.money_left()
        at_risk = self._base_amount(Decimal(str(row["risk_at_stop"])), row["currency"])
        if left is None or at_risk <= left:
            return None
        return f"It risks {at_risk:.2f} and only {left:.2f} is left of the survival budget."

    async def _record_sent(self, basket: Mapping[str, Any], idea: Idea) -> None:
        form, row, reason = idea.form, idea.row, idea.reason
        model, used, switched = idea.model, idea.used, idea.switched
        key, side = form["instrument_key"], form["side"]
        leg = basket["legs"][0]
        if leg["outcome"] in ("rejected", "failed"):
            self._note("Desk", f"{key}: not sent. {leg['reason']}")
            return
        self._note(
            "Trade",
            f"{'Bought' if side == 'buy' else 'Sold'} {row['quantity']} {key} "
            f"({leg['outcome']}). Entry {form['limit_price']}, stop {form['stop_price']}, target "
            f"{form['target_price']}, about {row['risk_at_stop']} {row['currency']} at risk. "
            f"Why, from {model}: {reason}{used}",
            model=model,
            trade={
                "side": side,
                "instrument": key,
                "quantity": row["quantity"],
                "outcome": leg["outcome"],
                "entry": form["limit_price"],
                "stop": form["stop_price"],
                "target": form["target_price"],
                "risk": row["risk_at_stop"],
                "currency": row["currency"],
                "reason": reason,
            },
        )
        self.plane.record(
            "hamza_trade",
            by=_USER,
            source="ai",
            instrument=key,
            side=side,
            reason=reason,
            model=model,
            **{k: form[k] for k in ("limit_price", "stop_price", "target_price")},
        )
        if self._on is not switched:  # switched off while it was being sent
            await self._cancel_entries()

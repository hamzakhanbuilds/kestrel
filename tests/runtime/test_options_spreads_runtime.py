"""Option spreads in the running bot (SPEC §6.7, gap G-03): chain -> strategy -> Risk Engine -> SpreadManager."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
from typing import Any

import pytest

from bot.core.enums import OptionType, Side
from bot.core.money import Money
from bot.core.options import OptionChain, OptionQuote
from bot.risk.limits import profile_limits
from bot.runtime.runner import StrategyBinding
from bot.strategies.options_spreads import OptionsSpreads
from tests.risk.harness import ADAPTER
from tests.risk.test_components import option
from tests.runtime.conftest import KEY, Live, bar_at


def puts(
    live: Live, rows: dict[str, tuple[str, str]], age: timedelta = timedelta(0)
) -> OptionChain:
    now = live.rig.h.clock.now()
    quotes = []
    for strike, (bid, ask) in rows.items():
        spec = option(strike, OptionType.PUT)
        q = OptionQuote(spec, D(bid), D(ask), D("0.25"), now - age)
        quotes.append(q)
        live.rig.broker.specs[spec.key] = spec  # the simulated broker needs a market in the legs
        live.rig.broker.set_quote(q.to_quote(now))
    chain = OptionChain("AAPL", now, tuple(quotes))
    live.rig.broker.option_chains["AAPL"] = chain  # type: ignore[attr-defined]
    return chain


def bullish_history(live: Live) -> None:
    """Fifty-plus bars ending well above their average, so the strategy picks a bull put spread."""
    for _ in range(25):
        live.day += 1
        live.bars.add(bar_at(live.day, "200"))


async def next_bar(live: Live) -> object:
    """Like ``Live.next_bar`` but the new bar closes at 200, so the trend stays up."""
    live.rig.h.beat(live.rig.h.clock.now())
    live.day += 1
    return await live.runner.on_bar(bar_at(live.day, "200"))


async def bigger_account(live: Live) -> None:
    """One contract of this spread risks $360; the per-trade budget must be able to hold it."""
    summary = await live.rig.broker.account_summary()
    live.accounts.update(
        ADAPTER,
        summary.model_copy(
            update={"equity": Money.of("400000", "USD"), "cash": Money.of("400000", "USD")}
        ),
        live.rig.h.clock.now(),
    )


def use_spreads(live: Live, enabled: int = 1, profile: str = "aggressive") -> OptionsSpreads:
    live.rig.h.rewrite_limits(
        profile_limits(profile)
    )  # SPEC 6.7: spreads need the Aggressive profile
    strategy = OptionsSpreads({"enabled": D(enabled), "days_to_expiry": D(49)})
    live.runner.bindings[0] = StrategyBinding(strategy, (KEY,), ADAPTER)
    return strategy


GOOD = {"175": ("0.95", "1.00"), "180": ("2.40", "2.50"), "185": ("3.60", "3.70")}


async def test_a_bull_put_spread_is_chosen_approved_and_opened_long_leg_first(live: Live) -> None:
    bullish_history(live)
    use_spreads(live)
    puts(live, GOOD)
    live.quote("199.90", "200.00")
    await bigger_account(live)
    report: Any = await next_bar(live)
    assert report.errors == [] and report.approved == 1, report.rejected
    sent = [(r.request.instrument.key, r.request.side) for r in live.rig.broker._orders.values()]  # noqa: SLF001
    long_key, short_key = option("175", OptionType.PUT).key, option("180", OptionType.PUT).key
    assert sent == [(long_key, Side.BUY), (short_key, Side.SELL)]  # long first
    (record,) = live.rig.manager.spreads.active()
    assert record.status == "open" and record.width == D(5) and record.credit > 0
    assert live.rig.live_stops() == []  # the spread guard protects it, not a stop on one leg


async def test_one_spread_per_underlying(live: Live) -> None:
    bullish_history(live)
    use_spreads(live)
    puts(live, GOOD)
    live.quote("199.90", "200.00")
    await bigger_account(live)
    await next_bar(live)
    puts(live, GOOD)
    report: Any = await next_bar(live)
    assert report.approved == 0 and len(live.rig.manager.spreads.active()) == 1


async def test_nothing_happens_unless_the_customer_opted_in(live: Live) -> None:
    bullish_history(live)
    use_spreads(live, enabled=0)
    puts(live, GOOD)
    live.quote("199.90", "200.00")
    report: Any = await next_bar(live)
    assert report.signals == 0 and live.rig.broker_orders() == []


async def test_a_credit_below_the_floor_is_not_traded(live: Live) -> None:
    bullish_history(live)
    use_spreads(live)
    puts(live, {"175": ("0.95", "1.40"), "180": ("2.40", "2.50"), "185": ("3.60", "3.70")})
    live.quote("199.90", "200.00")  # worst-case credit 2.40 - 1.40 = 1.00 on 5 wide: 0.20 < 0.25
    report: Any = await next_bar(live)
    assert report.signals == 0 and live.rig.broker_orders() == []


async def test_a_stale_chain_is_treated_as_no_chain(live: Live) -> None:
    bullish_history(live)
    use_spreads(live)
    puts(live, GOOD)
    live.quote("199.90", "200.00")
    live.runner.builder.chains.max_age = timedelta(seconds=0)
    live.runner.builder.chains.put(puts(live, GOOD), live.rig.h.clock.now() - timedelta(minutes=1))
    live.rig.h.at(live.rig.h.clock.now() + timedelta(seconds=1))
    report: Any = await next_bar(live)
    assert report.signals == 0 and live.rig.broker_orders() == []


async def test_a_quote_with_old_vendor_time_is_refused_by_the_risk_engine(live: Live) -> None:
    """The chain is fresh but its prices are old: the legs' quotes keep the vendor's time, so the
    freshness guard (not our fetch time) decides."""
    bullish_history(live)
    use_spreads(live)
    puts(live, GOOD, age=timedelta(minutes=20))
    live.quote("199.90", "200.00")
    report: Any = await next_bar(live)
    assert report.approved == 0 and live.rig.broker_orders() == []
    assert sum(report.rejected.values()) >= 1


async def test_a_broker_that_cannot_list_options_gets_an_alert_and_no_trade(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bot.brokers.paper import PaperBroker  # noqa: PLC0415

    monkeypatch.delattr(PaperBroker, "option_chain")
    bullish_history(live)
    use_spreads(live)
    live.quote("199.90", "200.00")
    report: Any = await next_bar(live)
    assert report.signals == 0 and live.rig.broker_orders() == []
    assert live.rig.alerts("runtime.no_option_chain")


async def test_a_downtrend_chooses_a_bear_call_spread_and_never_a_lone_leg(live: Live) -> None:
    for _ in range(25):  # fall well below the 50-bar average
        live.day += 1
        live.bars.add(bar_at(live.day, "170"))
    use_spreads(live)
    now = live.rig.h.clock.now()
    rows = {"190": ("2.00", "2.05"), "195": ("0.50", "0.55"), "200": ("0.15", "0.20")}
    quotes = []
    for strike, (bid, ask) in rows.items():
        spec = option(strike, OptionType.CALL)
        q = OptionQuote(spec, D(bid), D(ask), D("0.25"), now)
        quotes.append(q)
        live.rig.broker.specs[spec.key] = spec
        live.rig.broker.set_quote(q.to_quote(now))
    live.rig.broker.option_chains["AAPL"] = OptionChain("AAPL", now, tuple(quotes))  # type: ignore[attr-defined]
    live.quote("169.90", "170.00")
    await bigger_account(live)
    live.runner.builder.chains.put(OptionChain("AAPL", now, tuple(quotes)), now)
    live.rig.h.beat(now)
    live.day += 1
    report: Any = await live.runner.on_bar(bar_at(live.day, "170"))
    sides = {r.request.instrument.key: r.request.side for r in live.rig.broker._orders.values()}  # noqa: SLF001
    assert report.approved == 1, report.rejected
    # bear call: sell the lower strike call, buy the higher one
    assert sides[option("195", OptionType.CALL).key] is Side.BUY
    assert sides[option("190", OptionType.CALL).key] is Side.SELL
    assert len(sides) == 2  # two legs or none


async def test_leg_limits_are_put_on_the_tick_grid_the_safe_way(live: Live) -> None:
    bullish_history(live)
    use_spreads(live)
    puts(live, {"175": ("0.95", "1.00"), "180": ("2.43", "2.48"), "185": ("3.60", "3.70")})
    live.quote("199.90", "200.00")
    await bigger_account(live)
    report: Any = await next_bar(live)
    assert report.approved == 1, report.rejected
    limits = {
        r.request.side: r.request.limit_price
        for r in live.rig.broker._orders.values()  # noqa: SLF001
    }
    assert limits[Side.SELL] == D("2.40")  # 2.43 bid rounded DOWN, still marketable
    assert limits[Side.BUY] == D("1.00")


async def test_spreads_need_the_aggressive_profile_even_though_balanced_allows_spreads(
    live: Live,
) -> None:
    """SPEC 8.2 lets Balanced run spreads, 6.7 says the strategy requires Aggressive: the stricter one wins."""
    bullish_history(live)
    use_spreads(live, profile="balanced")
    puts(live, GOOD)
    live.quote("199.90", "200.00")
    await bigger_account(live)
    report: Any = await next_bar(live)
    assert report.approved == 0 and live.rig.broker_orders() == []
    assert any("Aggressive" in reason for reason in report.rejected)

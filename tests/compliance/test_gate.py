"""The compliance gate: India Algo-ID and order rate, US intraday-margin equity, EU/UK eligibility, restricted markets."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest

from bot.compliance.gate import ComplianceGate, ComplianceState
from bot.compliance.jurisdiction import apply_jurisdiction_defaults
from bot.core.clock import FixedClock
from bot.core.config import ComplianceSettings, load_config
from bot.core.enums import AssetClass, OrderType, ProductType, Side
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.journal import Journal
from bot.core.money import Money
from bot.core.orders import OrderRequest
from bot.markets import MarketState, RulePackRegistry
from bot.markets.pack import DataDrivenRulePack
from bot.risk.limits import profile_limits
from tests.learning.helpers import trade
from tests.risk.harness import aapl, nse_equity

NOW = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)
RICH = Money.of("50000", "USD")


def settings(**sections: Any) -> ComplianceSettings:
    return load_config(env={}, overrides={"compliance": sections}).compliance


def request(
    spec: InstrumentSpec,
    *,
    strategy: str = "trend",
    product: ProductType = ProductType.CASH,
    side: Side = Side.BUY,
    reduce_only: bool = False,
    n: int = 1,
) -> OrderRequest:
    return OrderRequest(
        client_order_id=f"P-{n:026d}", mode=__import__("bot.core.enums", fromlist=["Mode"]).Mode.PAPER, instrument=spec.instrument, side=side,
        order_type=OrderType.LIMIT, quantity=D(10), limit_price=D("100"), product=product, reduce_only=reduce_only,
        strategy_id=strategy, strategy_version="1.0", created_at=NOW,
    )  # fmt: skip


def gate(
    registry: RulePackRegistry,
    cfg: ComplianceSettings,
    *,
    equity: Money | None = RICH,
    trades: Any = None,
    clock: FixedClock | None = None,
    state: ComplianceState | None = None,
) -> tuple[ComplianceGate, list[tuple[str, str]], FixedClock]:
    alerts: list[tuple[str, str]] = []
    clock = clock or FixedClock(NOW)
    g = ComplianceGate(
        cfg,
        registry,
        clock,
        equity=lambda adapter: equity,
        trades=trades,
        state=state,
        alert=lambda c, m: alerts.append((c, m)),
    )
    return g, alerts, clock


def china() -> InstrumentSpec:
    return InstrumentSpec(
        instrument=Instrument(
            symbol="600519", exchange="XSHG", asset_class=AssetClass.EQUITY, currency="CNY"
        ),
        lot_size=D(100),
    )


# ------------------------------------------------------------------------- India
def test_an_indian_entry_needs_a_recorded_algo_id_and_the_id_is_tagged(
    registry: RulePackRegistry,
) -> None:
    g, _, _ = gate(registry, settings())
    verdict = g.review(request(nse_equity()), "zerodha", entry=True)
    assert (
        not verdict.ok
        and "Algo-ID" in verdict.violations[0]
        and "compliance.india.algo_ids" in verdict.violations[0]
    )
    specific, _, _ = gate(registry, settings(india={"algo_ids": {"trend": "ALGO-T-1"}}))
    ok = specific.review(request(nse_equity()), "zerodha", entry=True)
    assert ok.ok and ok.tags == {"algo_id": "ALGO-T-1"}
    assert not specific.review(
        request(nse_equity(), strategy="other"), "zerodha", entry=True
    ).ok  # another strategy is not covered
    wildcard, _, _ = gate(registry, settings(india={"algo_ids": {"*": "ALGO-ALL"}}))
    assert wildcard.review(
        request(nse_equity(), strategy="anything"), "zerodha", entry=True
    ).tags == {"algo_id": "ALGO-ALL"}
    optional, _, _ = gate(registry, settings(india={"require_algo_id": False}))
    assert optional.review(request(nse_equity()), "zerodha", entry=True).ok


def test_orders_per_second_stay_below_the_self_registration_threshold(
    registry: RulePackRegistry,
) -> None:
    g, _, clock = gate(registry, settings(india={"algo_ids": {"*": "A"}, "ops_per_second": 3}))
    results = [g.review(request(nse_equity(), n=i), "zerodha", entry=True).ok for i in range(5)]
    assert results == [True, True, True, False, False]
    clock.advance(timedelta(seconds=1))
    assert g.review(request(nse_equity(), n=9), "zerodha", entry=True).ok  # a new second
    with pytest.raises(ValueError):
        settings(
            india={"ops_per_second": 10}
        )  # the threshold itself needs registration: not configurable up to it
    assert settings().india.ops_per_second == 8


def test_exits_are_never_blocked_only_reported(registry: RulePackRegistry) -> None:
    g, alerts, _ = gate(
        registry, settings(india={"ops_per_second": 1})
    )  # no Algo-ID recorded and a 1/s limit
    for i in range(4):
        verdict = g.review(
            request(nse_equity(), reduce_only=True, side=Side.SELL, n=i), "zerodha", entry=False
        )
        assert verdict.ok
    assert alerts and all(code == "compliance.exit_not_blocked" for code, _ in alerts)


def test_the_ops_cap_is_written_into_the_signed_limits_for_india_and_never_loosens_them() -> None:
    limits = profile_limits("balanced")
    capped = apply_jurisdiction_defaults(limits, "IN", settings())
    assert capped.jurisdiction_ops_cap == 8 and limits.jurisdiction_ops_cap is None
    by_broker = apply_jurisdiction_defaults(limits, None, settings(), adapters=("zerodha",))
    assert by_broker.jurisdiction_ops_cap == 8
    tighter = limits.model_copy(update={"jurisdiction_ops_cap": 3})
    assert apply_jurisdiction_defaults(tighter, "IN", settings()).jurisdiction_ops_cap == 3
    assert apply_jurisdiction_defaults(limits, "US", settings()).jurisdiction_ops_cap is None


# ------------------------------------------------------------------------- US
def test_margin_entries_need_the_minimum_equity_under_the_intraday_margin_standard(
    registry: RulePackRegistry,
) -> None:
    low, _, _ = gate(registry, settings(), equity=Money.of("1500", "USD"))
    margin = request(aapl(), product=ProductType.MARGIN)
    assert (
        not low.review(margin, "alpaca", entry=True).ok
        and "2000" in low.review(margin, "alpaca", entry=True).violations[0]
    )
    assert low.review(
        request(aapl()), "alpaca", entry=True
    ).ok  # a cash purchase needs no margin equity
    enough, _, _ = gate(registry, settings(), equity=Money.of("2000", "USD"))
    assert enough.review(margin, "alpaca", entry=True).ok
    unknown, _, _ = gate(registry, settings(), equity=None)
    assert "unknown" in unknown.review(margin, "alpaca", entry=True).violations[0]  # fail closed
    custom, _, _ = gate(
        registry, settings(us={"min_margin_equity": "5000"}), equity=Money.of("3000", "USD")
    )
    assert not custom.review(margin, "alpaca", entry=True).ok
    exits, _, _ = gate(registry, settings(), equity=Money.of("10", "USD"))
    assert exits.review(
        request(aapl(), product=ProductType.MARGIN, reduce_only=True, side=Side.SELL),
        "alpaca",
        entry=False,
    ).ok


def test_the_legacy_day_trader_rule_is_opt_in_and_counts_same_day_round_trips(
    registry: RulePackRegistry,
) -> None:
    def day_trade(i: int) -> Any:
        t = trade(day=0, pnl="5", market="XNAS", instrument="XNAS:AAPL")
        opened = NOW - timedelta(days=i + 1, hours=1)
        return t.model_copy(
            update={
                "entry_fill_ts": opened,
                "closed_at": opened + timedelta(hours=2),
                "signal_ts": opened,
                "order_ts": opened,
            }
        )

    def overnight() -> Any:
        t = trade(day=0, pnl="5", market="XNAS", instrument="XNAS:AAPL")
        opened = NOW - timedelta(days=3)
        return t.model_copy(
            update={
                "entry_fill_ts": opened,
                "closed_at": opened + timedelta(days=1),
                "signal_ts": opened,
                "order_ts": opened,
            }
        )

    three = lambda since: [day_trade(0), day_trade(1), day_trade(2)]  # noqa: E731
    margin = request(aapl(), product=ProductType.MARGIN)
    off, _, _ = gate(registry, settings(), equity=Money.of("10000", "USD"), trades=three)
    assert off.review(margin, "alpaca", entry=True).ok  # the new standard has no day-trade count
    on, _, _ = gate(
        registry, settings(us={"legacy_pdt": True}), equity=Money.of("10000", "USD"), trades=three
    )
    assert "3 day trades" in on.review(margin, "alpaca", entry=True).violations[0]
    rich, _, _ = gate(
        registry, settings(us={"legacy_pdt": True}), equity=Money.of("30000", "USD"), trades=three
    )
    assert rich.review(margin, "alpaca", entry=True).ok
    swing, _, _ = gate(
        registry,
        settings(us={"legacy_pdt": True}),
        equity=Money.of("10000", "USD"),
        trades=lambda since: [overnight(), overnight(), overnight(), day_trade(0)],
    )
    assert swing.review(margin, "alpaca", entry=True).ok  # overnight holds are not day trades


# ------------------------------------------------------------------------- EU / UK
def test_the_product_blocklist_and_broker_rejects_block_retail_entries(
    registry: RulePackRegistry, paper_journal: Journal
) -> None:
    cfg = settings(eu_uk={"product_blocklist": ["AAPL"]})
    g, _, _ = gate(registry, cfg)
    assert "blocklist" in g.review(request(aapl()), "ibkr", entry=True).violations[0]
    assert g.review(
        request(aapl(), reduce_only=True, side=Side.SELL), "ibkr", entry=False
    ).ok  # never blocks an exit

    state = ComplianceState(paper_journal)
    learning, alerts, _ = gate(registry, settings(), state=state)
    assert learning.review(request(aapl()), "ibkr", entry=True).ok
    learning.on_reject(
        request(aapl()),
        "Order rejected: product not eligible for retail clients (no KID available)",
    )
    assert (
        "not available to retail"
        in learning.review(request(aapl()), "ibkr", entry=True).violations[0]
    )
    assert alerts and alerts[0][0] == "compliance.product_blocked"
    learning.on_reject(request(aapl()), "insufficient funds")  # an unrelated reject changes nothing
    assert ComplianceState(paper_journal).reason("XNAS:AAPL") is not None  # a restart remembers
    assert state.unblock("XNAS:AAPL") and not state.unblock("XNAS:AAPL")
    assert ComplianceState(paper_journal).blocked == {}


# ------------------------------------------------------------------------- restricted markets
def test_markets_without_day_trading_are_refused_unless_enabled_and_carry_daily_limits(
    registry: RulePackRegistry,
) -> None:
    pack = registry.pack_for_exchange("XSHG")
    assert (
        isinstance(pack, DataDrivenRulePack)
        and not pack.day_trading_allowed("XSHG")
        and registry.pack_for_exchange("XNAS").day_trading_allowed("XNAS")  # type: ignore[attr-defined]
    )
    g, _, _ = gate(registry, settings())
    verdict = g.review(request(china()), "ibkr", entry=True)
    assert not verdict.ok and "prohibits day trading" in verdict.violations[0]
    enabled, _, _ = gate(registry, settings(restricted={"allow": ["XSHG"]}))
    assert enabled.review(request(china()), "ibkr", entry=True).ok
    assert g.review(request(china(), reduce_only=True, side=Side.SELL), "ibkr", entry=False).ok
    band = pack.price_band(china(), MarketState(as_of=NOW, prev_close=D(100)))
    assert (
        band is not None and band.lower == D(90) and band.upper == D(110)
    )  # the venue's own 10 % daily limit
    assert pack.short_sale_rule("XSHG", AssetClass.EQUITY).value == "not_allowed"


def test_a_gate_that_cannot_decide_is_not_a_license_to_trade(registry: RulePackRegistry) -> None:
    def broken_equity(adapter: str) -> Money:
        raise RuntimeError("accounts unavailable")

    g = ComplianceGate(settings(), registry, FixedClock(NOW), equity=broken_equity)
    with pytest.raises(RuntimeError):
        g.review(
            request(aapl(), product=ProductType.MARGIN), "alpaca", entry=True
        )  # the OMS turns this into a refusal (test_oms_integration)


def test_each_indian_account_keeps_its_own_algo_id_and_its_own_order_rate(
    registry: RulePackRegistry,
) -> None:
    cfg = settings(
        india={
            "algo_ids": {"*": "SHARED"},
            "account_algo_ids": {"zerodha": {"trend": "Z-1"}, "dhan": {"*": "D-1"}},
            "ops_per_second": 2,
        }
    )
    g, _, _ = gate(registry, cfg)
    assert g.review(request(nse_equity(), n=1), "zerodha", entry=True).tags == {"algo_id": "Z-1"}
    assert g.review(request(nse_equity(), n=2), "dhan", entry=True).tags == {"algo_id": "D-1"}
    assert g.review(request(nse_equity(), n=3), "third", entry=True).tags == {"algo_id": "SHARED"}
    # the rate is counted per account: one account at its limit is not hidden by another's headroom, and does not use it up
    g2, _, _ = gate(registry, settings(india={"algo_ids": {"*": "A"}, "ops_per_second": 2}))
    assert [g2.review(request(nse_equity(), n=i), "zerodha", entry=True).ok for i in range(3)] == [
        True,
        True,
        False,
    ]
    assert g2.review(request(nse_equity(), n=7), "dhan", entry=True).ok
    breach = g2.review(request(nse_equity(), n=8), "zerodha", entry=True)
    assert not breach.ok and "at zerodha" in breach.violations[0]

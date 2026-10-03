"""The same inputs always produce the same decision."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from bot.markets import RulePackRegistry
from bot.risk.decision import Decision
from tests.risk.harness import Harness


def fingerprint(d: Decision) -> tuple[object, ...]:
    orders = tuple(
        (
            a.request.model_dump(exclude={"client_order_id"}),
            a.stop_price,
            a.kind,
            a.risk_amount,
            a.requires_slicing,
        )
        for a in d.approved_orders
    )
    return (
        d.approved,
        d.reason,
        d.rejected_by,
        d.fault,
        tuple((c.name, c.outcome, c.reason, tuple(sorted(c.details.items()))) for c in d.checks),
        d.sizing.breakdown if d.sizing else None,
        orders,
        d.limits_sha256,
    )


def run_sequence(tmp: Path, registry: RulePackRegistry) -> list[tuple[object, ...]]:
    h = Harness(tmp, registry)
    from datetime import timedelta
    from decimal import Decimal as D

    from tests.risk.harness import NOW

    # identifiers are inputs too: fix them so two runs receive exactly the same signals
    signals = [
        h.signal(signal_id="S1"),
        h.signal(signal_id="S1"),
        h.signal(signal_id="S2", strategy_id="b", stop_price=D("175.35")),
        h.signal(signal_id="S3", stop_price=D("189.30")),
        h.signal(signal_id="S4", strategy_id="c", entry_price=D("189.355")),
    ]
    out = []
    for i, sig in enumerate(signals):
        h.at(NOW + timedelta(milliseconds=100 * i))
        out.append(fingerprint(h.evaluate(sig, h.ctx(volatility_percentile=D(40 + 20 * i)))))
    h.journal.dispose()
    return out


def test_same_inputs_same_decisions(tmp_path: Path, registry: RulePackRegistry) -> None:
    first = run_sequence(tmp_path / "a", registry)
    second = run_sequence(tmp_path / "b", registry)
    assert first == second
    assert [f[0] for f in first] == [
        True,
        False,
        True,
        False,
        False,
    ]  # approve, duplicate, ..., sanity


def test_repeated_evaluation_of_a_rejection_is_stable(
    tmp_path: Path, registry: RulePackRegistry
) -> None:
    h = Harness(tmp_path, registry)
    from decimal import Decimal as D

    sig = h.signal(signal_id="S9", stop_price=D("170"))
    results = {fingerprint(h.evaluate(sig, h.ctx())) for _ in range(20)}
    assert len(results) == 1
    assert date(2026, 10, 1) == h.clock.now().date()
    h.journal.dispose()

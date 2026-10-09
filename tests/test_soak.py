"""The soak harness: its statistics are sound, its verdict fails on real problems, and a short soak of the whole bot passes."""

from __future__ import annotations

import json
import random
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from tools import soak
from tools.soak import MB, Sample, evaluate, judge_trend, mann_kendall_z, theil_sen_slope


def samples(n: int = 120, **over: object) -> list[Sample]:
    rng = random.Random(3)
    base = Sample(
        t=0, rss=200 * MB, cpu=0, fds=11, threads=2, tasks=20, objects=200_000, events=10, db_bytes=1_000_000,
        positions=2, unprotected=0, unreconciled=0, crashes=0, restarts=0,
    )  # fmt: skip
    out = []
    for i in range(n):
        out.append(
            replace(
                base,
                t=float(i),
                rss=int(200 * MB + rng.gauss(0, 2 * MB)),
                cpu=i * 0.1,
                events=10 + i * 3,
                db_bytes=1_000_000 + i * 900,
                **over,
            )  # type: ignore[arg-type]
        )
    return out


# ------------------------------------------------------------------------------ statistics
def test_theil_sen_recovers_a_slope_despite_outliers() -> None:
    xs = list(range(50))
    ys = [2.0 * x + 1 for x in xs]
    ys[10], ys[40] = 500.0, -500.0
    assert theil_sen_slope(xs, ys) == pytest.approx(2.0, abs=0.05)


def test_mann_kendall_sees_a_trend_and_not_noise() -> None:
    rng = random.Random(1)
    assert mann_kendall_z([i + rng.gauss(0, 3) for i in range(100)]) > 5
    assert mann_kendall_z([-i + rng.gauss(0, 3) for i in range(100)]) < -5
    assert abs(mann_kendall_z([rng.gauss(0, 1) for _ in range(100)])) < 2.58
    assert mann_kendall_z([5.0] * 50) == 0.0 and mann_kendall_z([1, 2, 3]) == 0.0


def test_a_flat_series_with_noise_is_not_a_leak() -> None:
    rng = random.Random(5)
    t = [float(i) for i in range(400)]
    result = judge_trend("mem", t, [200 * MB + rng.gauss(0, 3 * MB) for _ in t], min_growth=25 * MB)
    assert result.ok


def test_a_steady_leak_is_caught() -> None:
    rng = random.Random(5)
    t = [float(i) for i in range(400)]
    leak = [200 * MB + i * 0.5 * MB + rng.gauss(0, 3 * MB) for i in range(400)]
    result = judge_trend("mem", t, leak, min_growth=25 * MB)
    assert not result.ok and result.slope_per_day > 0 and result.z > 2.58


def test_a_one_off_step_or_a_tiny_creep_is_not_called_a_leak() -> None:
    t = [float(i) for i in range(400)]
    step = [200 * MB if i < 200 else 215 * MB for i in range(400)]  # below the allowed growth
    assert judge_trend("mem", t, step, min_growth=25 * MB).ok
    creep = [200 * MB + i * 1000 for i in range(400)]  # a trend, but 0.4 MB in total
    assert judge_trend("mem", t, creep, min_growth=25 * MB).ok


def test_the_warm_up_is_excluded() -> None:
    t = [float(i) for i in range(200)]
    warm = [
        100 * MB + min(i, 40) * 5 * MB for i in range(200)
    ]  # grows for the first 20 % then stays flat
    assert judge_trend("mem", t, warm, min_growth=25 * MB).ok


# ------------------------------------------------------------------------------ the verdict
def test_a_healthy_run_passes() -> None:
    verdict = evaluate(samples(), trades=40)
    assert verdict.passed, verdict.as_text()


def test_a_run_with_no_trading_cannot_pass() -> None:
    assert not evaluate(samples(), trades=0).passed
    assert not evaluate(samples(positions=0), trades=5).passed


def test_a_memory_leak_fails_the_run() -> None:
    leaky = [replace(s, rss=s.rss + int(s.t * 0.5 * MB)) for s in samples(400)]
    verdict = evaluate(leaky, trades=10)
    assert not verdict.passed and "memory" in " ".join(n for n, ok, _ in verdict.checks if not ok)


@pytest.mark.parametrize("field", ["fds", "threads", "tasks"])
def test_growth_in_handles_threads_or_tasks_fails_the_run(field: str) -> None:
    base = samples(400)
    grown = [replace(s, **{field: getattr(s, field) + int(s.t)}) for s in base]
    assert not evaluate(grown, trades=10).passed


def test_a_position_without_a_stop_beyond_the_grace_period_fails() -> None:
    bad = [replace(s, unprotected=1) if 20 <= s.t <= 80 else s for s in samples()]
    verdict = evaluate(bad, trades=10, grace_seconds=30)
    assert not verdict.passed and any("unprotected" in n and not ok for n, ok, _ in verdict.checks)
    brief = [replace(s, unprotected=1) if 20 <= s.t <= 25 else s for s in samples()]
    assert evaluate(
        brief, trades=10, grace_seconds=30
    ).passed  # the normal moment between fill and stop


def test_unreconciled_state_beyond_the_grace_period_fails() -> None:
    bad = [replace(s, unreconciled=1) if s.t >= 40 else s for s in samples()]
    assert not evaluate(bad, trades=10, grace_seconds=30).passed


def test_a_final_disagreement_with_a_broker_or_a_crash_fails() -> None:
    assert not evaluate(samples(), trades=10, final_mismatches=1).passed
    crashed = [replace(s, crashes=1) if s.t > 50 else s for s in samples()]
    assert not evaluate(crashed, trades=10).passed


def test_too_few_samples_is_a_failure_not_a_pass() -> None:
    assert not evaluate(samples(1), trades=1).passed


def test_samples_round_trip_through_the_jsonl_file(tmp_path: Path) -> None:
    path = tmp_path / "samples.jsonl"
    original = samples(30)
    path.write_text("\n".join(json.dumps(asdict(s)) for s in original))
    assert soak.load_samples(path) == original
    assert soak.main(["evaluate", "--samples", str(path)]) in (0, 1)


# ------------------------------------------------------------------------------ the real thing
async def test_a_short_soak_of_the_whole_bot_across_four_adapters_passes(tmp_path: Path) -> None:
    """Real composition root, four paper adapters, trading throughout, one connection drop: the invariants hold."""
    result = await soak.run_soak(
        25,
        out=tmp_path / "soak",
        sample_every=0.5,
        bar_seconds=0.4,
        chaos_every=9,
        adapters=4,
        per_adapter=2,
        grace_seconds=75,
    )
    text = result.report()
    assert result.verdict.passed, text
    assert result.trades > 0 and result.chaos_events >= 1
    assert len(soak.load_samples(tmp_path / "soak" / "samples.jsonl")) == len(result.samples) >= 20
    assert (tmp_path / "soak" / "soak-report.txt").read_text().startswith("SOAK PASSED")
    assert {"kite", "ibkr", "alpaca", "ccxt"} == set(soak.LABELS)


async def test_the_final_book_check_reads_the_brokers_positions_correctly() -> None:
    """The check crashed (``Position`` has ``.instrument``, not ``.instrument_key``) whenever a position was open at the end of a run."""
    from decimal import Decimal as D  # noqa: PLC0415
    from types import SimpleNamespace  # noqa: PLC0415

    class Broker:
        connected = True

        def __init__(self, held: str) -> None:
            self.held = D(held)

        async def positions(self) -> list[object]:
            return [
                SimpleNamespace(instrument=SimpleNamespace(key="CRYPTO:K-USDT"), quantity=self.held)
            ]

    def world(broker_qty: str, our_qty: str) -> object:
        oms = SimpleNamespace(
            positions=lambda label: [
                SimpleNamespace(instrument_key="CRYPTO:K-USDT", quantity=D(our_qty))
            ]
        )
        return SimpleNamespace(brokers={"kite": Broker(broker_qty)}, app=SimpleNamespace(oms=oms))

    assert await soak._final_mismatches(world("5", "5")) == 0  # type: ignore[arg-type]  # noqa: SLF001
    assert await soak._final_mismatches(world("5", "3")) == 1  # type: ignore[arg-type]  # noqa: SLF001


# ---------------------------------------------------------------------------- BUG-050: where virtual time starts
def test_bug_050_a_real_time_soak_starts_virtual_time_near_now_whatever_its_length(
    tmp_path: Path,
) -> None:
    """The bot reads only the last five days of bars, so a 14-day run must not start its bars 14 days back."""
    from datetime import UTC, datetime, timedelta  # noqa: PLC0415

    expected = (
        int(14 * 24 * 3600 / 60) + 50
    )  # fourteen days of one-minute bars, one per real minute
    world = soak._build(  # noqa: SLF001
        tmp_path, seed=1, bar_seconds=60.0, expected_bars=expected, adapters=1, per_adapter=1
    )
    assert datetime.now(UTC) - world.virtual_now < timedelta(days=1)


def test_bug_050_an_accelerated_soak_the_bot_could_not_read_is_refused_up_front(
    tmp_path: Path,
) -> None:
    """Ten days of virtual bars start ten days back: outside the bot's poll window, so nothing would trade."""
    with pytest.raises(ValueError, match="bar-seconds"):
        soak._build(  # noqa: SLF001
            tmp_path, seed=1, bar_seconds=0.5, expected_bars=14_450, adapters=1, per_adapter=1
        )


def test_bug_051_the_soak_never_runs_a_slower_oms_cycle_than_production(tmp_path: Path) -> None:
    world = soak._build(  # noqa: SLF001
        tmp_path, seed=1, bar_seconds=60.0, expected_bars=200, adapters=1, per_adapter=1
    )
    assert world.app.oms.config.reconcile_interval.total_seconds() <= 45


def test_the_soak_strategy_cannot_be_paused_by_the_consecutive_loss_breaker(tmp_path: Path) -> None:
    """The first Task 7 soak went idle nine minutes in: four losses on a random walk paused its only strategy."""
    world = soak._build(  # noqa: SLF001
        tmp_path, seed=1, bar_seconds=60.0, expected_bars=200, adapters=1, per_adapter=1
    )
    assert world.app.system.effective_limits().consecutive_loss_limit >= 1_000_000

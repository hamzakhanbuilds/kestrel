"""Soak harness: run the whole bot in PAPER across four adapters for as long as you like, and decide pass or fail from evidence.

    python tools/soak.py run --seconds 120 --out soak-short        # the short soak (CI and a first check)
    python tools/soak.py run --hours 336 --out soak-14d            # the full 14 days (the seller runs this once before selling)
    python tools/soak.py evaluate --samples soak-14d/samples.jsonl # re-judge a run from its samples

What it runs: the real composition root (``build_app``: Risk Engine, OMS, protection manager, supervisor, feeds, reconciliation) with
four paper adapters labelled like real ones (``kite``, ``ibkr``, ``alpaca``, ``ccxt``), a strategy that opens and closes positions on a
cycle, a random-walk market feed and 24-hour instruments, so something is always happening.  ``--chaos-every N`` drops one adapter's
connection every N seconds to exercise reconnection and catch-up.

What it measures (one JSON line per sample in ``samples.jsonl``, written as it goes so a 14-day run can be inspected live): resident
memory, CPU seconds, open file handles, threads, asyncio tasks, Python object count, journal events, database size, open positions,
positions without a protective stop, unreconciled adapters, and supervisor crashes.

**Pass** needs all of: no upward trend in memory, file handles, threads or asyncio tasks (a robust Theil-Sen slope, a Mann-Kendall
significance test, and a projected growth that matters, after a warm-up); zero positions left without a stop beyond the grace period;
zero unreconciled adapters beyond the grace period; a final check that the OMS and every broker agree on every position; and zero
supervisor crashes.  The report states each result and the numbers behind it.

Notes.  The paper simulator keeps an audit list of its calls for tests; the driver trims it so it cannot masquerade as a leak in the bot.
The database is append-only by design: its growth is reported (bytes per event, per day) and judged against the disk preflight, not
counted as a leak.  Running against a seller's own broker *paper* accounts instead of the simulator needs only a config and the
``evaluate`` command: the samples are the same, taken from ``bot status`` and the process (see ``docs/soak.md``).
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------------- measurements


def rss_bytes() -> int:
    """Resident memory of this process now (not the peak)."""
    statm = Path("/proc/self/statm")
    if statm.exists():
        return int(statm.read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    out = subprocess.run(
        ["ps", "-o", "rss=", "-p", str(os.getpid())],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    return int(out.stdout.strip() or 0) * 1024


def open_fds() -> int:
    for folder in ("/proc/self/fd", "/dev/fd"):
        if os.path.isdir(folder):
            return len(os.listdir(folder))
    return -1


@dataclass(frozen=True)
class Sample:
    t: float  # seconds since the start of the run
    rss: int
    cpu: float
    fds: int
    threads: int
    tasks: int
    objects: int
    events: int
    db_bytes: int
    positions: int
    unprotected: int
    unreconciled: int
    crashes: int
    restarts: int


# ---------------------------------------------------------------------------------- statistics


def theil_sen_slope(xs: Sequence[float], ys: Sequence[float]) -> float:
    """Median of all pairwise slopes: robust against spikes and the odd collection pause."""
    slopes = [
        (ys[j] - ys[i]) / (xs[j] - xs[i])
        for i in range(len(xs))
        for j in range(i + 1, len(xs))
        if xs[j] != xs[i]
    ]
    return statistics.median(slopes) if slopes else 0.0


def mann_kendall_z(ys: Sequence[float]) -> float:
    """Mann-Kendall trend statistic as a z-score (positive means rising); ties are handled."""
    n = len(ys)
    if n < 8:
        return 0.0
    s = 0
    for i in range(n - 1):
        for j in range(i + 1, n):
            s += (ys[j] > ys[i]) - (ys[j] < ys[i])
    counts: dict[float, int] = {}
    for y in ys:
        counts[y] = counts.get(y, 0) + 1
    variance = (
        n * (n - 1) * (2 * n + 5) - sum(c * (c - 1) * (2 * c + 5) for c in counts.values())
    ) / 18
    if variance <= 0:
        return 0.0
    if s > 0:
        return (s - 1) / math.sqrt(variance)
    if s < 0:
        return (s + 1) / math.sqrt(variance)
    return 0.0


def downsample(
    xs: Sequence[float], ys: Sequence[float], limit: int = 300
) -> tuple[list[float], list[float]]:
    """Per-bucket medians so a 14-day run (thousands of samples) stays cheap and spikes do not dominate."""
    if len(xs) <= limit:
        return list(xs), list(ys)
    size = math.ceil(len(xs) / limit)
    bx, by = [], []
    for i in range(0, len(xs), size):
        bx.append(statistics.median(xs[i : i + size]))
        by.append(statistics.median(ys[i : i + size]))
    return bx, by


@dataclass(frozen=True)
class TrendResult:
    name: str
    ok: bool
    slope_per_day: float
    projected_growth: float  # over the whole measured window
    z: float
    baseline: float
    allowed: float
    detail: str


def judge_trend(
    name: str,
    times: Sequence[float],
    values: Sequence[float],
    *,
    warmup: float = 0.2,
    min_growth: float,
    max_growth_fraction: float = 0.10,
    z_limit: float = 2.58,
) -> TrendResult:
    start = int(len(times) * warmup)
    xs, ys = downsample(times[start:], values[start:])
    if len(xs) < 8:
        return TrendResult(
            name,
            True,
            0.0,
            0.0,
            0.0,
            float(values[-1]) if values else 0.0,
            min_growth,
            "too few samples after the warm-up to judge a trend",
        )
    baseline = float(statistics.median(ys[: max(3, len(ys) // 5)]))
    slope = theil_sen_slope(xs, ys)
    window = xs[-1] - xs[0]
    projected = slope * window
    z = mann_kendall_z(ys)
    allowed = max(min_growth, max_growth_fraction * abs(baseline))
    ok = not (z >= z_limit and projected > allowed)
    detail = (
        f"slope {slope * 86400:+.3g}/day, projected {projected:+.3g} over {window:.0f}s (allowed {allowed:.3g}), "
        f"trend z={z:.2f}, baseline {baseline:.3g}"
    )
    return TrendResult(name, ok, slope * 86400, projected, z, baseline, allowed, detail)


@dataclass
class Verdict:
    passed: bool
    checks: list[tuple[str, bool, str]] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str) -> None:
        self.checks.append((name, ok, detail))
        self.passed = self.passed and ok

    def as_text(self) -> str:
        lines = [f"SOAK {'PASSED' if self.passed else 'FAILED'}"]
        lines += [
            f"  [{'ok' if ok else 'FAIL'}] {name}: {detail}" for name, ok, detail in self.checks
        ]
        return "\n".join(lines)


MB = 1024 * 1024


def evaluate(
    samples: Sequence[Sample],
    *,
    final_mismatches: int = 0,
    grace_seconds: float = 30.0,
    trades: int | None = None,
) -> Verdict:
    verdict = Verdict(True)
    if len(samples) < 2:
        verdict.add("samples", False, f"only {len(samples)} sample(s): nothing to judge")
        return verdict
    if trades is not None:
        verdict.add(
            "the bot was actually trading during the run",
            trades > 0,
            f"{trades} closed trade(s): a soak with no activity proves nothing",
        )
    verdict.add(
        "positions were opened during the run",
        max(s.positions for s in samples) > 0,
        f"up to {max(s.positions for s in samples)} open at once",
    )
    t = [s.t for s in samples]
    for name, values, floor in (
        ("memory (resident, bytes)", [float(s.rss) for s in samples], 25 * MB),
        ("open file handles", [float(s.fds) for s in samples], 20),
        ("threads", [float(s.threads) for s in samples], 5),
        ("asyncio tasks", [float(s.tasks) for s in samples], 50),
    ):
        result = judge_trend(name, t, values, min_growth=floor)
        verdict.add(f"no growth trend in {name}", result.ok, result.detail)
    verdict.add(
        "python objects (informational)",
        True,
        judge_trend("objects", t, [float(s.objects) for s in samples], min_growth=1e9).detail,
    )

    def longest_run(values: Sequence[int]) -> float:
        """Seconds the condition stayed true without a break."""
        best, start = 0.0, None
        for s, v in zip(samples, values, strict=True):
            if v > 0:
                start = s.t if start is None else start
                best = max(best, s.t - start)
            else:
                start = None
        return best

    unprotected = longest_run([s.unprotected for s in samples])
    verdict.add(
        "zero unprotected positions beyond the grace period",
        unprotected <= grace_seconds,
        f"longest stretch {unprotected:.0f}s (grace {grace_seconds:.0f}s)",
    )
    unreconciled = longest_run([s.unreconciled for s in samples])
    verdict.add(
        "zero unreconciled state beyond the grace period",
        unreconciled <= grace_seconds,
        f"longest stretch {unreconciled:.0f}s (grace {grace_seconds:.0f}s)",
    )
    verdict.add(
        "OMS and brokers agree on every position at the end",
        final_mismatches == 0,
        f"{final_mismatches} mismatch(es)",
    )
    crashes = max(s.crashes for s in samples)
    verdict.add(
        "no supervised task crashed",
        crashes == 0,
        f"{crashes} crash(es), {max(s.restarts for s in samples)} restart(s)",
    )
    first, last = samples[0], samples[-1]
    elapsed = max(1.0, last.t - first.t)
    per_event = (last.db_bytes - first.db_bytes) / max(1, last.events - first.events)
    verdict.add(
        "database growth reported (judged by the disk preflight, not a leak)",
        True,
        f"{last.events - first.events} events, {per_event:.0f} bytes/event, {(last.db_bytes - first.db_bytes) / elapsed * 86400 / MB:.1f} MB/day, CPU {(last.cpu - first.cpu) / elapsed * 100:.1f}% of one core",
    )
    return verdict


def load_samples(path: Path) -> list[Sample]:
    return [
        Sample(**json.loads(line))
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ---------------------------------------------------------------------------------- the simulated world

LABELS = ("kite", "ibkr", "alpaca", "ccxt")
POLL_WINDOW = timedelta(days=5)  # bot.runtime.feeds.poll_bars reads this much history


@dataclass
class World:
    app: Any
    brokers: dict[str, Any]
    keys: dict[str, list[str]]
    prices: dict[str, D]
    anchors: dict[str, D]
    rng: random.Random
    bar_seconds: float
    quote_seconds: float
    virtual_now: datetime
    chaos: list[str] = field(default_factory=list)


def _write_soak_limits(path: Path) -> None:
    """The synthetic strategy trades a random walk and loses often.  The consecutive-loss breaker (working as designed
    since BUG-040) paused it for the day after 4 losses nine minutes into the first Task 7 run, leaving 110 minutes idle.
    A soak measures resources under load, so that one breaker is set out of reach; the loss-percentage halts stay."""
    from bot.risk.ceilings import SellerCeilings
    from bot.risk.keys import StaticKeyProvider
    from bot.risk.limits import profile_limits
    from bot.risk.signing import write_signed_limits

    write_signed_limits(
        profile_limits("balanced").model_copy(update={"consecutive_loss_limit": 1_000_000}),
        path,
        StaticKeyProvider(b"L" * 32),
        SellerCeilings.product_maximums(),
    )


def _build(
    tmp: Path, *, seed: int, bar_seconds: float, expected_bars: int, adapters: int, per_adapter: int
) -> World:
    from bot.brokers.paper import PaperBroker
    from bot.core.clock import ClockCheck, SystemClock
    from bot.core.config import load_config
    from bot.core.enums import AssetClass, Timeframe
    from bot.core.instruments import Instrument, InstrumentSpec
    from bot.core.market import Bar
    from bot.core.ticks import TickTable
    from bot.interfaces.auth import MemoryTotpSecrets
    from bot.oms import OmsConfig
    from bot.risk.keys import StaticKeyProvider
    from bot.runtime.app import build_app
    from bot.runtime.runner import StrategyBinding

    rng = random.Random(seed)
    clock = SystemClock()
    labels = list(LABELS[:adapters]) + [f"extra{i}" for i in range(max(0, adapters - len(LABELS)))]
    brokers: dict[str, PaperBroker] = {}
    keys: dict[str, list[str]] = {}
    prices: dict[str, D] = {}
    anchors: dict[str, D] = {}
    specs: dict[str, InstrumentSpec] = {}
    for label in labels:
        symbols = [f"{label[:3].upper()}{i}-USDT" for i in range(per_adapter)]
        keys[label] = [f"CRYPTO:{s}" for s in symbols]
        adapter_specs = {}
        for s in symbols:
            spec = InstrumentSpec(
                instrument=Instrument(
                    symbol=s, exchange="CRYPTO", asset_class=AssetClass.CRYPTO, currency="USDT"
                ),
                lot_size=D("0.001"),
                qty_step=D("0.001"),
                tick_table=TickTable.flat("0.01"),
                allows_fractional=True,
                allows_short=True,
            )
            adapter_specs[spec.key] = spec
            specs[spec.key] = spec
            prices[spec.key] = anchors[spec.key] = D(100 + rng.randint(0, 900))
        brokers[label] = PaperBroker(
            name=label,
            currency="USDT",
            starting_cash=D(1_000_000),
            clock=clock,
            specs=adapter_specs,
        )

    # The soak measures resources, not event data: give it a calendar that covers the run, so a soak
    # started after the bundled calendar's end still trades (the Risk Engine refuses entries otherwise).
    (tmp / "data").mkdir(parents=True, exist_ok=True)
    until = (clock.now() + timedelta(days=400)).date().isoformat()
    (tmp / "data" / "events.yaml").write_text(
        f"valid_until: '{until}'\nevents: []\n", encoding="utf-8"
    )
    config = load_config(
        env={},
        overrides={
            "data_dir": str(tmp / "data"),
            "mode": "paper",
            "base_currency": "USDT",
            "brokers": [
                {"name": label, "adapter": "paper", "instruments": keys[label]} for label in labels
            ],
            "strategies": [],
        },
    )
    _write_soak_limits(tmp / "data" / "risk_limits.yaml")
    app = build_app(
        config,
        clock=clock,
        adapters=dict(brokers),
        limits_keys=StaticKeyProvider(b"L" * 32),
        token_keys=StaticKeyProvider(b"T" * 32),
        totp_secrets=MemoryTotpSecrets(),
        ntp=lambda servers, drift: ClockCheck(True, D(2), "soak", D(500), "ok"),
        oms_config=OmsConfig(
            # never slower than production (45 s): a slower cycle hides timing bugs such as BUG-051
            reconcile_interval=timedelta(seconds=min(45.0, max(2.0, bar_seconds * 4)))
        ),
    )
    app.warmup_seconds, app.bar_poll_seconds = 2.0, max(0.05, bar_seconds / 4)

    # history that is already complete: virtual time starts far enough in the past that every bar the run adds has finished
    # Virtual time runs 60 / bar_seconds times faster than real time, so a run of N bars must start far enough back
    # that every bar it adds has finished.  At one real minute per bar there is no such lead.  The bot reads only the
    # last POLL_WINDOW of bars, so a lead beyond that would deliver nothing (BUG-050): refuse it instead.
    lead = timedelta(minutes=400 + int(expected_bars * max(0.0, 1 - bar_seconds / 60)))
    if lead > POLL_WINDOW - timedelta(days=1):
        raise ValueError(
            f"this run needs {lead.days} days of virtual history, but the bot reads only the last "
            f"{POLL_WINDOW.days} days of bars, so it would trade nothing: raise --bar-seconds or shorten the run"
        )
    virtual_start = clock.now() - lead
    virtual_start_for_run = virtual_start
    for label in labels:
        for key in keys[label]:
            ts = virtual_start
            px = prices[key]
            for _ in range(300):  # enough history for ATR and the like
                px = _step(px, anchors[key], rng)
                brokers[label].history_bars.setdefault(key, []).append(
                    _bar(Bar, Timeframe, key, px, ts)
                )
                ts += timedelta(minutes=1)
            prices[key] = px
            virtual_start_for_run = ts
    strategy = _strategy()()
    for label in labels:
        app.runner.bindings.append(StrategyBinding(strategy, tuple(keys[label]), label))
        _assign(app, label, strategy.id)
        app.timeframes[label].add(Timeframe.M1)
    return World(
        app, dict(brokers), keys, prices, anchors, rng, bar_seconds, 0.2, virtual_start_for_run
    )


def _step(px: D, anchor: D, rng: random.Random) -> D:
    """One bar of a mean-reverting random walk (volatile enough to be realistic, bounded so a 14-day run stays sane)."""
    return max(D(1), px + (anchor - px) * D("0.05") + px * D(str(rng.gauss(0, 0.008))))


def _bar(bar_cls: Any, tf_cls: Any, key: str, px: D, ts: datetime) -> Any:
    spread = px * D("0.006")
    return bar_cls(
        instrument_key=key, timeframe=tf_cls.M1, open=px, high=px + spread, low=px - spread, close=px,
        volume=D(10_000), exchange_ts=ts, receive_ts=ts,
    )  # fmt: skip


def _assign(app: Any, account: str, strategy_id: str) -> None:
    """Several accounts: a strategy's signals go only to the accounts it is assigned to (Task 9)."""
    if app.account_registry is not None:
        app.account_registry.assign_strategy(account, strategy_id)


def _strategy() -> type:
    from bot.core.enums import Side, Timeframe
    from bot.strategies.base import ExitSignal, ParamSpace, Requirements, Strategy

    class SoakCycle(Strategy):
        """Buy a flat instrument every few bars with a 1% stop; close it a few bars later.  Nothing clever: it keeps the machinery busy."""

        id = "soak_cycle"

        def __init__(self) -> None:
            super().__init__()
            self.age: dict[str, int] = {}
            self.count: dict[str, int] = {}

        @classmethod
        def parameters(cls) -> ParamSpace:
            return {}

        @classmethod
        def requirements(cls) -> Requirements:
            return Requirements(frozenset(), frozenset({Timeframe.M1}))

        def on_bar(self, ctx: Any, instrument_key: str) -> list[Any]:
            n = self.count[instrument_key] = self.count.get(instrument_key, 0) + 1
            held = self.age.get(instrument_key)
            if held is not None:
                self.age[instrument_key] = held + 1
                if held + 1 >= 3:
                    del self.age[instrument_key]
                    return [ExitSignal(instrument_key, "soak cycle exit", self.id)]
                return []
            if n % 5 != 0:
                return []
            close = ctx.bars(instrument_key, 1)[-1].close
            self.age[instrument_key] = 0
            return [
                self.make_signal(
                    ctx, instrument_key, Side.BUY, close * D("0.96"), reason="soak entry"
                )
            ]

    return SoakCycle


async def _drive(world: World, stop: asyncio.Event) -> None:
    from bot.core.enums import Timeframe
    from bot.core.market import Bar, Quote

    last_bar = time.monotonic()
    while not stop.is_set():
        now = datetime.now(UTC)
        for label, broker in world.brokers.items():
            for key in world.keys[label]:
                px = world.prices[key] * (
                    1 + D(str(world.rng.gauss(0, 0.0003)))
                )  # noise around the bar price
                half = px * D("0.0005")
                broker.set_quote(
                    Quote(
                        instrument_key=key,
                        bid=px - half,
                        ask=px + half,
                        last=px,
                        exchange_ts=now,
                        receive_ts=now,
                    )
                )
            del broker.calls[
                :-1000
            ]  # the simulator's own test audit list: keep it out of the leak measurement
        if time.monotonic() - last_bar >= world.bar_seconds:
            last_bar = time.monotonic()
            world.virtual_now += timedelta(minutes=1)
            for key in world.prices:
                world.prices[key] = _step(world.prices[key], world.anchors[key], world.rng)
            for label, broker in world.brokers.items():
                if not broker.connected:
                    continue
                for key in world.keys[label]:
                    broker.history_bars[key].append(
                        _bar(Bar, Timeframe, key, world.prices[key], world.virtual_now)
                    )
                    del broker.history_bars[key][:-400]
        await asyncio.sleep(world.quote_seconds)


async def _chaos(world: World, stop: asyncio.Event, every: float) -> None:
    labels = list(world.brokers)
    i = 0
    while not stop.is_set():
        await asyncio.sleep(every)
        if stop.is_set():
            return
        label = labels[i % len(labels)]
        i += 1
        broker = world.brokers[label]
        await broker.disconnect()
        world.chaos.append(f"{label} dropped")
        await asyncio.sleep(min(3.0, every / 2))
        await broker.connect()


# ---------------------------------------------------------------------------------- sampling


def _db_bytes(data_dir: Path) -> int:
    return sum(p.stat().st_size for p in data_dir.glob("*.db*") if p.is_file())


def take_sample(
    world: World, started: float, unprotected_since: dict[tuple[str, str], float], data_dir: Path
) -> Sample:
    import gc
    import threading

    app = world.app
    positions = app.plane.positions()
    unprotected = sum(1 for p in positions if p.stop_price is None)
    status = app.plane.status()
    unreconciled = len(status.reconciliation)
    tasks = len(asyncio.all_tasks())
    sup = app.supervisor.status()
    return Sample(
        t=time.monotonic() - started,
        rss=rss_bytes(),
        cpu=time.process_time(),
        fds=open_fds(),
        threads=threading.active_count(),
        tasks=tasks,
        objects=len(gc.get_objects()),
        events=app.journal.count_events(),
        db_bytes=_db_bytes(data_dir),
        positions=len(positions),
        unprotected=unprotected,
        unreconciled=unreconciled,
        crashes=sum(s.crashes for s in sup.values()),
        restarts=sum(s.restarts for s in sup.values()),
    )


async def _final_mismatches(world: World) -> int:
    bad = 0
    for label, broker in world.brokers.items():
        if not broker.connected:
            await broker.connect()
        theirs = {p.instrument.key: p.quantity for p in await broker.positions() if p.quantity != 0}
        ours = {
            p.instrument_key: p.quantity for p in world.app.oms.positions(label) if p.quantity != 0
        }
        bad += sum(1 for k in set(theirs) | set(ours) if theirs.get(k, D(0)) != ours.get(k, D(0)))
    return bad


# ---------------------------------------------------------------------------------- the run


@dataclass
class SoakResult:
    verdict: Verdict
    samples: list[Sample]
    trades: int
    chaos_events: int
    seconds: float

    def report(self) -> str:
        return (
            f"{self.verdict.as_text()}\n\nran {self.seconds:.0f}s, {len(self.samples)} samples, {self.trades} closed trades, "
            f"{self.chaos_events} injected connection drops"
        )


async def run_soak(
    seconds: float,
    *,
    out: Path | None = None,
    sample_every: float = 1.0,
    bar_seconds: float = 0.5,
    chaos_every: float = 0.0,
    adapters: int = 4,
    per_adapter: int = 2,
    seed: int = 7,
    grace_seconds: float = 75.0,
    progress: Callable[[str], None] | None = None,
) -> SoakResult:
    expected_bars = int(seconds / max(bar_seconds, 0.01)) + 50
    workdir = Path(tempfile.mkdtemp(prefix="soak-")) if out is None else out
    workdir.mkdir(parents=True, exist_ok=True)
    world = _build(
        workdir,
        seed=seed,
        bar_seconds=bar_seconds,
        expected_bars=expected_bars,
        adapters=adapters,
        per_adapter=per_adapter,
    )
    data_dir = Path(world.app.config.data_dir)
    samples_path = workdir / "samples.jsonl"
    samples_path.write_text("", encoding="utf-8")
    stop = asyncio.Event()
    started = time.monotonic()
    samples: list[Sample] = []
    unprotected_since: dict[tuple[str, str], float] = {}
    result = await world.app.start()
    if not result.trading:
        raise RuntimeError(f"the soak bot did not start trading: {result.notes}")
    tasks = [asyncio.create_task(_drive(world, stop))]
    if chaos_every > 0:
        tasks.append(asyncio.create_task(_chaos(world, stop, chaos_every)))
    try:
        while time.monotonic() - started < seconds:
            await asyncio.sleep(sample_every)
            sample = take_sample(world, started, unprotected_since, data_dir)
            samples.append(sample)
            with samples_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(asdict(sample)) + "\n")
            if progress and len(samples) % 60 == 0:
                progress(
                    f"{sample.t:.0f}s rss {sample.rss / MB:.0f} MB, {sample.positions} positions, {sample.unprotected} unprotected"
                )
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for broker in world.brokers.values():
            if not broker.connected:
                await broker.connect()
        mismatches = await _final_mismatches(world)
        trades = world.app.journal.trade_count()
        await world.app.stop()
    verdict = evaluate(
        samples, final_mismatches=mismatches, grace_seconds=grace_seconds, trades=trades
    )
    result_obj = SoakResult(verdict, samples, trades, len(world.chaos), time.monotonic() - started)
    (workdir / "soak-report.txt").write_text(result_obj.report() + "\n", encoding="utf-8")
    return result_obj


def main(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="soak", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="run the soak and judge it")
    group = run.add_mutually_exclusive_group(required=True)
    group.add_argument("--seconds", type=float)
    group.add_argument("--hours", type=float)
    run.add_argument("--out", type=Path, required=True)
    run.add_argument(
        "--sample-every",
        type=float,
        default=None,
        help="seconds between samples (default: 1 s short, 60 s for hours)",
    )
    run.add_argument(
        "--bar-seconds",
        type=float,
        default=None,
        help="real seconds per simulated one-minute bar (default 0.5 short, 60 for hours)",
    )
    run.add_argument(
        "--chaos-every",
        type=float,
        default=0.0,
        help="drop one adapter's connection every N seconds",
    )
    run.add_argument("--seed", type=int, default=7)
    ev = sub.add_parser("evaluate", help="judge a run from its samples.jsonl")
    ev.add_argument("--samples", type=Path, required=True)
    ns = parser.parse_args(argv)
    if ns.cmd == "evaluate":
        verdict = evaluate(load_samples(ns.samples))
        print(verdict.as_text())
        return 0 if verdict.passed else 1
    long_run = ns.hours is not None
    seconds = ns.hours * 3600 if long_run else ns.seconds
    result = asyncio.run(
        run_soak(
            seconds,
            out=ns.out,
            sample_every=ns.sample_every or (60.0 if long_run else 1.0),
            bar_seconds=ns.bar_seconds or (60.0 if long_run else 0.5),
            chaos_every=ns.chaos_every,
            seed=ns.seed,
            grace_seconds=120.0 if long_run else 75.0,
            progress=print,
        )
    )
    print(result.report())
    return 0 if result.verdict.passed else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""Generate the walk-forward reports under docs/strategies/reports/ from SYNTHETIC data.

    python tools/strategy_reports.py [strategy_id ...]

The data is produced by ``bot.backtest.synthetic`` from fixed seeds, so the reports are
reproducible.  They show that the machinery works and what each strategy's walk-forward output looks
like; they say nothing about real-market performance, and every page says so.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from bot.backtest.engine import BacktestConfig, BacktestEngine
from bot.backtest.lookahead import check_no_lookahead
from bot.backtest.metrics import compute_metrics
from bot.backtest.montecarlo import block_bootstrap, trade_bootstrap
from bot.backtest.report import ReportInput, write_html, write_pdf
from bot.backtest.sensitivity import sensitivity_grid
from bot.backtest.synthetic import (
    DEFAULT_REGIMES,
    Regime,
    SyntheticConfig,
    bar_starts,
    generate_cointegrated_pair,
    generate_series,
    generate_universe,
)
from bot.backtest.walkforward import WalkForwardConfig, WalkForwardResult, walk_forward
from bot.core.enums import AssetClass, Timeframe
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar
from bot.data.calendars import exchange_calendars_factory
from bot.markets import RulePackRegistry, build_registry
from bot.markets.pack import DataDrivenRulePack
from bot.risk.limits import profile_limits
from bot.strategies.base import Strategy
from bot.strategies.registry import CATALOGUE, factory

OUT = Path(__file__).resolve().parent.parent / "docs" / "strategies" / "reports"
START = datetime(2019, 1, 2, tzinfo=UTC)
D = Decimal


def spec(symbol: str) -> InstrumentSpec:
    return InstrumentSpec(
        instrument=Instrument(
            symbol=symbol, exchange="XNAS", asset_class=AssetClass.EQUITY, currency="USD"
        ),
        lot_size=D(1),
        allows_short=True,
    )


@dataclass
class Job:
    sid: str
    specs: list[InstrumentSpec]
    bars: dict[str, list[Bar]]
    wf: WalkForwardConfig
    kwargs: dict[str, object] = field(default_factory=dict)
    config: BacktestConfig = field(default_factory=BacktestConfig)
    sensitivity: tuple[str, str] | None = None
    notes: list[str] = field(default_factory=list)


def starts(registry: RulePackRegistry, n: int, tf: Timeframe = Timeframe.D1) -> list[datetime]:
    pack = registry.pack_for_exchange("XNAS")
    assert isinstance(pack, DataDrivenRulePack)
    return bar_starts(pack, "XNAS", AssetClass.EQUITY, tf, START, count=n)


def jobs(registry: RulePackRegistry) -> list[Job]:
    daily = starts(registry, 1500)
    spy = spec("SYN1")
    one = generate_series(spy.key, daily, config=SyntheticConfig(seed=101)).bars
    wf = WalkForwardConfig(
        in_sample_bars=504, out_of_sample_bars=126, warmup_bars=210, max_combinations=12
    )
    out = [
        Job("trend_following", [spy], {spy.key: one}, wf, sensitivity=("entry_n", "exit_n")),
        Job("mean_reversion", [spy], {spy.key: one}, wf, sensitivity=("entry_rsi", "exit_rsi")),
        Job("vol_targeted_core", [spy], {spy.key: one}, wf, sensitivity=("vol_cap", "buffer_pct")),
        Job("ai_swing", [spy], {spy.key: one}, wf, sensitivity=("min_confidence", "max_hold")),
    ]
    keys = [f"XNAS:UNI{i}" for i in range(8)]
    uni = generate_universe(keys, daily, config=SyntheticConfig(seed=202))
    out.append(
        Job(
            "cross_sectional_momentum",
            [spec(k.split(":")[1]) for k in keys],
            {k: s.bars for k, s in uni.items()},
            WalkForwardConfig(
                in_sample_bars=630,
                out_of_sample_bars=189,
                warmup_bars=300,
                max_combinations=4,
                optimise=("top_fraction", "rebalance_every"),
                min_in_sample_trades=3,
            ),
            kwargs={"universe": keys},
            notes=[
                "Universe: 8 synthetic instruments sharing one market factor (no survivorship "
                "bias exists in synthetic data; in real data it must be handled explicitly)."
            ],
        )
    )
    a, b = "XNAS:PAIRA", "XNAS:PAIRB"
    sa, sb = generate_cointegrated_pair(
        a, b, daily, config=SyntheticConfig(seed=303), spread_vol=0.02
    )
    out.append(
        Job(
            "pairs_stat_arb",
            [spec("PAIRA"), spec("PAIRB")],
            {a: sa.bars, b: sb.bars},
            WalkForwardConfig(
                in_sample_bars=504,
                out_of_sample_bars=126,
                warmup_bars=260,
                max_combinations=8,
                optimise=("entry_z", "exit_z"),
                min_in_sample_trades=3,
            ),
            kwargs={"pairs": [(a, b)]},
            notes=[
                "The pair is cointegrated BY CONSTRUCTION in the generator, so profitable "
                "behaviour here only shows the logic can exploit a real spread; it does not "
                "show such pairs exist or persist in a market."
            ],
        )
    )
    vol = tuple(Regime(r.name, r.drift, r.vol * 4, r.mean_length) for r in DEFAULT_REGIMES)
    intra = spec("INTRA")
    m15 = generate_series(
        intra.key, starts(registry, 26 * 200, Timeframe.M15), Timeframe.M15,
        SyntheticConfig(seed=404, regimes=vol),
    ).bars  # fmt: skip
    limits = profile_limits("balanced").model_copy(
        update={
            "risk_per_trade_pct": D("0.25"),
            "no_trade_open_minutes": 0,
            "no_trade_close_minutes": 0,
        }
    )
    out.append(
        Job(
            "opening_range_breakout",
            [intra],
            {intra.key: m15},
            WalkForwardConfig(
                in_sample_bars=26 * 100,
                out_of_sample_bars=26 * 40,
                warmup_bars=130,
                max_combinations=6,
                optimise=("range_bars", "min_stop_pct"),
                min_in_sample_trades=3,
            ),
            config=BacktestConfig(limits=limits),
            notes=[
                "Synthetic 15-minute series, 4x normal volatility, risk limit 0.25 % "
                "risk per trade: under the shipped Balanced profile (0.5 % risk, 15 % cap) most "
                "intraday breakouts are skipped or rejected because a stop wide enough for the "
                "position cap is wider than the engine's 5 x ATR limit."
            ],
        )
    )
    return out


def run_job(
    registry: RulePackRegistry, job: Job, out: Path = OUT
) -> tuple[WalkForwardResult, Path]:
    cls: type[Strategy] = CATALOGUE[job.sid].cls
    print(f"[{job.sid}] walk-forward ...", flush=True)
    wfr = (
        walk_forward(registry, job.specs, cls, job.bars, wf=job.wf, config=job.config)
        if not job.kwargs
        else _wf_with_kwargs(registry, job, cls)
    )
    print(f"[{job.sid}] full-sample run with default parameters ...", flush=True)
    engine = BacktestEngine.create(
        registry, job.specs, [factory(job.sid, None, **job.kwargs)], job.config
    )
    result = engine.run(job.bars)
    metrics = compute_metrics(
        result.equity_curve, result.trades, start_equity=result.start_equity,
        total_costs=result.costs.total, bars_in_market=result.bars_in_market,
    )  # fmt: skip
    mc = []
    if len(result.equity_curve) > 40:
        mc.append(block_bootstrap(result.equity_curve, runs=500))
    if result.trades:
        mc.append(trade_bootstrap(result.trades, result.start_equity, runs=500))
    sens = None
    if job.sensitivity and not job.kwargs:
        print(f"[{job.sid}] sensitivity ...", flush=True)
        sens = sensitivity_grid(
            registry, job.specs, cls, job.bars, x=job.sensitivity[0], y=job.sensitivity[1],
            config=job.config, max_steps=5,
        )  # fmt: skip
    print(f"[{job.sid}] look-ahead check ...", flush=True)
    la = check_no_lookahead(
        registry, job.specs, [factory(job.sid, None, **job.kwargs)], job.bars,
        config=job.config, cut_fractions=(0.5, 0.8),
    )  # fmt: skip
    notes = [
        *job.notes,
        "The headline numbers below come from the full-sample run with the DEFAULT parameters. "
        "The walk-forward section is the out-of-sample view that matters.",
    ]
    rep = ReportInput(
        title=f"{job.sid.replace('_', ' ').title()} - walk-forward report",
        strategy_id=job.sid,
        params=result.params[job.sid],
        result=result,
        metrics=metrics,
        walk_forward=wfr,
        monte_carlo=mc,
        sensitivity=sens,
        notes=notes,
        lookahead_summary=la.summary(),
    )
    write_html(rep, out / f"{job.sid}.html")
    write_pdf(rep, out / f"{job.sid}.pdf")
    return wfr, out / f"{job.sid}.html"


def _wf_with_kwargs(registry: RulePackRegistry, job: Job, cls: type[Strategy]) -> WalkForwardResult:
    """Strategies needing constructor arguments (universe, pairs): bind them into the class."""
    kwargs = job.kwargs

    class Bound(cls):  # type: ignore[valid-type, misc]
        def __init__(self, params: dict[str, Decimal] | None = None) -> None:
            super().__init__(params, **kwargs)

    Bound.__name__ = cls.__name__
    return walk_forward(registry, job.specs, Bound, job.bars, wf=job.wf, config=job.config)


def main(argv: list[str]) -> int:
    registry = build_registry(date(2026, 10, 1), baseline_factory=exchange_calendars_factory)
    wanted = set(argv)
    rows: list[str] = []
    for job in jobs(registry):
        if wanted and job.sid not in wanted:
            continue
        wfr, _ = run_job(registry, job)
        m = wfr.stitched_metrics
        sharpe = "n/a" if m.sharpe is None else f"{float(m.sharpe):.2f}"
        flags = "; ".join(wfr.flags) or "none"
        rows.append(
            f"| [{job.sid}]({job.sid}.html) | {len(wfr.windows)} | {m.trades} | "
            f"{float(m.total_return) * 100:.1f}% | {sharpe} | "
            f"{float(m.max_drawdown) * 100:.1f}% | {flags} |"
        )
        print(
            f"[{job.sid}] done: OOS return {float(m.total_return) * 100:.1f}%, flags: {flags}",
            flush=True,
        )
    if rows and not wanted:
        index = OUT / "README.md"
        index.write_text(
            "# Strategy walk-forward reports (synthetic data)\n\n"
            "> **These reports are generated from random-number data, not market history.** They "
            "show that the backtester, risk engine and strategies run end to end and how a "
            "walk-forward report reads. They are NOT evidence of how any strategy performs in a "
            "real market, and no return is promised.\n\n"
            "Regenerate with `python tools/strategy_reports.py` (deterministic seeds).\n\n"
            "| Strategy | Windows | OOS trades | OOS return | OOS Sharpe | OOS max DD "
            "| Over-fit flags |\n"
            "|---|---|---|---|---|---|---|\n" + "\n".join(rows) + "\n",
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

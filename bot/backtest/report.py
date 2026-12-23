"""Backtest and walk-forward reports as one self-contained HTML file (inline SVG) and a PDF.

Every report carries the data label and the standing disclaimer at the top: simulated results are
not a forecast and no return is promised (SPEC).  Missing numbers are printed as "n/a", never as
zero.  Floats appear only inside the drawing code, converted from the exact ``Decimal`` results.
"""

from __future__ import annotations

import html
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from bot.backtest.engine import BacktestResult
from bot.backtest.metrics import PerformanceMetrics, drawdown_series
from bot.backtest.montecarlo import MonteCarloResult
from bot.backtest.sensitivity import SensitivityGrid
from bot.backtest.synthetic import SYNTHETIC_LABEL
from bot.backtest.walkforward import WalkForwardResult
from bot.core.extras import missing_extra

__all__ = ["ReportInput", "render_html", "write_html", "write_pdf"]

DISCLAIMER = (
    "Simulated results have inherent limitations. They do not represent real trading, ignore "
    "market impact beyond the stated model, and are not a forecast. Past or simulated "
    "performance does not predict future results. This software does not promise or guarantee any "
    "return, and trading can lose more than you expect."
)


@dataclass
class ReportInput:
    title: str
    strategy_id: str
    params: dict[str, str]
    result: BacktestResult
    metrics: PerformanceMetrics
    data_label: str = SYNTHETIC_LABEL
    walk_forward: WalkForwardResult | None = None
    monte_carlo: Sequence[MonteCarloResult] = ()
    sensitivity: SensitivityGrid | None = None
    notes: list[str] = field(default_factory=list)
    lookahead_summary: str | None = None


# --------------------------------------------------------------------------- formatting
def pct(v: Decimal | None, digits: int = 1) -> str:
    return "n/a" if v is None else f"{float(v) * 100:.{digits}f}%"


def num(v: Decimal | None, digits: int = 2) -> str:
    return "n/a" if v is None else f"{float(v):,.{digits}f}"


def _metric_rows(m: PerformanceMetrics, currency: str) -> list[tuple[str, str]]:
    return [
        ("Start equity", f"{num(m.start_equity)} {currency}"),
        ("End equity", f"{num(m.end_equity)} {currency}"),
        ("Total return", pct(m.total_return)),
        ("CAGR", pct(m.cagr)),
        ("Annual volatility", pct(m.annual_volatility)),
        ("Sharpe", num(m.sharpe)),
        ("Sortino", num(m.sortino)),
        ("Max drawdown", pct(m.max_drawdown)),
        ("Longest drawdown (bars)", str(m.max_drawdown_duration_bars)),
        ("MAR (CAGR / max DD)", num(m.mar)),
        ("Trades", str(m.trades)),
        ("Win rate", pct(m.win_rate)),
        ("Profit factor", num(m.profit_factor)),
        ("Expectancy per trade", f"{num(m.expectancy)} {currency}"),
        ("Average win / loss", f"{num(m.avg_win)} / {num(m.avg_loss)}"),
        ("Average bars held", num(m.avg_bars_held, 1)),
        ("Time in market", pct(m.exposure, 0)),
        ("Costs (fees + slippage)", f"{num(m.total_costs)} {currency}"),
        ("Cost drag (of start equity)", pct(m.cost_drag)),
        ("Years simulated", num(m.years)),
    ]


# --------------------------------------------------------------------------- SVG primitives
_W, _H, _PAD = 760, 220, 36


def _scale(values: Sequence[float], lo: float, hi: float, size: float, flip: bool) -> list[float]:
    span = (hi - lo) or 1.0
    return [(size - (v - lo) / span * size) if flip else ((v - lo) / span * size) for v in values]


def _svg(body: str, h: int = _H) -> str:
    return (
        f'<svg viewBox="0 0 {_W} {h}" role="img" xmlns="http://www.w3.org/2000/svg" '
        f'style="width:100%;height:auto;background:var(--panel)">{body}</svg>'
    )


def _axis_labels(lo: float, hi: float, fmt: str, h: int) -> str:
    out = []
    for frac in (0, 0.5, 1):
        v = lo + (hi - lo) * frac
        y = _PAD + (h - 2 * _PAD) * (1 - frac)
        out.append(f'<text x="4" y="{y + 4:.0f}" class="ax">{html.escape(format(v, fmt))}</text>')
        out.append(f'<line x1="{_PAD + 20}" x2="{_W - 8}" y1="{y:.0f}" y2="{y:.0f}" class="grid"/>')
    return "".join(out)


def line_chart(
    curve: Sequence[tuple[datetime, Decimal]], *, label: str, fmt: str = ",.0f", h: int = _H
) -> str:
    if len(curve) < 2:
        return "<p class='muted'>Not enough data to chart.</p>"
    ys = [float(v) for _, v in curve]
    lo, hi = min(ys), max(ys)
    if lo == hi:
        lo, hi = lo - 1, hi + 1
    w = _W - _PAD - 28
    xs = [_PAD + 20 + x for x in _scale(list(range(len(ys))), 0, len(ys) - 1, w, flip=False)]
    py = [_PAD + y for y in _scale(ys, lo, hi, h - 2 * _PAD, flip=True)]
    pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, py, strict=True))
    dates = (
        f'<text x="{_PAD + 20}" y="{h - 8}" class="ax">{curve[0][0]:%Y-%m-%d}</text>'
        f'<text x="{_W - 8}" y="{h - 8}" text-anchor="end" class="ax">{curve[-1][0]:%Y-%m-%d}</text>'
    )
    title = f'<text x="{_PAD + 20}" y="16" class="ttl">{html.escape(label)}</text>'
    return _svg(
        f'{title}{_axis_labels(lo, hi, fmt, h)}<polyline points="{pts}" class="line"/>{dates}', h
    )


def drawdown_chart(curve: Sequence[tuple[datetime, Decimal]]) -> str:
    if len(curve) < 2:
        return ""
    dd = [-float(v) * 100 for v in drawdown_series(curve)]
    lo = min([*dd, -1.0])
    h = 150
    w = _W - _PAD - 28
    xs = [_PAD + 20 + x for x in _scale(list(range(len(dd))), 0, len(dd) - 1, w, flip=False)]
    py = [_PAD + y for y in _scale(dd, lo, 0.0, h - 2 * _PAD, flip=True)]
    base = _PAD
    pts = f"{xs[0]:.1f},{base} " + " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, py, strict=True))
    pts += f" {xs[-1]:.1f},{base}"
    title = f'<text x="{_PAD + 20}" y="16" class="ttl">Drawdown (%)</text>'
    return _svg(f'{title}{_axis_labels(lo, 0, ".1f", h)}<polygon points="{pts}" class="dd"/>', h)


def histogram(values: Sequence[Decimal], *, label: str, bins: int = 24) -> str:
    if len(values) < 5:
        return ""
    floats = [float(v) * 100 for v in values]
    lo, hi = min(floats), max(floats)
    if lo == hi:
        hi = lo + 1
    counts = [0] * bins
    for v in floats:
        counts[min(bins - 1, int((v - lo) / (hi - lo) * bins))] += 1
    top = max(counts)
    h = 170
    bw = (_W - 2 * _PAD) / bins
    bars = []
    for i, c in enumerate(counts):
        bh = (h - 2 * _PAD) * c / top
        x = _PAD + i * bw
        neg = lo + (i + 0.5) * (hi - lo) / bins < 0
        bars.append(
            f'<rect x="{x:.1f}" y="{h - _PAD - bh:.1f}" width="{bw - 1:.1f}" height="{bh:.1f}" '
            f'class="{"neg" if neg else "pos"}"/>'
        )
    axis = (
        f'<text x="{_PAD}" y="{h - 8}" class="ax">{lo:.0f}%</text>'
        f'<text x="{_W - _PAD}" y="{h - 8}" text-anchor="end" class="ax">{hi:.0f}%</text>'
    )
    return _svg(
        f'<text x="{_PAD}" y="16" class="ttl">{html.escape(label)}</text>{"".join(bars)}{axis}', h
    )


def heatmap(grid: SensitivityGrid) -> str:
    cells = [v for row in grid.values for v in row if v is not None]
    if not cells:
        return "<p class='muted'>No result in any cell.</p>"
    top = max(abs(float(v)) for v in cells) or 1.0
    cw = min(70, (_W - 2 * _PAD - 40) / len(grid.x_values))
    ch = 28
    out = []
    for yi, row in enumerate(grid.values):
        for xi, v in enumerate(row):
            x, y = _PAD + 40 + xi * cw, 30 + yi * ch
            if v is None:
                fill, text = "var(--panel2)", "n/a"
            else:
                a = min(1.0, abs(float(v)) / top)
                fill = (
                    f"rgba(46,160,67,{0.15 + 0.7 * a:.2f})"
                    if v > 0
                    else f"rgba(218,54,51,{0.15 + 0.7 * a:.2f})"
                )
                text = f"{float(v):.2f}"
            out.append(
                f'<rect x="{x:.0f}" y="{y}" width="{cw - 2:.0f}" height="{ch - 2}" fill="{fill}"/>'
            )
            out.append(
                f'<text x="{x + cw / 2:.0f}" y="{y + 18}" text-anchor="middle" class="cell">{text}</text>'
            )
    for xi, xv in enumerate(grid.x_values):
        out.append(
            f'<text x="{_PAD + 40 + xi * cw + cw / 2:.0f}" y="24" text-anchor="middle" class="ax">{xv}</text>'
        )
    for yi, yv in enumerate(grid.y_values):
        out.append(
            f'<text x="{_PAD + 32}" y="{30 + yi * ch + 18}" text-anchor="end" class="ax">{yv}</text>'
        )
    h = 40 + len(grid.y_values) * ch
    label = f"{grid.objective_name}: {grid.x_name} (across) x {grid.y_name} (down)"
    return _svg(f'<text x="4" y="12" class="ttl">{html.escape(label)}</text>{"".join(out)}', h)


def monthly_table(curve: Sequence[tuple[datetime, Decimal]]) -> str:
    by_month: dict[tuple[int, int], list[Decimal]] = defaultdict(list)
    for ts, eq in curve:
        by_month[(ts.year, ts.month)].append(eq)
    keys = sorted(by_month)
    if len(keys) < 2:
        return ""
    rows: dict[int, dict[int, Decimal | None]] = defaultdict(dict)
    prev = curve[0][1]
    for key in keys:
        end = by_month[key][-1]
        rows[key[0]][key[1]] = (end - prev) / prev if prev else None
        prev = end
    head = "".join(f"<th>{m:02d}</th>" for m in range(1, 13))
    body = []
    for year in sorted(rows):
        cells = []
        for m in range(1, 13):
            v = rows[year].get(m)
            cls = "" if v is None else ("pos" if v > 0 else "neg")
            cells.append(f'<td class="{cls}">{"" if v is None else f"{float(v) * 100:.1f}"}</td>')
        body.append(f"<tr><th>{year}</th>{''.join(cells)}</tr>")
    return f'<table class="monthly"><tr><th>%</th>{head}</tr>{"".join(body)}</table>'


# --------------------------------------------------------------------------- sections
def _table(rows: Sequence[tuple[str, str]]) -> str:
    body = "".join(f"<tr><th>{html.escape(k)}</th><td>{html.escape(v)}</td></tr>" for k, v in rows)
    return f'<table class="kv">{body}</table>'


def _walk_forward_section(wf: WalkForwardResult) -> str:
    rows = []
    for w in wf.windows:
        chosen = ", ".join(f"{k}={v}" for k, v in w.chosen.items())
        rows.append(
            f"<tr><td>{w.index}</td><td>{w.in_sample[0]:%Y-%m-%d} to {w.in_sample[1]:%Y-%m-%d}</td>"
            f"<td>{w.out_of_sample[0]:%Y-%m-%d} to {w.out_of_sample[1]:%Y-%m-%d}</td>"
            f"<td>{html.escape(chosen)}</td><td>{num(w.in_sample_metrics.sharpe)}</td>"
            f"<td>{num(w.out_of_sample_metrics.sharpe)}</td><td>{pct(w.out_of_sample_metrics.total_return)}</td></tr>"
        )
    flags = "".join(f"<li>{html.escape(f)}</li>" for f in wf.flags)
    verdict = (
        f'<div class="warn"><b>Over-fitting flags</b><ul>{flags}</ul></div>'
        if wf.flags
        else '<p class="ok">No over-fitting flags were raised (this is not proof of an edge).</p>'
    )
    eff = wf.efficiency
    return (
        "<h2>Walk-forward (out-of-sample is the figure that counts)</h2>"
        f"<p>Mean Sharpe in-sample {num(wf.mean_in_sample_sharpe)} vs out-of-sample "
        f"{num(wf.mean_out_of_sample_sharpe)}; walk-forward efficiency {pct(eff, 0)}.</p>{verdict}"
        + line_chart(wf.stitched_curve, label="Stitched out-of-sample equity")
        + _table(
            [
                ("Stitched OOS return", pct(wf.stitched_metrics.total_return)),
                ("Stitched OOS Sharpe", num(wf.stitched_metrics.sharpe)),
                ("Stitched OOS max drawdown", pct(wf.stitched_metrics.max_drawdown)),
                ("Stitched OOS trades", str(wf.stitched_metrics.trades)),
            ]
        )
        + "<table class='grid-table'><tr><th>#</th><th>In-sample</th><th>Out-of-sample</th><th>Chosen</th>"
        "<th>IS Sharpe</th><th>OOS Sharpe</th><th>OOS return</th></tr>" + "".join(rows) + "</table>"
    )


def _monte_carlo_section(items: Sequence[MonteCarloResult]) -> str:
    out = ["<h2>Monte Carlo robustness</h2>"]
    for mc in items:
        thin = (
            '<p class="warn">Fewer than 30 observations: this distribution is not reliable.</p>'
            if mc.too_thin
            else ""
        )
        out.append(
            f"<h3>{html.escape(mc.method)} ({mc.runs} runs, {mc.sample_size} observations)</h3>{thin}"
            + _table(
                [
                    ("Median return", pct(mc.median_return)),
                    ("5th-95th percentile return", f"{pct(mc.p05_return)} to {pct(mc.p95_return)}"),
                    ("Median max drawdown", pct(mc.median_max_drawdown)),
                    ("95th percentile max drawdown", pct(mc.p95_max_drawdown)),
                    ("Probability of a loss", pct(mc.probability_of_loss)),
                    (
                        f"Probability drawdown exceeds {pct(mc.drawdown_limit, 0)}",
                        pct(mc.probability_of_breach),
                    ),
                ]
            )
            + histogram(mc.final_returns, label="Distribution of final return")
        )
    return "".join(out)


_CSS = """
:root{--bg:#fff;--fg:#1c2128;--muted:#59636e;--panel:#f6f8fa;--panel2:#e6eaef;--line:#1f6feb;--pos:#2ea043;--neg:#da3633;--warn:#9a6700;--warnbg:#fff8c5;--bd:#d0d7de}
@media(prefers-color-scheme:dark){:root{--bg:#0d1117;--fg:#e6edf3;--muted:#8b949e;--panel:#161b22;--panel2:#21262d;--line:#58a6ff;--warn:#d29922;--warnbg:#3d2f00;--bd:#30363d}}
body{background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif;max-width:860px;margin:0 auto;padding:16px}
h1{font-size:1.5rem;margin:.2em 0}h2{font-size:1.2rem;margin-top:1.8em;border-bottom:1px solid var(--bd);padding-bottom:.2em}
.banner{background:var(--warnbg);color:var(--fg);border:1px solid var(--warn);padding:10px 14px;border-radius:6px;margin:12px 0}
.warn{background:var(--warnbg);border-left:4px solid var(--warn);padding:6px 12px}.ok{color:var(--pos)}
.muted{color:var(--muted)}table{border-collapse:collapse;width:100%;margin:8px 0}th,td{border-bottom:1px solid var(--bd);padding:4px 8px;text-align:left}
.kv th{width:55%;font-weight:500;color:var(--muted)}.monthly td,.monthly th{text-align:right;font-size:12px;padding:2px 4px}
.grid-table{font-size:13px}td.pos,.pos{color:var(--pos)}td.neg,.neg{color:var(--neg)}
svg .line{fill:none;stroke:var(--line);stroke-width:1.6}svg .dd{fill:rgba(218,54,51,.35);stroke:var(--neg)}
svg rect.pos{fill:var(--pos)}svg rect.neg{fill:var(--neg)}svg .ax{font-size:10px;fill:var(--muted)}
svg .ttl{font-size:12px;fill:var(--fg);font-weight:600}svg .grid{stroke:var(--bd);stroke-width:.5}svg .cell{font-size:11px;fill:var(--fg)}
"""


def render_html(rep: ReportInput) -> str:
    res, m = rep.result, rep.metrics
    parts = [
        f"<h1>{html.escape(rep.title)}</h1>",
        f'<p class="muted">Strategy <code>{html.escape(rep.strategy_id)}</code> · '
        f"{res.start:%Y-%m-%d} to {res.end:%Y-%m-%d} · {res.bars_processed} bars · "
        f"base currency {html.escape(res.base_currency)}</p>",
        f'<div class="banner"><b>Data:</b> {html.escape(rep.data_label)}</div>',
        f'<div class="banner">{html.escape(DISCLAIMER)}</div>',
    ]
    if rep.lookahead_summary:
        parts.append(f"<p><b>Look-ahead check:</b> {html.escape(rep.lookahead_summary)}</p>")
    parts.append("<h2>Parameters</h2>" + _table(sorted(rep.params.items())))
    parts.append(
        "<h2>Equity and drawdown</h2>"
        + line_chart(res.equity_curve, label="Equity")
        + drawdown_chart(res.equity_curve)
    )
    parts.append("<h2>Performance</h2>" + _table(_metric_rows(m, res.base_currency)))
    parts.append(
        "<h2>Monthly returns</h2>"
        + (monthly_table(res.equity_curve) or "<p class='muted'>Under two months.</p>")
    )
    parts.append(
        "<h2>Costs and friction</h2>"
        + _table(
            [
                ("Commissions and taxes", num(res.costs.commissions_and_taxes)),
                ("Slippage", num(res.costs.slippage)),
                ("Orders rejected by the Risk Engine", str(sum(res.rejections.values()))),
                ("Orders approved", str(res.decisions_approved)),
                ("Stop-coverage violations", str(res.unprotected_events)),
            ]
        )
    )
    if res.rejections:
        top = res.rejections.most_common(5)
        parts.append(
            "<p class='muted'>Most common rejections: "
            + "; ".join(f"{html.escape(k)} (x{v})" for k, v in top)
            + "</p>"
        )
    if rep.walk_forward is not None:
        parts.append(_walk_forward_section(rep.walk_forward))
    if rep.monte_carlo:
        parts.append(_monte_carlo_section(rep.monte_carlo))
    if rep.sensitivity is not None:
        s = rep.sensitivity
        parts.append(
            "<h2>Parameter sensitivity</h2>"
            f"<p>{pct(s.stability, 0)} of the tested cells have a positive {html.escape(s.objective_name)}. "
            "A single bright cell among weak neighbours is a sign of fitting noise.</p>"
            + heatmap(s)
        )
    warnings = list(res.warnings) + rep.notes
    if warnings:
        parts.append(
            "<h2>Warnings and limitations</h2><ul>"
            + "".join(f"<li>{html.escape(w)}</li>" for w in warnings)
            + "</ul>"
        )
    parts.append(
        "<h2>Standing limitations</h2><ul>"
        "<li>Survivorship: the instrument list is exactly what was supplied; delisted or "
        "removed names are absent unless you included them, which flatters stock-selection "
        "strategies.</li>"
        "<li>Data quality: results are only as good as the bars. Splits, dividends and "
        "symbol changes must already be handled in the data.</li>"
        "<li>Capacity: fills assume the stated participation cap; larger sizes would move the "
        "market more than modelled.</li>"
        "<li>Selection: if you tried many strategies or parameters before picking this one, "
        "its in-sample numbers overstate what to expect.</li></ul>"
    )
    parts.append(
        "<h2>Method</h2><p>Signals form at a bar's close and execute at the next bar's open. Every order "
        "passes the same Risk Engine and market rules as live trading. Fills use a pessimistic bar model "
        "(spread, volume-capped impact, stop gaps fill at the open). Fees come from the dated rule-pack "
        "model where one exists for the date, otherwise a flat approximation is charged and listed above.</p>"
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{html.escape(rep.title)}</title><style>{_CSS}</style></head><body>"
        + "".join(parts)
        + "</body></html>"
    )


def write_html(rep: ReportInput, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_html(rep), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- PDF
def write_pdf(rep: ReportInput, path: Path) -> Path:
    try:
        from reportlab.graphics.charts.lineplots import LinePlot
    except ModuleNotFoundError as exc:
        raise RuntimeError(missing_extra("pdf", "PDF reports")) from exc
    from reportlab.graphics.shapes import Drawing, String
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(
        str(path), pagesize=A4, title=rep.title, leftMargin=16 * mm, rightMargin=16 * mm
    )
    res = rep.result

    def chart(curve: Sequence[tuple[datetime, Decimal]], title: str) -> Drawing:
        d = Drawing(480, 170)
        if len(curve) >= 2:
            plot = LinePlot()
            plot.x, plot.y, plot.width, plot.height = 40, 20, 420, 130
            plot.data = [[(i, float(v)) for i, (_, v) in enumerate(curve)]]
            plot.lines[0].strokeColor = colors.HexColor("#1f6feb")
            plot.lines[0].strokeWidth = 1
            d.add(plot)
        d.add(String(40, 155, title, fontSize=9))
        return d

    def kv(rows: Sequence[tuple[str, str]]) -> Table:
        t = Table([[k, v] for k, v in rows], colWidths=[230, 230])
        t.setStyle(
            TableStyle(
                [
                    ("FONTSIZE", (0, 0), (-1, -1), 8),
                    ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.lightgrey),
                ]
            )
        )
        return t

    story = [
        Paragraph(html.escape(rep.title), styles["Title"]),
        Paragraph(f"<b>Data:</b> {html.escape(rep.data_label)}", styles["BodyText"]),
        Spacer(1, 4),
        Paragraph(html.escape(DISCLAIMER), styles["BodyText"]),
        Spacer(1, 8),
        Paragraph("Parameters", styles["Heading2"]),
        kv(sorted(rep.params.items()) or [("(none)", "")]),
        Paragraph("Equity", styles["Heading2"]),
        chart(res.equity_curve, "Equity"),
        Paragraph("Performance", styles["Heading2"]),
        kv(_metric_rows(rep.metrics, res.base_currency)),
    ]
    if rep.walk_forward is not None:
        wf = rep.walk_forward
        story += [
            Paragraph("Walk-forward (out-of-sample)", styles["Heading2"]),
            chart(wf.stitched_curve, "Stitched out-of-sample equity"),
            kv(
                [
                    ("OOS return", pct(wf.stitched_metrics.total_return)),
                    ("OOS Sharpe", num(wf.stitched_metrics.sharpe)),
                    ("OOS max drawdown", pct(wf.stitched_metrics.max_drawdown)),
                    (
                        "Mean IS vs OOS Sharpe",
                        f"{num(wf.mean_in_sample_sharpe)} vs {num(wf.mean_out_of_sample_sharpe)}",
                    ),
                ]
            ),
        ]
        for flag in wf.flags:
            story.append(Paragraph(f"FLAG: {html.escape(flag)}", styles["BodyText"]))
    for mc in rep.monte_carlo:
        story += [
            Paragraph(f"Monte Carlo: {html.escape(mc.method)}", styles["Heading2"]),
            kv(
                [
                    ("Median return", pct(mc.median_return)),
                    ("5th-95th percentile", f"{pct(mc.p05_return)} to {pct(mc.p95_return)}"),
                    ("95th percentile max drawdown", pct(mc.p95_max_drawdown)),
                    ("Probability of a loss", pct(mc.probability_of_loss)),
                ]
            ),
        ]
    notes = list(res.warnings) + rep.notes
    if notes:
        story.append(Paragraph("Warnings and limitations", styles["Heading2"]))
        story += [Paragraph(f"- {html.escape(n)}", styles["BodyText"]) for n in notes]
    doc.build(story)
    return path

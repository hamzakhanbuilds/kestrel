"""Transparency pack: reproducible walk-forward reports with every out-of-sample period labelled.

    python tools/transparency_pack.py build  --out ./transparency-pack [strategy_id ...]
    python tools/transparency_pack.py verify --pack ./transparency-pack

``build`` runs the walk-forward machinery of ``tools/strategy_reports.py`` (deterministic seeds) into ``<out>/reports``, then writes

* ``numbers.json``: for each strategy, every walk-forward window with its in-sample and **out-of-sample** dates, the parameters
  chosen *in-sample*, and the metrics of each period, plus the stitched out-of-sample result;
* ``MANIFEST.json``: the code version, the library versions, how the data was made, and the SHA-256 of every file;
* ``PACK.md``: a plain-language page that labels in-sample and out-of-sample and states what the numbers are not.

``verify`` checks every file against the manifest and then **re-runs** the walk-forward and compares the numbers exactly: a pack whose
numbers do not reproduce is rejected.  The default data is synthetic (random numbers with fixed seeds): it proves the machinery and
shows how to read a report, and says nothing about real markets.  A seller who publishes results on real data must say which data,
which dates and which costs, and keep this reproducibility property.
"""

from __future__ import annotations

import hashlib
import json
import platform
import sys
from datetime import date
from importlib import metadata
from pathlib import Path
from typing import Any

from tools import strategy_reports as sr

SCHEMA = 1
DISCLAIMER = (
    "Past performance does not predict future results. These numbers describe what a rule did on the data and dates shown. "
    "They are not forecasts, not advice, and no result is promised or implied."
)


def _d(value: object) -> str | None:
    return None if value is None else str(value)


def _metrics(m: Any) -> dict[str, str | int | None]:
    return {
        "trades": int(m.trades),
        "total_return": _d(m.total_return),
        "sharpe": _d(m.sharpe),
        "max_drawdown": _d(m.max_drawdown),
    }


def numbers_for(job: sr.Job, wfr: Any) -> dict[str, Any]:
    return {
        "strategy": job.sid,
        "data": "synthetic (fixed seeds)",
        "windows": [
            {
                "index": w.index,
                "in_sample": [w.in_sample[0].isoformat(), w.in_sample[1].isoformat()],
                "out_of_sample": [w.out_of_sample[0].isoformat(), w.out_of_sample[1].isoformat()],
                "chosen_in_sample": {k: str(v) for k, v in sorted(w.chosen.items())},
                "in_sample_metrics": _metrics(w.in_sample_metrics),
                "out_of_sample_metrics": _metrics(w.out_of_sample_metrics),
            }
            for w in wfr.windows
        ],
        "stitched_out_of_sample": _metrics(wfr.stitched_metrics),
        "overfit_flags": list(wfr.flags),
    }


def _versions() -> dict[str, str]:
    out: dict[str, str] = {"python": platform.python_version()}
    for name in ("trading-bot", "numpy", "pandas", "exchange-calendars", "reportlab"):
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            out[name] = "not installed"
    return out


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _pack_md(all_numbers: list[dict[str, Any]]) -> str:
    lines = [
        "# Transparency pack",
        "",
        f"> {DISCLAIMER}",
        "",
        "## How to read this",
        "",
        "A walk-forward test splits history into windows. In each window the rule's parameters are chosen using the **in-sample** period only; "
        "the **out-of-sample** period that follows is then run with those parameters and was never used to choose them. Only the out-of-sample "
        "results are evidence of anything; in-sample results are shown so that a large gap between the two (a sign of over-fitting) is visible.",
        "",
        "The data in this pack is **synthetic**: random numbers produced with fixed seeds. It shows that the machinery runs end to end and how a "
        "report reads. It is not market history and says nothing about how any strategy would do in a real market.",
        "",
        "## Reproduce it",
        "",
        "```bash",
        "python tools/transparency_pack.py verify --pack <this folder>",
        "```",
        "",
        "The command checks each file against `MANIFEST.json` and re-runs the walk-forward, comparing every number in `numbers.json`.",
        "",
    ]
    for n in all_numbers:
        lines += [
            f"## {n['strategy']}",
            "",
            "| Window | In-sample | **Out-of-sample** (labelled) | Out-of-sample trades | Out-of-sample return |",
            "|---|---|---|---|---|",
        ]
        for w in n["windows"]:
            lines.append(
                f"| {w['index']} | {w['in_sample'][0][:10]} to {w['in_sample'][1][:10]} | "
                f"**{w['out_of_sample'][0][:10]} to {w['out_of_sample'][1][:10]}** | "
                f"{w['out_of_sample_metrics']['trades']} | {_pct(w['out_of_sample_metrics']['total_return'])} |"
            )
        s = n["stitched_out_of_sample"]
        flags = ", ".join(n["overfit_flags"]) or "none"
        lines += [
            "",
            f"Stitched out-of-sample: {s['trades']} trades, return {_pct(s['total_return'])}, max drawdown {_pct(s['max_drawdown'])}. Over-fit flags: {flags}.",
            "",
        ]
    return "\n".join(lines)


def _pct(value: object) -> str:
    return "n/a" if value is None else f"{float(str(value)) * 100:.1f}%"


def build(
    out: Path, strategies: list[str] | None = None, *, jobs: list[sr.Job] | None = None
) -> dict[str, Any]:
    from bot.backtest.synthetic import SyntheticConfig  # noqa: F401, PLC0415
    from bot.data.calendars import exchange_calendars_factory  # noqa: PLC0415
    from bot.markets import build_registry  # noqa: PLC0415

    registry = build_registry(date(2026, 10, 1), baseline_factory=exchange_calendars_factory)
    chosen = (
        jobs
        if jobs is not None
        else [j for j in sr.jobs(registry) if not strategies or j.sid in strategies]
    )
    reports = out / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    all_numbers = []
    for job in chosen:
        wfr, _ = sr.run_job(registry, job, reports)
        all_numbers.append(numbers_for(job, wfr))
    (out / "numbers.json").write_text(
        json.dumps(all_numbers, indent=2, sort_keys=True), encoding="utf-8"
    )
    (out / "PACK.md").write_text(_pack_md(all_numbers), encoding="utf-8")
    files = sorted(p for p in out.rglob("*") if p.is_file() and p.name != "MANIFEST.json")
    manifest = {
        "schema": SCHEMA,
        "strategies": [n["strategy"] for n in all_numbers],
        "data": "synthetic (fixed seeds): random numbers, not market history",
        "reproduce": "python tools/transparency_pack.py verify --pack <folder>",
        "versions": _versions(),
        "files": {p.relative_to(out).as_posix(): _sha256(p) for p in files},
        "disclaimer": DISCLAIMER,
    }
    (out / "MANIFEST.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
    )
    return manifest


def verify(pack: Path, *, jobs: list[sr.Job] | None = None) -> list[str]:
    """Problems found (empty means the pack is intact and its numbers reproduce)."""
    problems: list[str] = []
    try:
        manifest = json.loads((pack / "MANIFEST.json").read_text(encoding="utf-8"))
        stored = json.loads((pack / "numbers.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"cannot read the pack: {exc}"]
    for name, digest in manifest.get("files", {}).items():
        path = pack / name
        if not path.is_file():
            problems.append(f"missing file: {name}")
        elif name != "numbers.json" and _sha256(path) != digest:
            problems.append(f"file changed since the pack was built: {name}")
        elif name == "numbers.json" and _sha256(path) != digest:
            problems.append("numbers.json was edited after the pack was built")
    if problems:
        return problems
    import tempfile  # noqa: PLC0415

    from bot.data.calendars import exchange_calendars_factory  # noqa: PLC0415
    from bot.markets import build_registry  # noqa: PLC0415

    registry = build_registry(date(2026, 10, 1), baseline_factory=exchange_calendars_factory)
    wanted = set(manifest["strategies"])
    candidates = jobs if jobs is not None else sr.jobs(registry)
    with tempfile.TemporaryDirectory() as scratch:
        recomputed = []
        for job in candidates:
            if job.sid in wanted:
                wfr, _ = sr.run_job(registry, job, Path(scratch))
                recomputed.append(numbers_for(job, wfr))
    expected = {n["strategy"]: n for n in stored}
    for n in recomputed:
        if json.loads(json.dumps(n)) != expected.get(n["strategy"]):
            problems.append(f"{n['strategy']}: the numbers do not reproduce")
    for sid in wanted - {n["strategy"] for n in recomputed}:
        problems.append(f"{sid}: cannot be re-run with this version of the code")
    return problems


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("build", "verify"):
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "build":
        out = Path(rest[rest.index("--out") + 1]) if "--out" in rest else None
        if out is None:
            print("build needs --out <folder>")
            return 2
        names = [
            a
            for i, a in enumerate(rest)
            if not a.startswith("--") and (i == 0 or rest[i - 1] != "--out")
        ]
        manifest = build(out, names or None)
        print(
            f"pack written to {out}: {len(manifest['files'])} files, strategies {', '.join(manifest['strategies'])}"
        )
        return 0
    pack = Path(rest[rest.index("--pack") + 1]) if "--pack" in rest else None
    if pack is None:
        print("verify needs --pack <folder>")
        return 2
    problems = verify(pack)
    for p in problems:
        print(f"PROBLEM: {p}")
    print(
        "pack verified: files intact and numbers reproduce"
        if not problems
        else f"{len(problems)} problem(s)"
    )
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

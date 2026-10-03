"""Loads versioned rule data from files (never hard-coded constants; bug class #6).

Layout::

    rules/<pack>/exchanges*.yaml   one or more dated versions of the pack data
    rules/<pack>/fees*.yaml        one file with all dated fee versions

Bundled defaults ship inside the package.  An optional *override directory* (refreshed daily by
the seller's update job, see ``docs/rules-data-updates.md``) takes precedence file-by-file.
The version in effect on a date is the file with the latest ``effective_from`` not after it.
Each loaded pack records a content hash and file list for the audit trail.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from pydantic import ValidationError

from bot.core.dataio import load_yaml
from bot.markets.fees import FeeSchedule
from bot.markets.schema import PackData

__all__ = [
    "BUNDLED_RULES_DIR",
    "LoadedPackData",
    "RuleDataError",
    "available_packs",
    "load_pack_data",
]

BUNDLED_RULES_DIR = Path(__file__).parent / "rules"


class RuleDataError(ValueError):
    """Rule data is missing, malformed or not effective on the requested date."""


@dataclass(frozen=True)
class LoadedPackData:
    data: PackData
    fees: FeeSchedule | None
    files: tuple[Path, ...]
    content_hash: str


def available_packs(rules_dir: Path | None = None) -> list[str]:
    names = {
        p.name for p in BUNDLED_RULES_DIR.iterdir() if p.is_dir() and not p.name.startswith("_")
    }
    if rules_dir is not None and rules_dir.is_dir():
        names |= {p.name for p in rules_dir.iterdir() if p.is_dir() and not p.name.startswith("_")}
    return sorted(names)


def _collect(pack: str, pattern: str, override_dir: Path | None) -> dict[str, Path]:
    files: dict[str, Path] = {}
    bundled = BUNDLED_RULES_DIR / pack
    if bundled.is_dir():
        files.update({p.name: p for p in sorted(bundled.glob(pattern))})
    if override_dir is not None and (override_dir / pack).is_dir():
        files.update({p.name: p for p in sorted((override_dir / pack).glob(pattern))})
    return files


def load_pack_data(pack: str, as_of: date, override_dir: Path | None = None) -> LoadedPackData:
    """Load the pack data effective on ``as_of`` (and its fee schedule, if any)."""
    exchange_files = _collect(pack, "exchanges*.yaml", override_dir)
    if not exchange_files:
        raise RuleDataError(f"no rule data found for pack '{pack}'")

    candidates: list[tuple[PackData, Path]] = []
    for path in exchange_files.values():
        try:
            data = PackData.model_validate(load_yaml(path))
        except (ValidationError, ValueError, OSError) as exc:
            raise RuleDataError(f"invalid rule data file {path}: {exc}") from exc
        if data.pack != pack:
            raise RuleDataError(f"{path} declares pack '{data.pack}', expected '{pack}'")
        if data.effective_from <= as_of:
            candidates.append((data, path))
    if not candidates:
        raise RuleDataError(f"pack '{pack}' has no data effective on {as_of}")
    data, chosen = max(candidates, key=lambda item: item[0].effective_from)

    fees: FeeSchedule | None = None
    used = [chosen]
    fee_files = _collect(pack, "fees*.yaml", override_dir)
    if fee_files:
        fee_path = list(fee_files.values())[-1]
        try:
            fees = FeeSchedule.model_validate(load_yaml(fee_path))
        except (ValidationError, ValueError, OSError) as exc:
            raise RuleDataError(f"invalid fee data file {fee_path}: {exc}") from exc
        used.append(fee_path)

    digest = hashlib.sha256()
    for path in used:
        digest.update(path.read_bytes())
    return LoadedPackData(data, fees, tuple(used), digest.hexdigest())

"""Regime detection (TASK 4 C.2): an explainable daily label per market.

``trend`` or ``range`` (from Wilder's ADX) crossed with a volatility bucket ``low`` / ``mid`` / ``high`` (the percentile of the
current ATR-to-price ratio among the last year), e.g. ``trend_high_vol``.  Every label carries the numbers behind it, so a person
can see *why* the market was labelled that way.

Look-ahead safety: the label of a bar uses that bar and earlier bars only, and is valid from the bar's *end*.  ``label_at`` never
returns a label that was not yet knowable at the time asked about.

An optional Gaussian hidden Markov model (2-4 states, fitted on a training span and applied by *filtering* so no future data leaks
into past states) gives a statistical second opinion; its states are named by volatility rank (``calm`` ... ``stressed``).
"""

from __future__ import annotations

import bisect
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from itertools import pairwise
from typing import Self

import numpy as np

from bot.core.market import Bar
from bot.learning.store import LearningStore
from bot.strategies.indicators import adx as wilder_adx
from bot.strategies.indicators import percentile_rank

__all__ = [
    "GaussianHmm",
    "RegimeConfig",
    "RegimeLabel",
    "RegimeService",
    "classify",
    "hmm_features",
    "hmm_labels",
    "label_series",
]

_HUNDRED = Decimal(100)
HMM_NAMES: dict[int, tuple[str, ...]] = {
    2: ("calm", "stressed"),
    3: ("calm", "normal", "stressed"),
    4: ("calm", "normal", "turbulent", "stressed"),
}


@dataclass(frozen=True)
class RegimeConfig:
    adx_period: int = 14
    trend_adx: Decimal = Decimal(25)  # ADX at or above this is a trend
    atr_period: int = 14
    vol_window: int = 252  # bars the volatility percentile is ranked over
    low_percentile: Decimal = Decimal(33)
    high_percentile: Decimal = Decimal(67)
    min_vol_history: int = (
        60  # fewer ranked bars than this: volatility is "mid" and the label says so
    )

    def __post_init__(self) -> None:
        if not Decimal(0) < self.low_percentile < self.high_percentile < _HUNDRED:
            raise ValueError("percentile cut-offs must satisfy 0 < low < high < 100")


@dataclass(frozen=True)
class RegimeLabel:
    trend: str  # "trend" | "range"
    volatility: str  # "low" | "mid" | "high"
    adx: Decimal
    vol_percentile: Decimal | None
    direction: str  # "up" | "down" | "flat": slope of the close over the ADX period (context, not part of the label)

    @property
    def label(self) -> str:
        return f"{self.trend}_{self.volatility}_vol"

    def explain(self) -> str:
        vol = (
            "not enough history"
            if self.vol_percentile is None
            else f"{self.vol_percentile:.0f}th percentile"
        )
        return f"ADX {self.adx:.1f} -> {self.trend} ({self.direction}); volatility {vol} -> {self.volatility}"


def _atr_ratios(bars: Sequence[Bar], period: int) -> list[Decimal]:
    """ATR / close per bar (Wilder smoothing, causal); empty until ``period`` true ranges exist."""
    out: list[Decimal] = []
    atr: Decimal | None = None
    seed: list[Decimal] = []
    for i, bar in enumerate(bars):
        if i == 0:
            continue
        prev = bars[i - 1].close
        tr = max(bar.high - bar.low, abs(bar.high - prev), abs(bar.low - prev))
        if atr is None:
            seed.append(tr)
            if len(seed) == period:
                atr = sum(seed, Decimal(0)) / period
        else:
            atr = (atr * (period - 1) + tr) / period
        if atr is not None and bar.close > 0:
            out.append(atr / bar.close)
    return out


def classify(bars: Sequence[Bar], cfg: RegimeConfig | None = None) -> RegimeLabel | None:
    """The regime as of the last bar, or ``None`` if there is not enough history for ADX."""
    cfg = cfg or RegimeConfig()
    window = bars[
        -(cfg.adx_period * 6 + 1) :
    ]  # Wilder smoothing converges; no need to recompute from the start
    adx_value = wilder_adx(window, cfg.adx_period)
    if adx_value is None:
        return None
    ratios = _atr_ratios(bars[-(cfg.vol_window + cfg.atr_period + 1) :], cfg.atr_period)
    percentile = (
        percentile_rank(ratios, min(cfg.vol_window, len(ratios))) if len(ratios) >= 2 else None
    )
    if percentile is None or len(ratios) < cfg.min_vol_history:
        vol, shown = "mid", None
    else:
        shown = percentile
        vol = (
            "low"
            if percentile < cfg.low_percentile
            else "high"
            if percentile >= cfg.high_percentile
            else "mid"
        )
    base = bars[-1 - cfg.adx_period].close if len(bars) > cfg.adx_period else bars[0].close
    move = (bars[-1].close - base) / base if base > 0 else Decimal(0)
    direction = "up" if move > Decimal("0.01") else "down" if move < Decimal("-0.01") else "flat"
    return RegimeLabel(
        "trend" if adx_value >= cfg.trend_adx else "range", vol, adx_value, shown, direction
    )


def label_series(
    bars: Sequence[Bar], cfg: RegimeConfig | None = None
) -> list[tuple[datetime, RegimeLabel]]:
    """``(valid_from, label)`` for every bar with enough history; ``valid_from`` is the bar's end time."""
    cfg = cfg or RegimeConfig()
    out: list[tuple[datetime, RegimeLabel]] = []
    for i in range(len(bars)):
        label = classify(bars[: i + 1], cfg)
        if label is not None:
            out.append((bars[i].end_ts, label))
    return out


class RegimeService:
    """Keeps the latest labels per market in the learning store, and answers "what was the regime at time t?"."""

    def __init__(
        self, store: LearningStore, cfg: RegimeConfig | None = None, keep: int = 800
    ) -> None:
        self._store, self._cfg, self._keep = store, cfg or RegimeConfig(), keep
        self._cache: dict[str, tuple[list[str], list[str]]] = {}  # market -> (iso stamps, labels)

    def _load(self, market: str) -> tuple[list[str], list[str]]:
        if market not in self._cache:
            raw = self._store.get(f"regime.{market}") or {}
            self._cache[market] = (list(raw.get("at", [])), list(raw.get("label", [])))
        return self._cache[market]

    def update(self, market: str, bars: Sequence[Bar]) -> RegimeLabel | None:
        """Label every bar not yet labelled, store the labels, and return the latest one."""
        stamps, labels = self._load(market)
        latest: RegimeLabel | None = None
        known = stamps[-1] if stamps else ""
        for i in range(len(bars)):
            when = bars[i].end_ts.isoformat()
            if when <= known:
                continue
            found = classify(bars[: i + 1], self._cfg)
            if found is None:
                continue
            stamps.append(when)
            labels.append(found.label)
            latest = found
        if latest is not None:
            del stamps[: -self._keep], labels[: -self._keep]
            self._store.put(f"regime.{market}", {"at": stamps, "label": labels})
        return latest or (classify(bars, self._cfg) if bars else None)

    def label_at(self, market: str, when: datetime) -> str | None:
        """The regime label that was knowable at ``when`` (never a later one), or ``None``."""
        stamps, labels = self._load(market)
        index = bisect.bisect_right(stamps, when.isoformat()) - 1
        return labels[index] if index >= 0 else None


# ---------------------------------------------------------------------------- optional HMM
def hmm_features(bars: Sequence[Bar]) -> np.ndarray:
    """Per-bar features ``[log return, log(ATR-ratio-like range)]`` (shape ``(len(bars) - 1, 2)``)."""
    if any(b.close <= 0 for b in bars):
        raise ValueError("HMM regimes need positive prices")
    rows = []
    for prev, cur in pairwise(bars):
        ret = math.log(float(cur.close / prev.close))
        rng = math.log(max(float((cur.high - cur.low) / cur.close), 1e-6))
        rows.append((ret, rng))
    return np.array(rows, dtype=np.float64)


class GaussianHmm:
    """A small diagonal-covariance Gaussian HMM trained with Baum-Welch; states are ordered by feature-1 mean (volatility)."""

    def __init__(self, n_states: int = 3, *, iterations: int = 60, seed: int = 7) -> None:
        if n_states not in HMM_NAMES:
            raise ValueError("choose 2, 3 or 4 states")
        self.k, self.iterations, self.seed = n_states, iterations, seed
        self.start = np.full(n_states, 1.0 / n_states)
        self.trans = np.full((n_states, n_states), 0.1 / max(n_states - 1, 1))
        np.fill_diagonal(self.trans, 0.9)
        self.mean = np.zeros((n_states, 2))
        self.var = np.ones((n_states, 2))
        self._fitted = False

    @property
    def names(self) -> tuple[str, ...]:
        return HMM_NAMES[self.k]

    def _emission(self, x: np.ndarray) -> np.ndarray:
        diff = x[:, None, :] - self.mean[None, :, :]
        logp = -0.5 * (np.log(2 * math.pi * self.var)[None] + diff**2 / self.var[None]).sum(axis=2)
        return np.exp(logp - logp.max(axis=1, keepdims=True)) + 1e-300

    def fit(self, x: np.ndarray) -> Self:
        if len(x) < 10 * self.k:
            raise ValueError("not enough observations to fit the HMM")
        order = np.argsort(x[:, 1])  # initialise by volatility quantiles: deterministic
        for s, chunk in enumerate(np.array_split(order, self.k)):
            self.mean[s] = x[chunk].mean(axis=0)
            self.var[s] = x[chunk].var(axis=0) + 1e-8
        for _ in range(self.iterations):
            b = self._emission(x)
            alpha = np.zeros_like(b)
            scale = np.zeros(len(x))
            alpha[0] = self.start * b[0]
            scale[0] = alpha[0].sum()
            alpha[0] /= scale[0]
            for t in range(1, len(x)):
                alpha[t] = (alpha[t - 1] @ self.trans) * b[t]
                scale[t] = alpha[t].sum()
                alpha[t] /= scale[t]
            beta = np.ones_like(b)
            for t in range(len(x) - 2, -1, -1):
                beta[t] = (self.trans @ (b[t + 1] * beta[t + 1])) / scale[t + 1]
            gamma = alpha * beta
            gamma /= gamma.sum(axis=1, keepdims=True)
            xi = np.zeros((self.k, self.k))
            for t in range(len(x) - 1):
                m = alpha[t][:, None] * self.trans * (b[t + 1] * beta[t + 1])[None, :]
                xi += m / m.sum()
            self.start = gamma[0] + 1e-12
            self.start /= self.start.sum()
            self.trans = xi + 1e-12
            self.trans /= self.trans.sum(axis=1, keepdims=True)
            weight = gamma.sum(axis=0)[:, None]
            self.mean = (gamma.T @ x) / weight
            self.var = (gamma.T @ (x**2)) / weight - self.mean**2 + 1e-8
        rank = np.argsort(self.mean[:, 1])  # canonical order: calmest first
        self.start, self.mean, self.var = self.start[rank], self.mean[rank], self.var[rank]
        self.trans = self.trans[rank][:, rank]
        self._fitted = True
        return self

    def filter(self, x: np.ndarray) -> np.ndarray:
        """Filtered state probabilities ``P(state_t | x_1..x_t)``: uses no data after ``t``."""
        if not self._fitted:
            raise RuntimeError("fit the model first")
        b = self._emission(x)
        out = np.zeros_like(b)
        out[0] = self.start * b[0]
        out[0] /= out[0].sum()
        for t in range(1, len(x)):
            out[t] = (out[t - 1] @ self.trans) * b[t]
            out[t] /= out[t].sum()
        return out


def hmm_labels(
    bars: Sequence[Bar], *, n_states: int = 3, train_bars: int | None = None, seed: int = 7
) -> list[tuple[datetime, str]]:
    """Fit on the first ``train_bars`` bars (default 60 %), then label every later bar by filtering."""
    features = hmm_features(bars)
    train = train_bars if train_bars is not None else int(len(features) * 0.6)
    model = GaussianHmm(n_states, seed=seed).fit(features[:train])
    probs = model.filter(features)
    stamps = [b.end_ts for b in bars[1:]][: len(features)]
    return [(stamps[i], model.names[int(np.argmax(probs[i]))]) for i in range(train, len(features))]

"""Price levels for the band-retest strategy: local tops/bottoms, weekly zones, manual levels.

Every automatic level is strictly causal: a pivot at bar ``i`` (``left``/``right`` bars on
each side) only becomes visible once bar ``i + right`` has closed.

* Local tops/bottoms (4h, 1d) act as take-profit obstacles while they are unbroken, i.e.
  until a later candle *closes* beyond them.
* Weekly zones come from 1w pivots that line up: at least ``min_touches`` weekly tops or
  bottoms within ``cluster_pct`` of each other. They never expire: a broken support often
  becomes resistance (and vice versa), like the rectangles drawn on the weekly chart.
* Manual levels are read from ``config/levels.yaml``. They are drawn with hindsight, so
  the backtest does NOT use them (that would be look-ahead); they are for live/paper use.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import yaml


@dataclass(frozen=True)
class PivotSet:
    """Causal pivots of one timeframe, as parallel arrays."""

    price: np.ndarray  # float64
    is_high: np.ndarray  # bool
    active_from_ns: np.ndarray  # int64, close time of the confirmation bar
    active_until_ns: np.ndarray  # int64, close time of the first bar closing beyond (or max)

    def active(self, t_ns: int) -> tuple[np.ndarray, np.ndarray]:
        mask = (self.active_from_ns <= t_ns) & (t_ns < self.active_until_ns)
        return self.price[mask], self.is_high[mask]


_NEVER = np.iinfo(np.int64).max


@dataclass(frozen=True)
class ZoneSet:
    """Horizontal zones ``[low, high]`` visible in ``[active_from_ns, active_until_ns)``."""

    low: np.ndarray
    high: np.ndarray
    active_from_ns: np.ndarray
    active_until_ns: np.ndarray

    def active(self, t_ns: int) -> tuple[np.ndarray, np.ndarray]:
        mask = (self.active_from_ns <= t_ns) & (t_ns < self.active_until_ns)
        return self.low[mask], self.high[mask]

    @staticmethod
    def empty() -> ZoneSet:
        e = np.array([], dtype=np.float64)
        i = np.array([], dtype=np.int64)
        return ZoneSet(e, e, i, i)


def find_pivots(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    close_ns: np.ndarray,
    left: int,
    right: int,
    *,
    expire_on_break: bool = True,
) -> PivotSet:
    """Detect swing highs/lows (strictly higher than ``left`` bars before, >= ``right`` after)."""
    n = len(high)
    prices: list[float] = []
    kinds: list[bool] = []
    froms: list[int] = []
    untils: list[int] = []
    for i in range(left, n - right):
        conf = i + right
        h = high[i]
        if h > high[i - left : i].max() and h >= high[i + 1 : conf + 1].max():
            until = _NEVER
            if expire_on_break:
                after = np.nonzero(close[conf + 1 :] > h)[0]
                if after.size:
                    until = int(close_ns[conf + 1 + after[0]])
            prices.append(float(h))
            kinds.append(True)
            froms.append(int(close_ns[conf]))
            untils.append(until)
        lo = low[i]
        if lo < low[i - left : i].min() and lo <= low[i + 1 : conf + 1].min():
            until = _NEVER
            if expire_on_break:
                after = np.nonzero(close[conf + 1 :] < lo)[0]
                if after.size:
                    until = int(close_ns[conf + 1 + after[0]])
            prices.append(float(lo))
            kinds.append(False)
            froms.append(int(close_ns[conf]))
            untils.append(until)
    return PivotSet(
        np.array(prices, dtype=np.float64),
        np.array(kinds, dtype=bool),
        np.array(froms, dtype=np.int64),
        np.array(untils, dtype=np.int64),
    )


def wilder_atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    """Wilder ATR; value ``i`` uses candles up to and including ``i`` (NaN during warm-up)."""
    pc = np.roll(close, 1)
    tr = np.maximum(high - low, np.maximum(np.abs(high - pc), np.abs(low - pc))).copy()
    tr[0] = high[0] - low[0]
    out = np.empty(len(tr), dtype=np.float64)
    acc = tr[0]
    for i, x in enumerate(tr):
        acc = x if i == 0 else acc + (x - acc) / period
        out[i] = acc
    out[:period] = np.nan
    return out


def find_swings(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    close_ns: np.ndarray,
    atr: np.ndarray,
    k: float,
    *,
    expire_on_break: bool = True,
) -> PivotSet:
    """Swing tops/bottoms by the size of the move away from them ("zigzag"), not by bar count.

    While price rises the highest high is the candidate top. It becomes a top once a candle
    closes at least ``k`` times the ATR below it; from then on the lowest low is the candidate
    bottom, confirmed by a close ``k`` ATR above it. Tops and bottoms therefore alternate and
    each one stands for a move of at least ``k`` ATR. Causal: a swing is visible from the
    close of its confirming candle, and ``atr[i]`` must only use candles up to ``i``.
    """
    n = len(high)
    prices: list[float] = []
    kinds: list[bool] = []
    froms: list[int] = []
    untils: list[int] = []

    def add(price: float, is_high: bool, conf: int) -> None:
        until = _NEVER
        if expire_on_break:
            rest = close[conf + 1 :]
            after = np.nonzero(rest > price if is_high else rest < price)[0]
            if after.size:
                until = int(close_ns[conf + 1 + after[0]])
        prices.append(float(price))
        kinds.append(is_high)
        froms.append(int(close_ns[conf]))
        untils.append(until)

    leg = 0  # +1: looking for a top, -1: looking for a bottom, 0: no swing yet
    hi_i = lo_i = 0
    for i in range(n):
        a = atr[i]
        if np.isnan(a):
            hi_i = lo_i = i
            continue
        if leg != -1 and high[i] >= high[hi_i]:
            hi_i = i
        if leg != 1 and low[i] <= low[lo_i]:
            lo_i = i
        if leg != -1 and close[i] <= high[hi_i] - k * a and i > hi_i:
            add(high[hi_i], True, i)
            leg = -1
            lo_i = hi_i + 1 + int(np.argmin(low[hi_i + 1 : i + 1]))
        elif leg != 1 and close[i] >= low[lo_i] + k * a and i > lo_i:
            add(low[lo_i], False, i)
            leg = 1
            hi_i = lo_i + 1 + int(np.argmax(high[lo_i + 1 : i + 1]))
    return PivotSet(
        np.array(prices, dtype=np.float64),
        np.array(kinds, dtype=bool),
        np.array(froms, dtype=np.int64),
        np.array(untils, dtype=np.int64),
    )


def weekly_zones(
    pivots: PivotSet,
    half_width_pct: float,
    cluster_pct: float = 0.02,
    min_touches: int = 2,
) -> ZoneSet:
    """Cluster weekly pivots into zones, strictly in the order they were confirmed.

    A pivot joins the first existing cluster whose centre lies within ``cluster_pct``;
    otherwise it starts a new one. A cluster becomes a visible zone once it holds
    ``min_touches`` pivots. Each time a pivot is added the zone is re-drawn (the previous
    version ends, the wider one starts), so nothing is known before it happened.
    The zone spans the member prices, padded by ``half_width_pct``.
    """
    order = np.argsort(pivots.active_from_ns, kind="stable")
    clusters: list[list[float]] = []
    open_zone: dict[int, int] = {}  # cluster index -> row index of its current zone
    lows: list[float] = []
    highs: list[float] = []
    froms: list[int] = []
    untils: list[int] = []
    for i in order:
        price, t = float(pivots.price[i]), int(pivots.active_from_ns[i])
        ci = -1
        for k, members in enumerate(clusters):
            centre = sum(members) / len(members)
            if abs(price - centre) / centre <= cluster_pct:
                ci = k
                break
        if ci < 0:
            clusters.append([price])
            ci = len(clusters) - 1
        else:
            clusters[ci].append(price)
        members = clusters[ci]
        if len(members) >= min_touches:
            if ci in open_zone:
                untils[open_zone[ci]] = t
            open_zone[ci] = len(lows)
            lows.append(min(members) * (1.0 - half_width_pct))
            highs.append(max(members) * (1.0 + half_width_pct))
            froms.append(t)
            untils.append(_NEVER)
    return ZoneSet(
        np.array(lows, dtype=np.float64),
        np.array(highs, dtype=np.float64),
        np.array(froms, dtype=np.int64),
        np.array(untils, dtype=np.int64),
    )


def weekly_touch_zones(
    high: np.ndarray,
    low: np.ndarray,
    close_ns: np.ndarray,
    tol_pct: float,
    min_gap: int,
    max_pair_age: int,
    life: int,
    half_width_pct: float,
) -> ZoneSet:
    """Zones where two weekly lows (or two weekly highs) land on almost the same price.

    Unlike ``weekly_zones`` this needs no swing pivot, so a level still counts when a
    deeper spike sits right next to it. A week's low (high) forms a zone with an earlier
    weekly low (high) within ``tol_pct``, at least ``min_gap`` and at most ``max_pair_age``
    weeks back. The zone is visible from the close of the later week and expires ``life``
    weeks after its last touch; a new touch widens and renews it. Strictly causal.
    """
    week_ns = int(np.median(np.diff(close_ns))) if len(close_ns) > 1 else 0
    live: list[list[float]] = []  # [low, high, last_touch_idx, row of current version]
    lows: list[float] = []
    highs: list[float] = []
    froms: list[int] = []
    untils: list[int] = []
    for i in range(len(low)):
        t = int(close_ns[i])
        for arr in (low, high):
            x = float(arr[i])
            prev = arr[max(0, i - max_pair_age) : max(0, i - min_gap + 1)]
            near = prev[np.abs(prev - x) <= tol_pct * x]
            if not near.size:
                continue
            a, b = min(float(near.min()), x), max(float(near.max()), x)
            for z in live:
                if z[2] + life >= i and a <= z[1] * (1 + tol_pct) and b >= z[0] * (1 - tol_pct):
                    z[0], z[1], z[2] = min(z[0], a), max(z[1], b), i
                    untils[int(z[3])] = t
                    a, b = z[0], z[1]
                    break
            else:
                z = [a, b, i, 0]
                live.append(z)
            z[3] = len(lows)
            lows.append(a * (1.0 - half_width_pct))
            highs.append(b * (1.0 + half_width_pct))
            froms.append(t)
            untils.append(t + life * week_ns)
    return ZoneSet(
        np.array(lows, dtype=np.float64),
        np.array(highs, dtype=np.float64),
        np.array(froms, dtype=np.int64),
        np.array(untils, dtype=np.int64),
    )


def concat_zones(a: ZoneSet, b: ZoneSet) -> ZoneSet:
    return ZoneSet(
        np.concatenate([a.low, b.low]),
        np.concatenate([a.high, b.high]),
        np.concatenate([a.active_from_ns, b.active_from_ns]),
        np.concatenate([a.active_until_ns, b.active_until_ns]),
    )


def load_manual_levels(path: str | Path, symbol: str) -> ZoneSet:
    """Read manual levels for ``symbol`` from YAML (a price or a ``[low, high]`` pair per entry)."""
    p = Path(path)
    if not p.exists():
        return ZoneSet.empty()
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    entries = data.get(symbol) or []
    lows, highs = [], []
    for e in entries:
        if isinstance(e, (list, tuple)) and len(e) == 2:
            a, b = float(e[0]), float(e[1])
            lows.append(min(a, b))
            highs.append(max(a, b))
        else:
            v = float(e)
            lows.append(v)
            highs.append(v)
    return ZoneSet(
        np.array(lows, dtype=np.float64),
        np.array(highs, dtype=np.float64),
        np.zeros(len(lows), dtype=np.int64),
        np.full(len(lows), _NEVER, dtype=np.int64),
    )

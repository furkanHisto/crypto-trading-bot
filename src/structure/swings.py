"""Strictly causal swing/pivot detection, horizontal S/R clustering, and causal zone hygiene."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from src.config import timeframe_to_timedelta

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)

DEFAULT_SR_MAX_AGE_BARS: dict[str, int] = {
    "1h": 200,
    "4h": 180,
    "1d": 180,
}


class SwingPivot(BaseModel):
    """A single causal swing high or low, strictly confirmed at ``pivot_index + right``."""

    kind: Literal["HIGH", "LOW"]
    timeframe: str
    pivot_index: int = Field(..., ge=0)
    confirmed_index: int = Field(..., ge=0)
    pivot_time_utc: datetime
    confirmed_time_utc: datetime
    price: float = Field(..., gt=0.0)


class SRZone(BaseModel):
    """Horizontal support/resistance zone clustered causally from confirmed swings."""

    timeframe: str
    price_center: float = Field(..., gt=0.0)
    price_low: float = Field(..., gt=0.0)
    price_high: float = Field(..., gt=0.0)
    touch_count: int = Field(..., ge=1)
    first_confirmed_time_utc: datetime
    last_confirmed_time_utc: datetime
    last_touch_time_utc: datetime
    breach_count: int = Field(default=0, ge=0)
    zone_type: Literal["SUPPORT", "RESISTANCE", "FLIP"]
    pivot_prices: list[float] = Field(default_factory=list)


def _derive_close_times_utc(df: pd.DataFrame, timeframe: str) -> pd.Series:
    """Explicitly compute UTC close_time = open timestamp + timeframe duration."""
    if "timestamp" not in df.columns:
        raise ValueError("DataFrame must contain a 'timestamp' column.")
    open_ts = pd.to_datetime(df["timestamp"], utc=True)
    return open_ts + timeframe_to_timedelta(timeframe)


def detect_causal_swings(
    df: pd.DataFrame,
    timeframe: str,
    left: int = 3,
    right: int = 3,
) -> list[SwingPivot]:
    """Detect swing highs and lows with strict causality.

    A pivot at index ``i`` is ONLY confirmed and visible at index ``i + right``
    (once the ``right``-th confirmation candle has closed). No data beyond
    ``i + right`` is ever inspected.
    """
    if left < 1 or right < 1:
        raise ValueError(f"left and right must be >= 1, got left={left}, right={right}")

    if "is_closed" in df.columns and len(df) > 0 and (~df["is_closed"].astype(bool)).any():
        raise ValueError("Closed-candle invariant violated: cannot detect swings on unclosed bars.")

    n = len(df)
    if n < left + right + 1:
        return []

    highs = df["high"].to_numpy(dtype=np.float64, copy=False)
    lows = df["low"].to_numpy(dtype=np.float64, copy=False)
    close_times = _derive_close_times_utc(df, timeframe)

    swings: list[SwingPivot] = []
    tf_norm = timeframe.strip().lower()

    for confirmed_idx in range(left + right, n):
        pivot_idx = confirmed_idx - right
        left_slice_start = pivot_idx - left
        right_slice_end = confirmed_idx + 1  # inclusive of pivot_idx + right

        # High pivot: strictly greater than all `left` prior bars and >= all `right` following bars.
        p_high = highs[pivot_idx]
        if not np.isnan(p_high):
            left_highs = highs[left_slice_start:pivot_idx]
            right_highs = highs[pivot_idx + 1 : right_slice_end]
            if (
                not np.isnan(left_highs).any()
                and not np.isnan(right_highs).any()
                and p_high > float(np.max(left_highs))
                and p_high >= float(np.max(right_highs))
            ):
                swings.append(
                    SwingPivot(
                        kind="HIGH",
                        timeframe=tf_norm,
                        pivot_index=pivot_idx,
                        confirmed_index=confirmed_idx,
                        pivot_time_utc=close_times.iloc[pivot_idx].to_pydatetime(),
                        confirmed_time_utc=close_times.iloc[confirmed_idx].to_pydatetime(),
                        price=float(p_high),
                    )
                )

        # Low pivot: strictly lower than all `left` prior bars and <= all `right` following bars.
        p_low = lows[pivot_idx]
        if not np.isnan(p_low):
            left_lows = lows[left_slice_start:pivot_idx]
            right_lows = lows[pivot_idx + 1 : right_slice_end]
            if (
                not np.isnan(left_lows).any()
                and not np.isnan(right_lows).any()
                and p_low < float(np.min(left_lows))
                and p_low <= float(np.min(right_lows))
            ):
                swings.append(
                    SwingPivot(
                        kind="LOW",
                        timeframe=tf_norm,
                        pivot_index=pivot_idx,
                        confirmed_index=confirmed_idx,
                        pivot_time_utc=close_times.iloc[pivot_idx].to_pydatetime(),
                        confirmed_time_utc=close_times.iloc[confirmed_idx].to_pydatetime(),
                        price=float(p_low),
                    )
                )

    return swings


def attach_causal_swing_columns(
    df: pd.DataFrame,
    swings: list[SwingPivot],
    inplace: bool = False,
) -> pd.DataFrame:
    """Attach causal confirmed swing markers and running last-confirmed swing levels."""
    out = df if inplace else df.copy()
    n = len(out)
    swing_high_confirmed = np.zeros(n, dtype=bool)
    swing_low_confirmed = np.zeros(n, dtype=bool)
    last_swing_high = np.full(n, np.nan, dtype=np.float64)
    last_swing_low = np.full(n, np.nan, dtype=np.float64)

    for pivot in swings:
        idx = pivot.confirmed_index
        if 0 <= idx < n:
            if pivot.kind == "HIGH":
                swing_high_confirmed[idx] = True
                last_swing_high[idx] = pivot.price
            else:
                swing_low_confirmed[idx] = True
                last_swing_low[idx] = pivot.price

    out["swing_high_confirmed"] = swing_high_confirmed
    out["swing_low_confirmed"] = swing_low_confirmed
    out["last_swing_high"] = pd.Series(last_swing_high, index=out.index).ffill()
    out["last_swing_low"] = pd.Series(last_swing_low, index=out.index).ffill()
    return out


def _to_utc_ns_array(series: pd.Series) -> np.ndarray:
    """Convert a UTC-aware (or convertible) datetime Series to int64 nanoseconds."""
    if isinstance(series.dtype, pd.DatetimeTZDtype):
        utc_series = series.dt.tz_convert("UTC") if str(series.dt.tz) != "UTC" else series
    else:
        utc_series = pd.to_datetime(series, utc=True)
    return utc_series.dt.as_unit("ns").to_numpy(dtype=np.int64, copy=False)


def _dt_to_utc_ns(dt: datetime) -> int:
    """Convert a timezone-aware datetime to exact UTC int64 nanoseconds without pandas overhead."""
    if dt.tzinfo is None:
        raise ValueError("Timestamp must be timezone-aware (UTC).")
    if isinstance(dt, pd.Timestamp):
        return int(dt.tz_convert("UTC").as_unit("ns").value)
    utc_dt = dt if dt.tzinfo is UTC else dt.astimezone(UTC)
    delta = utc_dt - _EPOCH_UTC
    return ((delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1_000


def _filter_unbroken_from_arrays(
    *,
    pivots: list[SwingPivot],
    close_ns: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    is_monotonic: bool,
    as_of_ns: int,
) -> list[SwingPivot]:
    if not pivots or len(close_ns) == 0:
        return []

    eligible = [p for p in pivots if _dt_to_utc_ns(p.confirmed_time_utc) <= as_of_ns]
    if not eligible:
        return []

    if is_monotonic:
        end_idx = int(np.searchsorted(close_ns, as_of_ns, side="right"))
        if end_idx == 0:
            return []
        sub_close_ns = close_ns[:end_idx]
        sub_highs = highs[:end_idx]
        sub_lows = lows[:end_idx]
    else:
        causal_mask = close_ns <= as_of_ns
        if not causal_mask.any():
            return []
        order = np.argsort(close_ns[causal_mask], kind="mergesort")
        sub_close_ns = close_ns[causal_mask][order]
        sub_highs = highs[causal_mask][order]
        sub_lows = lows[causal_mask][order]
        end_idx = len(sub_close_ns)

    # Suffix extrema strictly within the causal prefix [0, end_idx); NaN propagates like ndarray.max/min.
    suffix_max = np.maximum.accumulate(sub_highs[::-1])[::-1]
    suffix_min = np.minimum.accumulate(sub_lows[::-1])[::-1]

    pivot_ns = np.fromiter(
        (_dt_to_utc_ns(p.pivot_time_utc) for p in eligible),
        dtype=np.int64,
        count=len(eligible),
    )
    start_indices = np.searchsorted(sub_close_ns, pivot_ns, side="right")

    unbroken: list[SwingPivot] = []
    for p, start_idx in zip(eligible, start_indices, strict=True):
        idx = int(start_idx)
        if idx >= end_idx:
            unbroken.append(p)
            continue
        if (p.kind == "HIGH" and float(suffix_max[idx]) <= p.price) or (
            p.kind == "LOW" and float(suffix_min[idx]) >= p.price
        ):
            unbroken.append(p)
    return unbroken


def _count_breaches_from_arrays(
    *,
    zone: SRZone,
    close_ns: np.ndarray,
    all_closes: np.ndarray,
    is_monotonic: bool,
    as_of_ns: int,
) -> int:
    if len(close_ns) == 0:
        return 0
    start_ns = _dt_to_utc_ns(zone.first_confirmed_time_utc)
    if start_ns > as_of_ns:
        return 0

    if is_monotonic:
        lo = int(np.searchsorted(close_ns, start_ns, side="left"))
        hi = int(np.searchsorted(close_ns, as_of_ns, side="right"))
        if lo >= hi:
            return 0
        closes = all_closes[lo:hi]
    else:
        mask = (close_ns >= start_ns) & (close_ns <= as_of_ns)
        if not mask.any():
            return 0
        closes = all_closes[mask]

    p_hi = zone.price_high
    p_lo = zone.price_low
    above = closes > p_hi
    below = closes < p_lo
    either = above | below
    if int(np.count_nonzero(either)) < 2:
        return 0
    sides = above[either]
    return int(np.count_nonzero(sides[1:] != sides[:-1]))


def filter_unbroken_pivots(
    pivots: list[SwingPivot],
    df_with_close_time: pd.DataFrame,
    as_of_time_utc: datetime,
) -> list[SwingPivot]:
    """Return strictly causal pivots confirmed <= ``as_of_time_utc`` not swept by later bars.

    Uses ``np.searchsorted`` and backward suffix max/min strictly over ``[:end_idx]``
    where ``close_time_utc <= as_of_time_utc`` — zero future rows are ever accessed.
    """
    as_of_ns = _dt_to_utc_ns(as_of_time_utc)
    if not pivots or df_with_close_time.empty:
        return []
    close_series = df_with_close_time["close_time_utc"]
    return _filter_unbroken_from_arrays(
        pivots=pivots,
        close_ns=_to_utc_ns_array(close_series),
        highs=df_with_close_time["high"].to_numpy(dtype=np.float64, copy=False),
        lows=df_with_close_time["low"].to_numpy(dtype=np.float64, copy=False),
        is_monotonic=bool(close_series.is_monotonic_increasing),
        as_of_ns=as_of_ns,
    )


def count_causal_zone_breaches(
    zone: SRZone,
    df_with_close_time: pd.DataFrame,
    as_of_time_utc: datetime,
) -> int:
    """Count clean closed-bar transitions across ``[zone.price_low, zone.price_high]``.

    Strictly inspects ONLY closed bars with
    ``zone.first_confirmed_time_utc <= close_time_utc <= as_of_time_utc`` (0% look-ahead).
    A breach is recorded whenever price transitions from closing ``< price_low`` to closing
    ``> price_high`` or from closing ``> price_high`` to closing ``< price_low``.
    """
    if df_with_close_time.empty:
        return 0
    as_of_ns = _dt_to_utc_ns(as_of_time_utc)
    close_series = df_with_close_time["close_time_utc"]
    return _count_breaches_from_arrays(
        zone=zone,
        close_ns=_to_utc_ns_array(close_series),
        all_closes=df_with_close_time["close"].to_numpy(dtype=np.float64, copy=False),
        is_monotonic=bool(close_series.is_monotonic_increasing),
        as_of_ns=as_of_ns,
    )


def build_causal_sr_zones(
    pivots: list[SwingPivot],
    atr_value: float,
    as_of_time_utc: datetime,
    tolerance_atr: float = 0.35,
    timeframe: str | None = None,
) -> list[SRZone]:
    """Cluster confirmed pivots strictly up to ``as_of_time_utc`` into horizontal S/R zones.

    Chronological greedy clustering guarantees 0% look-ahead bias: adding or mutating
    pivots confirmed after ``as_of_time_utc`` produces zero change in the returned zones.
    """
    if np.isnan(atr_value) or atr_value <= 0.0:
        return []

    as_of_ns = _dt_to_utc_ns(as_of_time_utc)
    tf_filter = timeframe.strip().lower() if timeframe is not None else None
    eligible = [
        p
        for p in pivots
        if _dt_to_utc_ns(p.confirmed_time_utc) <= as_of_ns
        and (tf_filter is None or p.timeframe == tf_filter)
    ]
    if not eligible:
        return []

    eligible.sort(key=lambda p: (p.confirmed_time_utc, p.pivot_index, p.kind))
    tolerance = tolerance_atr * float(atr_value)

    n_elig = len(eligible)
    centers_arr = np.empty(n_elig, dtype=np.float64)
    sums: list[float] = []
    counts: list[int] = []
    prices_list: list[list[float]] = []
    kinds_list: list[set[str]] = []
    tfs_list: list[str] = []
    first_confs: list[datetime] = []
    last_confs: list[datetime] = []
    n_clusters = 0

    for pivot in eligible:
        px = pivot.price
        best_idx = -1
        if n_clusters > 0:
            diffs = np.abs(centers_arr[:n_clusters] - px)
            cand_idx = int(np.argmin(diffs))
            if float(diffs[cand_idx]) <= tolerance:
                best_idx = cand_idx

        if best_idx < 0:
            centers_arr[n_clusters] = px
            sums.append(px)
            counts.append(1)
            prices_list.append([px])
            kinds_list.append({pivot.kind})
            tfs_list.append(pivot.timeframe)
            first_confs.append(pivot.confirmed_time_utc)
            last_confs.append(pivot.confirmed_time_utc)
            n_clusters += 1
        else:
            new_sum = sums[best_idx] + px
            new_cnt = counts[best_idx] + 1
            sums[best_idx] = new_sum
            counts[best_idx] = new_cnt
            centers_arr[best_idx] = new_sum / new_cnt
            prices_list[best_idx].append(px)
            kinds_list[best_idx].add(pivot.kind)
            last_confs[best_idx] = max(last_confs[best_idx], pivot.confirmed_time_utc)

    zones: list[SRZone] = []
    for i in range(n_clusters):
        prices = prices_list[i]
        kinds = kinds_list[i]
        if kinds == {"HIGH"}:
            ztype: Literal["SUPPORT", "RESISTANCE", "FLIP"] = "RESISTANCE"
        elif kinds == {"LOW"}:
            ztype = "SUPPORT"
        else:
            ztype = "FLIP"

        last_conf = last_confs[i]
        zones.append(
            SRZone(
                timeframe=tfs_list[i],
                price_center=float(centers_arr[i]),
                price_low=float(min(prices)),
                price_high=float(max(prices)),
                touch_count=counts[i],
                first_confirmed_time_utc=first_confs[i],
                last_confirmed_time_utc=last_conf,
                last_touch_time_utc=last_conf,
                breach_count=0,
                zone_type=ztype,
                pivot_prices=prices,
            )
        )

    zones.sort(key=lambda z: z.price_center)
    return zones


def get_active_sr_zones(
    *,
    pivots: list[SwingPivot],
    df_with_close_time: pd.DataFrame,
    atr_value: float,
    as_of_time_utc: datetime,
    timeframe: str,
    tolerance_atr: float = 0.35,
    max_age_bars: int | None = None,
    max_zone_breaches: int = 3,
) -> list[SRZone]:
    """Build and filter strictly causal active S/R zones with recency & breach-decay hygiene.

    A zone is active as of ``as_of_time_utc`` iff ALL hold:
      1. ``touch_count >= 2`` OR backed by an unbroken causal pivot.
      2. Age since ``last_touch_time_utc`` (``confirmed_time_utc`` for 1-touch) <= ``max_age_bars``.
      3. Clean closed-bar breaches across ``[price_low, price_high]`` up to ``as_of_time_utc`` < ``max_zone_breaches``.
    """
    tf_norm = timeframe.strip().lower()
    all_zones = build_causal_sr_zones(
        pivots=pivots,
        atr_value=atr_value,
        as_of_time_utc=as_of_time_utc,
        tolerance_atr=tolerance_atr,
        timeframe=tf_norm,
    )
    if not all_zones:
        return []

    as_of_ns = _dt_to_utc_ns(as_of_time_utc)
    age_limit_bars = (
        DEFAULT_SR_MAX_AGE_BARS.get(tf_norm, 180) if max_age_bars is None else int(max_age_bars)
    )
    max_age_ns = int(
        (age_limit_bars * timeframe_to_timedelta(tf_norm)).total_seconds() * 1_000_000_000
    )

    if df_with_close_time.empty:
        close_ns = np.empty(0, dtype=np.int64)
        highs = np.empty(0, dtype=np.float64)
        lows = np.empty(0, dtype=np.float64)
        closes = np.empty(0, dtype=np.float64)
        is_mono = True
    else:
        close_series = df_with_close_time["close_time_utc"]
        close_ns = _to_utc_ns_array(close_series)
        highs = df_with_close_time["high"].to_numpy(dtype=np.float64, copy=False)
        lows = df_with_close_time["low"].to_numpy(dtype=np.float64, copy=False)
        closes = df_with_close_time["close"].to_numpy(dtype=np.float64, copy=False)
        is_mono = bool(close_series.is_monotonic_increasing)

    unbroken_tf = _filter_unbroken_from_arrays(
        pivots=pivots,
        close_ns=close_ns,
        highs=highs,
        lows=lows,
        is_monotonic=is_mono,
        as_of_ns=as_of_ns,
    )
    unbroken_prices = [p.price for p in unbroken_tf]
    tol = tolerance_atr * float(atr_value)

    active: list[SRZone] = []
    for z in all_zones:
        # 1. Structural validity (multi-touch cluster OR unbroken pivot)
        if z.touch_count < 2 and not any(abs(upx - z.price_center) <= tol for upx in unbroken_prices):
            continue

        # 2. Causal recency check relative to last_touch_time_utc
        if (as_of_ns - _dt_to_utc_ns(z.last_touch_time_utc)) > max_age_ns:
            continue

        # 3. Causal breach-decay check (< max_zone_breaches)
        breaches = _count_breaches_from_arrays(
            zone=z,
            close_ns=close_ns,
            all_closes=closes,
            is_monotonic=is_mono,
            as_of_ns=as_of_ns,
        )
        if breaches >= max_zone_breaches:
            continue

        active.append(z.model_copy(update={"breach_count": breaches}))

    return active

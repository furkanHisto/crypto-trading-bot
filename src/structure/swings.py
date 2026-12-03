"""Strictly causal swing/pivot detection, horizontal S/R clustering, and causal zone hygiene."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from src.config import timeframe_to_timedelta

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


def filter_unbroken_pivots(
    pivots: list[SwingPivot],
    df_with_close_time: pd.DataFrame,
    as_of_time_utc: datetime,
) -> list[SwingPivot]:
    """Return strictly causal pivots confirmed <= ``as_of_time_utc`` not swept by later bars."""
    as_of_ts = pd.Timestamp(as_of_time_utc)
    if as_of_ts.tzinfo is None:
        raise ValueError("as_of_time_utc must be timezone-aware (UTC).")
    as_of_ts = as_of_ts.tz_convert("UTC")

    eligible = [
        p for p in pivots if pd.Timestamp(p.confirmed_time_utc).tz_convert("UTC") <= as_of_ts
    ]
    if not eligible or df_with_close_time.empty:
        return []

    sub = df_with_close_time.loc[df_with_close_time["close_time_utc"] <= as_of_ts]
    if sub.empty:
        return []

    sub_close = sub["close_time_utc"]
    sub_highs = sub["high"].to_numpy(dtype=np.float64, copy=False)
    sub_lows = sub["low"].to_numpy(dtype=np.float64, copy=False)

    unbroken: list[SwingPivot] = []
    for p in eligible:
        p_ts = pd.Timestamp(p.pivot_time_utc).tz_convert("UTC")
        after_mask = (sub_close > p_ts).to_numpy(dtype=bool)
        if not after_mask.any():
            unbroken.append(p)
            continue
        if (
            (p.kind == "HIGH" and float(sub_highs[after_mask].max()) <= p.price)
            or (p.kind == "LOW" and float(sub_lows[after_mask].min()) >= p.price)
        ):
            unbroken.append(p)
    return unbroken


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

    as_of_ts = pd.Timestamp(as_of_time_utc)
    if as_of_ts.tzinfo is None:
        raise ValueError("as_of_time_utc must be timezone-aware (UTC).")
    as_of_ts = as_of_ts.tz_convert("UTC")
    start_ts = pd.Timestamp(zone.first_confirmed_time_utc).tz_convert("UTC")

    close_times = df_with_close_time["close_time_utc"]
    mask = (close_times >= start_ts) & (close_times <= as_of_ts)
    if not mask.any():
        return 0

    closes = df_with_close_time.loc[mask, "close"].to_numpy(dtype=np.float64, copy=False)
    breaches = 0
    last_outside_side = 0  # +1 above price_high, -1 below price_low

    for c in closes:
        if np.isnan(c):
            continue
        if c > zone.price_high:
            if last_outside_side == -1:
                breaches += 1
            last_outside_side = 1
        elif c < zone.price_low:
            if last_outside_side == 1:
                breaches += 1
            last_outside_side = -1
    return breaches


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

    as_of_ts = pd.Timestamp(as_of_time_utc)
    if as_of_ts.tzinfo is None:
        raise ValueError("as_of_time_utc must be timezone-aware (UTC).")
    as_of_ts = as_of_ts.tz_convert("UTC")

    eligible = [
        p
        for p in pivots
        if pd.Timestamp(p.confirmed_time_utc).tz_convert("UTC") <= as_of_ts
        and (timeframe is None or p.timeframe == timeframe.strip().lower())
    ]
    if not eligible:
        return []

    eligible.sort(key=lambda p: (p.confirmed_time_utc, p.pivot_index, p.kind))
    tolerance = tolerance_atr * float(atr_value)

    clusters: list[dict[str, object]] = []
    for pivot in eligible:
        best_idx: int | None = None
        best_dist = float("inf")
        for idx, cluster in enumerate(clusters):
            center = float(cluster["price_center"])  # type: ignore[arg-type]
            dist = abs(pivot.price - center)
            if dist <= tolerance and dist < best_dist:
                best_dist = dist
                best_idx = idx

        if best_idx is None:
            clusters.append(
                {
                    "timeframe": pivot.timeframe,
                    "prices": [pivot.price],
                    "kinds": {pivot.kind},
                    "price_center": pivot.price,
                    "first_confirmed_time_utc": pivot.confirmed_time_utc,
                    "last_confirmed_time_utc": pivot.confirmed_time_utc,
                }
            )
        else:
            cluster = clusters[best_idx]
            prices: list[float] = cluster["prices"]  # type: ignore[assignment]
            kinds: set[str] = cluster["kinds"]  # type: ignore[assignment]
            prices.append(pivot.price)
            kinds.add(pivot.kind)
            cluster["price_center"] = float(np.mean(prices))
            cluster["last_confirmed_time_utc"] = max(
                cluster["last_confirmed_time_utc"],  # type: ignore[type-var]
                pivot.confirmed_time_utc,
            )

    zones: list[SRZone] = []
    for cluster in clusters:
        prices = cluster["prices"]  # type: ignore[assignment]
        kinds = cluster["kinds"]  # type: ignore[assignment]
        if kinds == {"HIGH"}:
            ztype: Literal["SUPPORT", "RESISTANCE", "FLIP"] = "RESISTANCE"
        elif kinds == {"LOW"}:
            ztype = "SUPPORT"
        else:
            ztype = "FLIP"

        last_conf = cluster["last_confirmed_time_utc"]
        zones.append(
            SRZone(
                timeframe=str(cluster["timeframe"]),
                price_center=float(cluster["price_center"]),  # type: ignore[arg-type]
                price_low=float(min(prices)),
                price_high=float(max(prices)),
                touch_count=len(prices),
                first_confirmed_time_utc=cluster["first_confirmed_time_utc"],  # type: ignore[arg-type]
                last_confirmed_time_utc=last_conf,  # type: ignore[arg-type]
                last_touch_time_utc=last_conf,  # type: ignore[arg-type]
                breach_count=0,
                zone_type=ztype,
                pivot_prices=list(prices),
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

    as_of_ts = pd.Timestamp(as_of_time_utc).tz_convert("UTC")
    age_limit_bars = (
        DEFAULT_SR_MAX_AGE_BARS.get(tf_norm, 180) if max_age_bars is None else int(max_age_bars)
    )
    max_age_td = age_limit_bars * timeframe_to_timedelta(tf_norm)

    unbroken_tf = filter_unbroken_pivots(pivots, df_with_close_time, as_of_time_utc)
    unbroken_prices = [p.price for p in unbroken_tf]
    tol = tolerance_atr * float(atr_value)

    active: list[SRZone] = []
    for z in all_zones:
        # 1. Structural validity (multi-touch cluster OR unbroken pivot)
        if z.touch_count < 2 and not any(abs(upx - z.price_center) <= tol for upx in unbroken_prices):
            continue

        # 2. Causal recency check relative to last_touch_time_utc
        last_touch_ts = pd.Timestamp(z.last_touch_time_utc).tz_convert("UTC")
        if (as_of_ts - last_touch_ts) > max_age_td:
            continue

        # 3. Causal breach-decay check (< max_zone_breaches)
        breaches = count_causal_zone_breaches(z, df_with_close_time, as_of_time_utc)
        if breaches >= max_zone_breaches:
            continue

        active.append(z.model_copy(update={"breach_count": breaches}))

    return active

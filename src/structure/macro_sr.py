"""Strictly causal 1D/1W macro Support/Resistance zone detector for Track 2.

Design & causality guarantees:
  - Reuses ``detect_causal_swings()`` and ``get_active_sr_zones()`` from
    ``src.structure.swings`` with default ``left=4, right=4`` pivot confirmation
    (a pivot at index ``p`` is strictly invisible until bar ``p + 4`` closes).
  - Hard-slices ``1d`` and ``1w`` DataFrames to ``close_time_utc <= as_of_time_utc``
    BEFORE computing ATR, swings, clustering, or breach counts — mutating or
    appending any candle after ``as_of_time_utc`` produces 0% change in output.
  - Handles shorter exchange perpetual histories (e.g. ``ZEC/USDT:USDT`` on ``1w``)
    gracefully without crashing, surfacing explicit ``limited_1w_history`` /
    ``limited_1d_history`` flags.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from src.notifications.telegram import format_price
from src.structure.features import compute_atr, compute_true_range
from src.structure.mtf import ensure_close_time_utc
from src.structure.swings import SRZone, detect_causal_swings, get_active_sr_zones

DEFAULT_MACRO_MAX_AGE_BARS: dict[str, int] = {
    "1d": 180,
    "1w": 104,
}


class MacroZoneRef(BaseModel):
    """Reference to the nearest causal macro support or resistance zone."""

    timeframe: str
    price_low: float = Field(..., gt=0.0)
    price_high: float = Field(..., gt=0.0)
    price_center: float = Field(..., gt=0.0)
    distance_pct: float  # <= 0 for support (or 0 in-zone), >= 0 for resistance
    in_zone: bool = False
    touch_count: int = Field(..., ge=1)
    breach_count: int = Field(default=0, ge=0)
    zone_type: Literal["SUPPORT", "RESISTANCE", "FLIP"]
    last_confirmed_time_utc: datetime

    def to_metadata_dict(self) -> dict[str, Any]:
        return {
            "timeframe": self.timeframe,
            "price_low": round(self.price_low, 6),
            "price_high": round(self.price_high, 6),
            "price_center": round(self.price_center, 6),
            "distance_pct": round(self.distance_pct, 4),
            "in_zone": self.in_zone,
            "touch_count": self.touch_count,
            "breach_count": self.breach_count,
            "zone_type": self.zone_type,
            "last_confirmed_time_utc": self.last_confirmed_time_utc.astimezone(UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
        }


class MacroSRContext(BaseModel):
    """Causal 1D/1W macro S/R snapshot aligned to a single LTF bar close."""

    as_of_time_utc: datetime
    reference_price: float = Field(..., gt=0.0)
    pivot_left: int = Field(default=4, ge=1)
    pivot_right: int = Field(default=4, ge=1)

    nearest_support_1d: MacroZoneRef | None = None
    nearest_resistance_1d: MacroZoneRef | None = None
    nearest_support_1w: MacroZoneRef | None = None
    nearest_resistance_1w: MacroZoneRef | None = None
    nearest_support: MacroZoneRef | None = None
    nearest_resistance: MacroZoneRef | None = None

    zones_1d_count: int = Field(default=0, ge=0)
    zones_1w_count: int = Field(default=0, ge=0)
    bars_1d_available: int = Field(default=0, ge=0)
    bars_1w_available: int = Field(default=0, ge=0)
    limited_1d_history: bool = False
    limited_1w_history: bool = False

    def to_metadata_dict(self) -> dict[str, Any]:
        """Serialize compactly for ``signals.metadata_json``."""
        return {
            "as_of_time_utc": self.as_of_time_utc.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "pivot_left": self.pivot_left,
            "pivot_right": self.pivot_right,
            "bars_1d_available": self.bars_1d_available,
            "bars_1w_available": self.bars_1w_available,
            "zones_1d_count": self.zones_1d_count,
            "zones_1w_count": self.zones_1w_count,
            "limited_1d_history": self.limited_1d_history,
            "limited_1w_history": self.limited_1w_history,
            "nearest_support": (
                self.nearest_support.to_metadata_dict()
                if self.nearest_support is not None
                else None
            ),
            "nearest_resistance": (
                self.nearest_resistance.to_metadata_dict()
                if self.nearest_resistance is not None
                else None
            ),
            "nearest_support_1d": (
                self.nearest_support_1d.to_metadata_dict()
                if self.nearest_support_1d is not None
                else None
            ),
            "nearest_resistance_1d": (
                self.nearest_resistance_1d.to_metadata_dict()
                if self.nearest_resistance_1d is not None
                else None
            ),
            "nearest_support_1w": (
                self.nearest_support_1w.to_metadata_dict()
                if self.nearest_support_1w is not None
                else None
            ),
            "nearest_resistance_1w": (
                self.nearest_resistance_1w.to_metadata_dict()
                if self.nearest_resistance_1w is not None
                else None
            ),
        }

    def format_compact(self) -> str:
        """Format a short single-line summary for mobile Telegram alerts."""
        parts: list[str] = []
        if self.nearest_support is not None:
            s = self.nearest_support
            dist = "in" if s.in_zone else f"{s.distance_pct:+.1f}%"
            parts.append(f"Sup {format_price(s.price_high)} ({dist} {s.timeframe})")
        else:
            parts.append("Sup n/a")

        if self.nearest_resistance is not None:
            r = self.nearest_resistance
            dist = "in" if r.in_zone else f"{r.distance_pct:+.1f}%"
            parts.append(f"Res {format_price(r.price_low)} ({dist} {r.timeframe})")
        else:
            parts.append("Res n/a")

        if self.limited_1w_history:
            parts.append("1w ltd")
        return " · ".join(parts)


def _normalize_utc_dt(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("as_of_time_utc must be timezone-aware (UTC).")
    return dt.astimezone(UTC)


def _prepare_closed_htf(df: pd.DataFrame | None, timeframe: str) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame(columns=["timestamp", "close_time_utc", "open", "high", "low", "close"])
    return ensure_close_time_utc(df, timeframe)


def _causal_atr_with_short_history_fallback(
    causal_df: pd.DataFrame,
    *,
    atr_period: int,
) -> float | None:
    if causal_df.empty:
        return None
    atr_series = compute_atr(causal_df, period=atr_period)
    last_atr = float(atr_series.iloc[-1]) if len(atr_series) > 0 else float("nan")
    if np.isfinite(last_atr) and last_atr > 0.0:
        return last_atr
    # Short history (e.g. 9..13 weekly bars on newer listings): mean causal True Range.
    tr = compute_true_range(causal_df).dropna()
    if len(tr) > 0:
        mean_tr = float(tr.mean())
        if np.isfinite(mean_tr) and mean_tr > 0.0:
            return mean_tr
    last_close = float(causal_df["close"].iloc[-1])
    if np.isfinite(last_close) and last_close > 0.0:
        return last_close * 0.01
    return None


def _extract_tf_macro_zones(
    prepared_htf_df: pd.DataFrame,
    *,
    timeframe: str,
    as_of_utc: datetime,
    pivot_left: int,
    pivot_right: int,
    atr_period: int,
    tolerance_atr: float,
    max_age_bars: int,
    max_zone_breaches: int,
    min_bars_full_history: int,
) -> tuple[list[SRZone], int, bool]:
    """Extract strictly causal active S/R zones from pre-sorted HTF candles up to ``as_of_utc``."""
    tf_norm = timeframe.strip().lower()
    min_required_for_full = max(int(min_bars_full_history), int(pivot_left) + int(pivot_right) + 1)

    if prepared_htf_df.empty:
        return [], 0, True

    cutoff_ts = pd.Timestamp(as_of_utc)
    causal_df = prepared_htf_df.loc[prepared_htf_df["close_time_utc"] <= cutoff_ts].reset_index(
        drop=True
    )
    bars_avail = len(causal_df)
    limited = bars_avail < min_required_for_full

    if bars_avail < pivot_left + pivot_right + 1:
        return [], bars_avail, True

    pivots = detect_causal_swings(
        causal_df,
        timeframe=tf_norm,
        left=pivot_left,
        right=pivot_right,
    )
    if not pivots:
        return [], bars_avail, limited

    atr_val = _causal_atr_with_short_history_fallback(causal_df, atr_period=atr_period)
    if atr_val is None or atr_val <= 0.0:
        return [], bars_avail, limited

    zones = get_active_sr_zones(
        pivots=pivots,
        df_with_close_time=causal_df,
        atr_value=atr_val,
        as_of_time_utc=as_of_utc,
        timeframe=tf_norm,
        tolerance_atr=tolerance_atr,
        max_age_bars=max_age_bars,
        max_zone_breaches=max_zone_breaches,
    )
    return zones, bars_avail, limited


def _zone_to_ref(zone: SRZone, *, distance_pct: float, in_zone: bool) -> MacroZoneRef:
    return MacroZoneRef(
        timeframe=zone.timeframe,
        price_low=zone.price_low,
        price_high=zone.price_high,
        price_center=zone.price_center,
        distance_pct=float(distance_pct),
        in_zone=in_zone,
        touch_count=zone.touch_count,
        breach_count=zone.breach_count,
        zone_type=zone.zone_type,
        last_confirmed_time_utc=zone.last_confirmed_time_utc,
    )


def _nearest_support_and_resistance(
    zones: list[SRZone],
    reference_price: float,
) -> tuple[MacroZoneRef | None, MacroZoneRef | None]:
    if not zones or reference_price <= 0.0:
        return None, None

    best_sup: MacroZoneRef | None = None
    best_res: MacroZoneRef | None = None

    for z in zones:
        if z.price_high < reference_price:
            dist_pct = (z.price_high - reference_price) / reference_price * 100.0
            cand = _zone_to_ref(z, distance_pct=dist_pct, in_zone=False)
            if best_sup is None or abs(cand.distance_pct) < abs(best_sup.distance_pct):
                best_sup = cand
        elif z.price_low > reference_price:
            dist_pct = (z.price_low - reference_price) / reference_price * 100.0
            cand = _zone_to_ref(z, distance_pct=dist_pct, in_zone=False)
            if best_res is None or cand.distance_pct < best_res.distance_pct:
                best_res = cand
        else:
            # reference_price sits inside [price_low, price_high]
            cand = _zone_to_ref(z, distance_pct=0.0, in_zone=True)
            is_sup = z.zone_type == "SUPPORT" or (
                z.zone_type == "FLIP" and reference_price >= z.price_center
            )
            if is_sup:
                if best_sup is None or not best_sup.in_zone:
                    best_sup = cand
            else:
                if best_res is None or not best_res.in_zone:
                    best_res = cand

    return best_sup, best_res


def _pick_closer_macro_ref(
    ref_1d: MacroZoneRef | None,
    ref_1w: MacroZoneRef | None,
) -> MacroZoneRef | None:
    if ref_1d is None:
        return ref_1w
    if ref_1w is None:
        return ref_1d
    # Prefer smaller distance; on exact tie prefer higher macro timeframe (1w).
    if abs(ref_1w.distance_pct) <= abs(ref_1d.distance_pct):
        return ref_1w
    return ref_1d


def compute_macro_sr_context(
    *,
    reference_price: float,
    as_of_time_utc: datetime,
    df_1d: pd.DataFrame | None = None,
    df_1w: pd.DataFrame | None = None,
    pivot_left: int = 4,
    pivot_right: int = 4,
    atr_period: int = 14,
    tolerance_atr: float = 0.35,
    max_zone_breaches: int = 3,
    max_age_bars: dict[str, int] | None = None,
    min_1d_bars: int = 14,
    min_1w_bars: int = 14,
) -> MacroSRContext:
    """Compute strictly causal ``1d`` and ``1w`` macro S/R context as of ``as_of_time_utc``.

    Only closed HTF candles with ``htf_close_time_utc <= as_of_time_utc`` are ever read.
    """
    if reference_price <= 0.0 or not np.isfinite(reference_price):
        raise ValueError(f"reference_price must be finite and > 0, got {reference_price}.")
    as_of_utc = _normalize_utc_dt(as_of_time_utc)
    age_map = {**DEFAULT_MACRO_MAX_AGE_BARS, **(max_age_bars or {})}

    prep_1d = _prepare_closed_htf(df_1d, "1d")
    prep_1w = _prepare_closed_htf(df_1w, "1w")

    zones_1d, bars_1d, ltd_1d = _extract_tf_macro_zones(
        prep_1d,
        timeframe="1d",
        as_of_utc=as_of_utc,
        pivot_left=pivot_left,
        pivot_right=pivot_right,
        atr_period=atr_period,
        tolerance_atr=tolerance_atr,
        max_age_bars=int(age_map.get("1d", 180)),
        max_zone_breaches=max_zone_breaches,
        min_bars_full_history=min_1d_bars,
    )
    zones_1w, bars_1w, ltd_1w = _extract_tf_macro_zones(
        prep_1w,
        timeframe="1w",
        as_of_utc=as_of_utc,
        pivot_left=pivot_left,
        pivot_right=pivot_right,
        atr_period=atr_period,
        tolerance_atr=tolerance_atr,
        max_age_bars=int(age_map.get("1w", 104)),
        max_zone_breaches=max_zone_breaches,
        min_bars_full_history=min_1w_bars,
    )

    sup_1d, res_1d = _nearest_support_and_resistance(zones_1d, float(reference_price))
    sup_1w, res_1w = _nearest_support_and_resistance(zones_1w, float(reference_price))

    return MacroSRContext(
        as_of_time_utc=as_of_utc,
        reference_price=float(reference_price),
        pivot_left=pivot_left,
        pivot_right=pivot_right,
        nearest_support_1d=sup_1d,
        nearest_resistance_1d=res_1d,
        nearest_support_1w=sup_1w,
        nearest_resistance_1w=res_1w,
        nearest_support=_pick_closer_macro_ref(sup_1d, sup_1w),
        nearest_resistance=_pick_closer_macro_ref(res_1d, res_1w),
        zones_1d_count=len(zones_1d),
        zones_1w_count=len(zones_1w),
        bars_1d_available=bars_1d,
        bars_1w_available=bars_1w,
        limited_1d_history=ltd_1d,
        limited_1w_history=ltd_1w,
    )


def attach_macro_sr_to_ltf(
    ltf_df: pd.DataFrame,
    *,
    ltf_timeframe: str,
    df_1d: pd.DataFrame | None = None,
    df_1w: pd.DataFrame | None = None,
    pivot_left: int = 4,
    pivot_right: int = 4,
    atr_period: int = 14,
    tolerance_atr: float = 0.35,
    max_zone_breaches: int = 3,
    max_age_bars: dict[str, int] | None = None,
    min_1d_bars: int = 14,
    min_1w_bars: int = 14,
) -> pd.DataFrame:
    """Attach strictly causal nearest ``1d``/``1w`` support & resistance columns to an LTF frame.

    Enforces ``htf_close_time_utc <= ltf_close_time_utc`` on every row while caching
    computed HTF zone sets across LTF bars sharing identical latest closed ``1d``/``1w`` count.
    """
    ltf_ready = ensure_close_time_utc(ltf_df, ltf_timeframe)
    out = ltf_ready.copy()
    n = len(out)

    cols_float = (
        "macro_support_price",
        "macro_support_dist_pct",
        "macro_resistance_price",
        "macro_resistance_dist_pct",
        "macro_1d_support_price",
        "macro_1d_support_dist_pct",
        "macro_1d_resistance_price",
        "macro_1d_resistance_dist_pct",
        "macro_1w_support_price",
        "macro_1w_support_dist_pct",
        "macro_1w_resistance_price",
        "macro_1w_resistance_dist_pct",
    )
    if n == 0:
        for col in cols_float:
            out[col] = pd.Series(dtype="float64")
        out["macro_support_tf"] = pd.Series(dtype="object")
        out["macro_resistance_tf"] = pd.Series(dtype="object")
        out["limited_1d_history"] = pd.Series(dtype="bool")
        out["limited_1w_history"] = pd.Series(dtype="bool")
        return out

    age_map = {**DEFAULT_MACRO_MAX_AGE_BARS, **(max_age_bars or {})}
    prep_1d = _prepare_closed_htf(df_1d, "1d")
    prep_1w = _prepare_closed_htf(df_1w, "1w")

    close_1d_ns = (
        prep_1d["close_time_utc"].dt.as_unit("ns").to_numpy(dtype=np.int64, copy=False)
        if not prep_1d.empty
        else np.empty(0, dtype=np.int64)
    )
    close_1w_ns = (
        prep_1w["close_time_utc"].dt.as_unit("ns").to_numpy(dtype=np.int64, copy=False)
        if not prep_1w.empty
        else np.empty(0, dtype=np.int64)
    )
    ltf_close_ns = out["close_time_utc"].dt.as_unit("ns").to_numpy(dtype=np.int64, copy=False)
    ltf_closes = out["close"].to_numpy(dtype=np.float64, copy=False)

    cache_1d: dict[int, tuple[list[SRZone], bool]] = {}
    cache_1w: dict[int, tuple[list[SRZone], bool]] = {}

    arrays: dict[str, np.ndarray] = {c: np.full(n, np.nan, dtype=np.float64) for c in cols_float}
    sup_tfs: list[str | None] = [None] * n
    res_tfs: list[str | None] = [None] * n
    ltd_1d_arr = np.zeros(n, dtype=bool)
    ltd_1w_arr = np.zeros(n, dtype=bool)

    for i in range(n):
        t_ns = int(ltf_close_ns[i])
        ref_px = float(ltf_closes[i])
        if not np.isfinite(ref_px) or ref_px <= 0.0:
            continue

        cnt_1d = int(np.searchsorted(close_1d_ns, t_ns, side="right"))
        cnt_1w = int(np.searchsorted(close_1w_ns, t_ns, side="right"))

        if cnt_1d not in cache_1d:
            as_of_1d = (
                pd.Timestamp(int(close_1d_ns[cnt_1d - 1]), unit="ns", tz="UTC").to_pydatetime()
                if cnt_1d > 0
                else pd.Timestamp(t_ns, unit="ns", tz="UTC").to_pydatetime()
            )
            z1d, _, is_ltd_1d = _extract_tf_macro_zones(
                prep_1d.iloc[:cnt_1d],
                timeframe="1d",
                as_of_utc=as_of_1d,
                pivot_left=pivot_left,
                pivot_right=pivot_right,
                atr_period=atr_period,
                tolerance_atr=tolerance_atr,
                max_age_bars=int(age_map.get("1d", 180)),
                max_zone_breaches=max_zone_breaches,
                min_bars_full_history=min_1d_bars,
            )
            cache_1d[cnt_1d] = (z1d, is_ltd_1d)

        if cnt_1w not in cache_1w:
            as_of_1w = (
                pd.Timestamp(int(close_1w_ns[cnt_1w - 1]), unit="ns", tz="UTC").to_pydatetime()
                if cnt_1w > 0
                else pd.Timestamp(t_ns, unit="ns", tz="UTC").to_pydatetime()
            )
            z1w, _, is_ltd_1w = _extract_tf_macro_zones(
                prep_1w.iloc[:cnt_1w],
                timeframe="1w",
                as_of_utc=as_of_1w,
                pivot_left=pivot_left,
                pivot_right=pivot_right,
                atr_period=atr_period,
                tolerance_atr=tolerance_atr,
                max_age_bars=int(age_map.get("1w", 104)),
                max_zone_breaches=max_zone_breaches,
                min_bars_full_history=min_1w_bars,
            )
            cache_1w[cnt_1w] = (z1w, is_ltd_1w)

        zones_1d, is_ltd_1d = cache_1d[cnt_1d]
        zones_1w, is_ltd_1w = cache_1w[cnt_1w]
        ltd_1d_arr[i] = is_ltd_1d
        ltd_1w_arr[i] = is_ltd_1w

        sup_1d, res_1d = _nearest_support_and_resistance(zones_1d, ref_px)
        sup_1w, res_1w = _nearest_support_and_resistance(zones_1w, ref_px)
        sup = _pick_closer_macro_ref(sup_1d, sup_1w)
        res = _pick_closer_macro_ref(res_1d, res_1w)

        if sup_1d is not None:
            arrays["macro_1d_support_price"][i] = sup_1d.price_high
            arrays["macro_1d_support_dist_pct"][i] = sup_1d.distance_pct
        if res_1d is not None:
            arrays["macro_1d_resistance_price"][i] = res_1d.price_low
            arrays["macro_1d_resistance_dist_pct"][i] = res_1d.distance_pct
        if sup_1w is not None:
            arrays["macro_1w_support_price"][i] = sup_1w.price_high
            arrays["macro_1w_support_dist_pct"][i] = sup_1w.distance_pct
        if res_1w is not None:
            arrays["macro_1w_resistance_price"][i] = res_1w.price_low
            arrays["macro_1w_resistance_dist_pct"][i] = res_1w.distance_pct
        if sup is not None:
            arrays["macro_support_price"][i] = sup.price_high
            arrays["macro_support_dist_pct"][i] = sup.distance_pct
            sup_tfs[i] = sup.timeframe
        if res is not None:
            arrays["macro_resistance_price"][i] = res.price_low
            arrays["macro_resistance_dist_pct"][i] = res.distance_pct
            res_tfs[i] = res.timeframe

    for col, arr in arrays.items():
        out[col] = arr
    out["macro_support_tf"] = sup_tfs
    out["macro_resistance_tf"] = res_tfs
    out["limited_1d_history"] = ltd_1d_arr
    out["limited_1w_history"] = ltd_1w_arr
    return out

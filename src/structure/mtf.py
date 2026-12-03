"""Strict close-time MTF alignment (htf_close_time_utc <= ltf_close_time_utc) and confluence scoring."""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
import pandas as pd

from src.config import timeframe_to_ms, timeframe_to_timedelta

DEFAULT_HTF_ALIGN_COLUMNS = (
    "high",
    "low",
    "close",
    "ema_34",
    "sma_21",
    "ema_200",
    "band_upper",
    "band_lower",
    "band_mid",
    "band_width",
    "band_width_atr",
    "band_state",
    "atr_14",
    "rvol_20",
    "wide_band_caution",
    "is_choppy",
)

_HTF_WEIGHTS: dict[str, float] = {
    "4h": 30.0,
    "1h": 25.0,
    "1d": 20.0,
    "1w": 10.0,
}
_EMA200_WEIGHT = 15.0


def ensure_close_time_utc(df: pd.DataFrame, timeframe: str) -> pd.DataFrame:
    """Explicitly compute ``close_time_utc = timestamp + tf_duration`` on closed candles.

    Parquet/CCXT stores candle open timestamps in ``timestamp``; computing
    ``close_time_utc`` explicitly prevents look-ahead leakage from open-time joins.
    """
    if "timestamp" not in df.columns:
        raise ValueError("DataFrame must contain a 'timestamp' column.")
    if "is_closed" in df.columns and len(df) > 0 and (~df["is_closed"].astype(bool)).any():
        raise ValueError("Closed-candle invariant violated: cannot align unclosed candles.")

    out = df.copy()
    open_ts = pd.to_datetime(out["timestamp"], utc=True)
    out["timestamp"] = open_ts
    out["close_time_utc"] = open_ts + timeframe_to_timedelta(timeframe)
    return out.sort_values("close_time_utc", ascending=True).reset_index(drop=True)


def align_htf_to_ltf(
    ltf_df: pd.DataFrame,
    htf_df: pd.DataFrame,
    ltf_timeframe: str,
    htf_timeframe: str,
    columns: Sequence[str] | None = None,
) -> pd.DataFrame:
    """Join higher-timeframe bars onto lower-timeframe bars strictly by close_time_utc.

    Invariant enforced: ``htf_{tf}_close_time_utc <= close_time_utc`` using
    ``pd.merge_asof(..., direction="backward", allow_exact_matches=True)``.
    """
    ltf_tf = ltf_timeframe.strip().lower()
    htf_tf = htf_timeframe.strip().lower()
    if timeframe_to_ms(htf_tf) <= timeframe_to_ms(ltf_tf):
        raise ValueError(
            f"HTF timeframe '{htf_tf}' must be strictly greater than LTF timeframe '{ltf_tf}'."
        )

    ltf_ready = ensure_close_time_utc(ltf_df, ltf_tf)
    htf_ready = ensure_close_time_utc(htf_df, htf_tf)

    prefix = f"htf_{htf_tf}_"
    htf_close_col = f"{prefix}close_time_utc"

    requested_cols = list(columns) if columns is not None else [
        c for c in DEFAULT_HTF_ALIGN_COLUMNS if c in htf_ready.columns
    ]

    if ltf_ready.empty or htf_ready.empty:
        out = ltf_ready.copy()
        out[htf_close_col] = pd.Series(dtype="datetime64[ns, UTC]")
        for col in requested_cols:
            out[f"{prefix}{col}"] = np.nan
        return out

    htf_subset = htf_ready[["close_time_utc", *requested_cols]].copy()
    rename_map = {"close_time_utc": htf_close_col}
    for col in requested_cols:
        rename_map[col] = f"{prefix}{col}"
    htf_subset = htf_subset.rename(columns=rename_map)

    merged = pd.merge_asof(
        ltf_ready,
        htf_subset,
        left_on="close_time_utc",
        right_on=htf_close_col,
        direction="backward",
        allow_exact_matches=True,
    )

    # Hard runtime guard against any accidental look-ahead misalignment.
    matched = merged[htf_close_col].notna()
    if matched.any() and (merged.loc[matched, htf_close_col] > merged.loc[matched, "close_time_utc"]).any():
        raise AssertionError("MTF causality violation detected: htf_close_time_utc > ltf_close_time_utc.")

    return merged


def build_mtf_frame(
    ltf_df: pd.DataFrame,
    ltf_timeframe: str,
    htf_frames: dict[str, pd.DataFrame],
    columns: Sequence[str] | None = None,
) -> pd.DataFrame:
    """Align all strictly higher timeframes in ``htf_frames`` onto ``ltf_df`` by close_time_utc."""
    ltf_tf = ltf_timeframe.strip().lower()
    ltf_ms = timeframe_to_ms(ltf_tf)
    result = ensure_close_time_utc(ltf_df, ltf_tf)

    ordered_htfs = sorted(
        (
            (tf.strip().lower(), df)
            for tf, df in htf_frames.items()
            if timeframe_to_ms(tf) > ltf_ms and not df.empty
        ),
        key=lambda item: timeframe_to_ms(item[0]),
    )

    for htf_tf, htf_df in ordered_htfs:
        result = align_htf_to_ltf(
            result,
            htf_df,
            ltf_timeframe=ltf_tf,
            htf_timeframe=htf_tf,
            columns=columns,
        )

    return result


def compute_htf_confluence_score(
    row: pd.Series,
    direction: int,
    entry_tf: str,
) -> float:
    """Compute deterministic HTF + EMA 200 alignment confluence score in [0.0, 100.0].

    Parameters
    ----------
    row:
        Row from an MTF-aligned DataFrame (entry-TF columns + ``htf_{tf}_*`` columns).
    direction:
        ``+1`` for LONG, ``-1`` for SHORT.
    entry_tf:
        Entry timeframe string (e.g. ``'5m'``, ``'15m'``, ``'1h'``, ``'4h'``).
    """
    if direction not in (1, -1):
        raise ValueError(f"direction must be +1 or -1, got {direction}")

    entry_tf_norm = entry_tf.strip().lower()
    weighted_points = 0.0
    total_weight = 0.0

    for tf, weight in _HTF_WEIGHTS.items():
        if tf == entry_tf_norm:
            state_val = row.get("band_state")
            close_val = row.get("close")
            upper_val = row.get("band_upper")
            lower_val = row.get("band_lower")
            chop_val = row.get("is_choppy", False)
        else:
            prefix = f"htf_{tf}_"
            if f"{prefix}band_state" not in row.index:
                continue
            state_val = row.get(f"{prefix}band_state")
            close_val = row.get(f"{prefix}close")
            upper_val = row.get(f"{prefix}band_upper")
            lower_val = row.get(f"{prefix}band_lower")
            chop_val = row.get(f"{prefix}is_choppy", False)

        if state_val is None or pd.isna(state_val):
            continue

        state_int = int(state_val)
        is_choppy = bool(chop_val) if not pd.isna(chop_val) else False
        price_aligned = False
        if (
            close_val is not None
            and upper_val is not None
            and lower_val is not None
            and not pd.isna(close_val)
            and not pd.isna(upper_val)
            and not pd.isna(lower_val)
        ):
            price_aligned = (
                float(close_val) > float(upper_val)
                if direction == 1
                else float(close_val) < float(lower_val)
            )

        if state_int == direction:
            component = 1.0 if (price_aligned and not is_choppy) else 0.70
        elif state_int == 0:
            component = 0.50
        else:
            component = 0.15 if price_aligned else 0.0

        weighted_points += weight * component
        total_weight += weight

    # EMA 200 macro alignment across entry TF and aligned HTFs where ema_200 is non-NaN.
    ema200_hits: list[float] = []
    entry_close = row.get("close")
    entry_ema200 = row.get("ema_200")
    if (
        entry_close is not None
        and entry_ema200 is not None
        and not pd.isna(entry_close)
        and not pd.isna(entry_ema200)
    ):
        aligned = (
            float(entry_close) > float(entry_ema200)
            if direction == 1
            else float(entry_close) < float(entry_ema200)
        )
        ema200_hits.append(1.0 if aligned else 0.0)

    for tf in ("1h", "4h", "1d"):
        c_val = row.get(f"htf_{tf}_close")
        e_val = row.get(f"htf_{tf}_ema_200")
        if c_val is not None and e_val is not None and not pd.isna(c_val) and not pd.isna(e_val):
            aligned = float(c_val) > float(e_val) if direction == 1 else float(c_val) < float(e_val)
            ema200_hits.append(1.0 if aligned else 0.0)

    if ema200_hits:
        weighted_points += _EMA200_WEIGHT * float(np.mean(ema200_hits))
        total_weight += _EMA200_WEIGHT

    if total_weight <= 0.0:
        return 0.0

    score = 100.0 * (weighted_points / total_weight)
    return float(np.clip(round(score, 2), 0.0, 100.0))

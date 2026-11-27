"""Exact Python translation of MWhalekiller Support/Resistance Band V2 (Pine Script v5).

Reference: ``pinemwhalekiller_v2.pine``
  - ``ema_34``  = Pine ``ta.ema(close, 34)``  (SMA-seeded on first 34 bars)
  - ``sma_21``  = Pine ``ta.sma(close, 21)``
  - ``ema_200`` = Pine ``ta.ema(close, 200)`` (SMA-seeded on first 200 bars)
  - ``band_state`` matches Pine ``diFill``:
      * +1 (BULLISH) when ``sma_21 > ema_34``
      * -1 (BEARISH) when ``ema_34 > sma_21``
      *  0 (NEUTRAL) when equal or either is ``NaN``
"""

from __future__ import annotations

import numpy as np
import pandas as pd

BULLISH = 1
BEARISH = -1
NEUTRAL = 0

INDICATOR_COLUMNS = [
    "ema_34",
    "sma_21",
    "ema_200",
    "band_upper",
    "band_lower",
    "band_mid",
    "band_width",
    "band_width_pct",
    "band_state",
]


def ta_sma_pine(series: pd.Series, length: int) -> pd.Series:
    """Pine Script v5 ``ta.sma(source, length)`` equivalent."""
    if length < 1:
        raise ValueError(f"length must be >= 1, got {length}")

    values = series.astype("float64")
    if len(values) < length:
        return pd.Series(np.nan, index=series.index, dtype="float64")
    return values.rolling(window=length, min_periods=length).mean()


def ta_ema_pine(series: pd.Series, length: int) -> pd.Series:
    """Pine Script v5 ``ta.ema(source, length)`` with mandatory SMA seeding.

    Rules (matching SPEC.md Section 4 & TradingView Pine Script v5):
      - Indices ``0 .. length - 2`` (first ``length - 1`` valid observations): ``NaN``.
      - Index ``length - 1``: arithmetic mean (SMA) of the first ``length`` valid observations.
      - Index ``t >= length``:
        ``EMA(t) = alpha * x(t) + (1 - alpha) * EMA(t - 1)``, ``alpha = 2 / (length + 1)``.
      - If fewer than ``length`` valid observations exist, returns all ``NaN`` safely.
    """
    if length < 1:
        raise ValueError(f"length must be >= 1, got {length}")

    values = series.to_numpy(dtype=np.float64, copy=False)
    n = len(values)
    result = np.full(n, np.nan, dtype=np.float64)

    if n < length:
        return pd.Series(result, index=series.index, dtype="float64")

    # Skip leading NaNs (matching Pine's handling of initial `na` values).
    valid_mask = ~np.isnan(values)
    if int(valid_mask.sum()) < length:
        return pd.Series(result, index=series.index, dtype="float64")

    first_valid = int(np.argmax(valid_mask))
    seed_end = first_valid + length
    if seed_end > n:
        return pd.Series(result, index=series.index, dtype="float64")

    # Find the earliest contiguous window of `length` non-NaN values to form the SMA seed.
    seed_start = first_valid
    while seed_start + length <= n:
        window = values[seed_start : seed_start + length]
        if not np.isnan(window).any():
            break
        # Jump past the last NaN inside this window.
        last_nan_offset = int(np.where(np.isnan(window))[0][-1])
        seed_start += last_nan_offset + 1
    else:
        return pd.Series(result, index=series.index, dtype="float64")

    seed_idx = seed_start + length - 1
    alpha = 2.0 / (length + 1.0)

    ema_val = float(np.mean(values[seed_start : seed_start + length]))
    result[seed_idx] = ema_val

    for i in range(seed_idx + 1, n):
        x = values[i]
        if np.isnan(x):
            result[i] = np.nan
        else:
            # Algebraically identical to `alpha * x + (1 - alpha) * ema_val`,
            # while avoiding 1-ULP drift when x == ema_val (e.g. constant prices).
            ema_val = ema_val + alpha * (x - ema_val)
            result[i] = ema_val

    return pd.Series(result, index=series.index, dtype="float64")


def compute_mwhalekiller(
    df: pd.DataFrame,
    close_col: str = "close",
    ema_fast_len: int = 34,
    sma_len: int = 21,
    ema_slow_len: int = 200,
    inplace: bool = False,
) -> pd.DataFrame:
    """Compute MWhalekiller Support/Resistance Band V2 columns on closed OHLCV data.

    Safely handles histories shorter than 200 bars (``ema_200`` stays ``NaN`` while
    ``band_upper``, ``band_lower``, and ``band_state`` still compute once >= 34 bars exist).
    """
    if close_col not in df.columns:
        raise ValueError(f"Column '{close_col}' not found in DataFrame.")

    if "is_closed" in df.columns and len(df) > 0 and (~df["is_closed"].astype(bool)).any():
        raise ValueError(
            "Closed-candle invariant violated: cannot compute indicators on unclosed candles."
        )

    out = df if inplace else df.copy()

    if out.empty:
        for col in INDICATOR_COLUMNS:
            out[col] = pd.Series(dtype="int8" if col == "band_state" else "float64")
        return out

    close = out[close_col].astype("float64")

    ema_34 = ta_ema_pine(close, ema_fast_len)
    sma_21 = ta_sma_pine(close, sma_len)
    ema_200 = ta_ema_pine(close, ema_slow_len)

    ema_34_arr = ema_34.to_numpy(dtype=np.float64, copy=False)
    sma_21_arr = sma_21.to_numpy(dtype=np.float64, copy=False)
    close_arr = close.to_numpy(dtype=np.float64, copy=False)

    # np.maximum / np.minimum propagate NaN if either operand is NaN, matching Pine parity.
    band_upper = np.maximum(ema_34_arr, sma_21_arr)
    band_lower = np.minimum(ema_34_arr, sma_21_arr)
    band_mid = (ema_34_arr + sma_21_arr) / 2.0
    band_width = band_upper - band_lower

    with np.errstate(divide="ignore", invalid="ignore"):
        band_width_pct = np.where(close_arr != 0.0, band_width / close_arr, np.nan)

    valid_band = (~np.isnan(ema_34_arr)) & (~np.isnan(sma_21_arr))
    equal_band = valid_band & np.isclose(sma_21_arr, ema_34_arr, rtol=1e-12, atol=1e-12)
    band_state = np.full(len(out), NEUTRAL, dtype=np.int8)
    band_state[valid_band & (~equal_band) & (sma_21_arr > ema_34_arr)] = BULLISH
    band_state[valid_band & (~equal_band) & (ema_34_arr > sma_21_arr)] = BEARISH

    out["ema_34"] = ema_34
    out["sma_21"] = sma_21
    out["ema_200"] = ema_200
    out["band_upper"] = band_upper
    out["band_lower"] = band_lower
    out["band_mid"] = band_mid
    out["band_width"] = band_width
    out["band_width_pct"] = band_width_pct
    out["band_state"] = band_state
    return out

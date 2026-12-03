"""Causal per-timeframe volatility, RVOL, band-width, and chop diagnostics."""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.config import StrategyConfig
from src.indicators.mwhalekiller import compute_mwhalekiller, ta_sma_pine

FEATURE_COLUMNS = [
    "atr_14",
    "rvol_20",
    "band_width_atr",
    "wide_band_caution",
    "in_band_ratio",
    "band_flip_count",
    "band_slope_atr",
    "is_choppy",
]


def ta_rma_pine(series: pd.Series, length: int) -> pd.Series:
    """Pine Script v5 ``ta.rma(source, length)`` (Wilder's RMA with SMA seeding)."""
    if length < 1:
        raise ValueError(f"length must be >= 1, got {length}")

    values = series.to_numpy(dtype=np.float64, copy=False)
    n = len(values)
    result = np.full(n, np.nan, dtype=np.float64)

    if n < length:
        return pd.Series(result, index=series.index, dtype="float64")

    valid_mask = ~np.isnan(values)
    if int(valid_mask.sum()) < length:
        return pd.Series(result, index=series.index, dtype="float64")

    seed_start = int(np.argmax(valid_mask))
    while seed_start + length <= n:
        window = values[seed_start : seed_start + length]
        if not np.isnan(window).any():
            break
        last_nan_offset = int(np.where(np.isnan(window))[0][-1])
        seed_start += last_nan_offset + 1
    else:
        return pd.Series(result, index=series.index, dtype="float64")

    seed_idx = seed_start + length - 1
    rma_val = float(np.mean(values[seed_start : seed_start + length]))
    result[seed_idx] = rma_val

    inv_len = 1.0 / float(length)
    for i in range(seed_idx + 1, n):
        x = values[i]
        if np.isnan(x):
            result[i] = np.nan
        else:
            rma_val = rma_val + (x - rma_val) * inv_len
            result[i] = rma_val

    return pd.Series(result, index=series.index, dtype="float64")


def compute_true_range(df: pd.DataFrame) -> pd.Series:
    """Compute True Range matching TradingView ``ta.tr(true)`` (``high - low`` on bar 0)."""
    high = df["high"].astype("float64")
    low = df["low"].astype("float64")
    prev_close = df["close"].astype("float64").shift(1)

    hl = high - low
    hc = (high - prev_close).abs()
    lc = (low - prev_close).abs()
    tr = pd.concat([hl, hc, lc], axis=1).max(axis=1)
    # Bar 0 (and any bar whose prev_close is NaN) cleanly resolves to high - low.
    return tr.astype("float64")


def compute_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Compute Wilder/RMA ATR matching TradingView ``ta.atr(period)``."""
    tr = compute_true_range(df)
    return ta_rma_pine(tr, period)


def compute_rvol(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """Compute causal relative volume ``volume / SMA(volume, period)``."""
    vol = df["volume"].astype("float64")
    avg_vol = ta_sma_pine(vol, period)
    with np.errstate(divide="ignore", invalid="ignore"):
        rvol = np.where(avg_vol.to_numpy() > 0.0, vol.to_numpy() / avg_vol.to_numpy(), np.nan)
    return pd.Series(rvol, index=df.index, dtype="float64")


def _compute_band_flip_events(
    close_arr: np.ndarray,
    band_upper_arr: np.ndarray,
    band_lower_arr: np.ndarray,
) -> np.ndarray:
    """Count causal transitions strictly between ``> band_upper`` and ``< band_lower``."""
    n = len(close_arr)
    flips = np.zeros(n, dtype=np.float64)
    last_outside_side = 0  # +1 above band_upper, -1 below band_lower

    for i in range(n):
        c = close_arr[i]
        u = band_upper_arr[i]
        lo = band_lower_arr[i]
        if np.isnan(c) or np.isnan(u) or np.isnan(lo):
            continue
        if c > u:
            if last_outside_side == -1:
                flips[i] = 1.0
            last_outside_side = 1
        elif c < lo:
            if last_outside_side == 1:
                flips[i] = 1.0
            last_outside_side = -1
    return flips


def compute_timeframe_features(
    df: pd.DataFrame,
    config: StrategyConfig | None = None,
    inplace: bool = False,
) -> pd.DataFrame:
    """Compute causal MWhalekiller V2 + volatility, band-width, and chop diagnostics.

    Strictly enforces the closed-candle invariant (``is_closed == True``).
    """
    cfg = config or StrategyConfig()
    required = {"open", "high", "low", "close", "volume"}
    missing = required.difference(df.columns)
    if missing:
        raise ValueError(f"DataFrame missing required OHLCV columns: {sorted(missing)}")

    if "is_closed" in df.columns and len(df) > 0 and (~df["is_closed"].astype(bool)).any():
        raise ValueError(
            "Closed-candle invariant violated: cannot compute structure features on unclosed candles."
        )

    out = df if inplace else df.copy()
    if out.empty:
        out = compute_mwhalekiller(out, inplace=True)
        for col in FEATURE_COLUMNS:
            dtype = "bool" if col in ("wide_band_caution", "is_choppy") else "float64"
            out[col] = pd.Series(dtype=dtype)
        return out

    band_cols = {"ema_34", "sma_21", "ema_200", "band_upper", "band_lower", "band_mid", "band_width", "band_state"}
    if not band_cols.issubset(out.columns):
        compute_mwhalekiller(out, inplace=True)

    atr_14 = compute_atr(out, period=cfg.atr_period)
    rvol_20 = compute_rvol(out, period=cfg.rvol_period)

    atr_arr = atr_14.to_numpy(dtype=np.float64, copy=False)
    bw_arr = out["band_width"].to_numpy(dtype=np.float64, copy=False)
    close_arr = out["close"].to_numpy(dtype=np.float64, copy=False)
    upper_arr = out["band_upper"].to_numpy(dtype=np.float64, copy=False)
    lower_arr = out["band_lower"].to_numpy(dtype=np.float64, copy=False)
    mid_series = out["band_mid"].astype("float64")

    with np.errstate(divide="ignore", invalid="ignore"):
        band_width_atr_arr = np.where(atr_arr > 0.0, bw_arr / atr_arr, np.nan)
    band_width_atr = pd.Series(band_width_atr_arr, index=out.index, dtype="float64")

    wide_band_caution = (band_width_atr > cfg.wide_band_atr_threshold).fillna(False).astype(bool)

    # Chop diagnostics over rolling window W (default 20 closed bars).
    valid_band = (~np.isnan(upper_arr)) & (~np.isnan(lower_arr)) & (~np.isnan(close_arr))
    in_band_float = np.where(
        valid_band,
        ((close_arr >= lower_arr) & (close_arr <= upper_arr)).astype(np.float64),
        np.nan,
    )
    in_band_ratio = (
        pd.Series(in_band_float, index=out.index, dtype="float64")
        .rolling(window=cfg.chop_window, min_periods=cfg.chop_window)
        .mean()
    )

    flip_events = _compute_band_flip_events(close_arr, upper_arr, lower_arr)
    band_flip_count = (
        pd.Series(flip_events, index=out.index, dtype="float64")
        .rolling(window=cfg.chop_window, min_periods=1)
        .sum()
    )

    mid_diff = (mid_series - mid_series.shift(cfg.chop_slope_lookback)).abs().to_numpy(dtype=np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        band_slope_atr_arr = np.where(atr_arr > 0.0, mid_diff / atr_arr, np.nan)
    band_slope_atr = pd.Series(band_slope_atr_arr, index=out.index, dtype="float64")

    cond_in_band = (in_band_ratio >= cfg.chop_in_band_ratio).fillna(False)
    cond_flips = (band_flip_count >= cfg.chop_flip_count).fillna(False)
    cond_flat = (
        (band_slope_atr < cfg.chop_slope_atr_min).fillna(False)
        & (in_band_ratio >= cfg.chop_slope_in_band_ratio).fillna(False)
    )
    is_choppy = (cond_in_band | cond_flips | cond_flat).astype(bool)

    out["atr_14"] = atr_14
    out["rvol_20"] = rvol_20
    out["band_width_atr"] = band_width_atr
    out["wide_band_caution"] = wide_band_caution
    out["in_band_ratio"] = in_band_ratio
    out["band_flip_count"] = band_flip_count
    out["band_slope_atr"] = band_slope_atr
    out["is_choppy"] = is_choppy
    return out

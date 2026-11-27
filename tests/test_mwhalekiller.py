"""Unit tests for MWhalekiller Support/Resistance Band V2 (Pine Script v5 parity)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.indicators.mwhalekiller import (
    BEARISH,
    BULLISH,
    NEUTRAL,
    compute_mwhalekiller,
    ta_ema_pine,
    ta_sma_pine,
)


def test_ta_ema_pine_sma_seeding_and_differs_from_pandas_ewm() -> None:
    """ta_ema_pine must seed index L-1 with the exact SMA of bars 0..L-1 and differ from pandas.ewm."""
    length = 5
    # Non-constant series where first value differs strongly from SMA of first 5 bars.
    prices = pd.Series([100.0, 120.0, 140.0, 160.0, 180.0, 190.0, 170.0, 210.0, 220.0, 200.0])

    pine_ema = ta_ema_pine(prices, length)
    pandas_ewm = prices.ewm(span=length, adjust=False).mean()

    # Indices 0..L-2 must be NaN.
    assert pine_ema.iloc[: length - 1].isna().all()

    # Index L-1 must equal the exact arithmetic mean of the first L bars.
    expected_seed = float(prices.iloc[:length].mean())  # 140.0
    assert pine_ema.iloc[length - 1] == pytest.approx(expected_seed, rel=0.0, abs=1e-12)

    # Subsequent bars must follow exact EMA recursion with alpha = 2 / (L + 1).
    alpha = 2.0 / (length + 1.0)
    expected_next = alpha * prices.iloc[length] + (1.0 - alpha) * expected_seed
    assert pine_ema.iloc[length] == pytest.approx(expected_next, rel=0.0, abs=1e-12)

    # Must strictly diverge from naive pandas.ewm(adjust=False) on short series.
    assert not np.isclose(
        pine_ema.iloc[length - 1],
        pandas_ewm.iloc[length - 1],
        rtol=1e-4,
    )
    assert not np.allclose(
        pine_ema.iloc[length - 1 :].to_numpy(),
        pandas_ewm.iloc[length - 1 :].to_numpy(),
        rtol=1e-4,
    )


def test_band_upper_lower_and_states() -> None:
    """Verify band_upper, band_lower, band_mid, band_width, band_width_pct, and band_state (+1/-1/0)."""
    # 1) Constant phase -> sma_21 == ema_34 -> state 0 (NEUTRAL)
    # 2) Strong rally -> sma_21 > ema_34 -> state +1 (BULLISH)
    # 3) Sharp selloff -> ema_34 > sma_21 -> state -1 (BEARISH)
    const_part = [100.0] * 50
    rally_part = [100.0 + i * 2.5 for i in range(1, 51)]
    selloff_part = [rally_part[-1] - i * 4.0 for i in range(1, 61)]
    closes = const_part + rally_part + selloff_part

    df = pd.DataFrame({"close": closes, "is_closed": True})
    result = compute_mwhalekiller(df)

    # Warmup indices 0..32: ema_34 is NaN, so band_upper/band_lower are NaN and band_state is 0.
    assert result["ema_34"].iloc[:33].isna().all()
    assert result["band_upper"].iloc[:33].isna().all()
    assert result["band_lower"].iloc[:33].isna().all()
    assert (result["band_state"].iloc[:33] == NEUTRAL).all()

    # Constant region after warmup (indices 33..49): ema_34 == sma_21 == 100.0 -> state 0.
    assert np.allclose(result["ema_34"].iloc[33:50], 100.0)
    assert np.allclose(result["sma_21"].iloc[33:50], 100.0)
    assert (result["band_state"].iloc[33:50] == NEUTRAL).all()
    assert np.allclose(result["band_width"].iloc[33:50], 0.0)

    # End of rally: sma_21 > ema_34 -> BULLISH (+1)
    rally_end = result.iloc[95]
    assert rally_end["sma_21"] > rally_end["ema_34"]
    assert rally_end["band_state"] == BULLISH
    assert rally_end["band_upper"] == pytest.approx(rally_end["sma_21"])
    assert rally_end["band_lower"] == pytest.approx(rally_end["ema_34"])
    assert rally_end["band_mid"] == pytest.approx((rally_end["ema_34"] + rally_end["sma_21"]) / 2.0)
    assert rally_end["band_width"] == pytest.approx(
        rally_end["band_upper"] - rally_end["band_lower"]
    )
    assert rally_end["band_width_pct"] == pytest.approx(
        rally_end["band_width"] / rally_end["close"]
    )

    # End of selloff: ema_34 > sma_21 -> BEARISH (-1)
    selloff_end = result.iloc[-1]
    assert selloff_end["ema_34"] > selloff_end["sma_21"]
    assert selloff_end["band_state"] == BEARISH
    assert selloff_end["band_upper"] == pytest.approx(selloff_end["ema_34"])
    assert selloff_end["band_lower"] == pytest.approx(selloff_end["sma_21"])

    # Invariant: band_upper >= band_lower wherever valid.
    valid = result["band_upper"].notna()
    assert (result.loc[valid, "band_upper"] >= result.loc[valid, "band_lower"]).all()


def test_short_history_under_200_bars_nan_safety() -> None:
    """When history has < 200 bars, ema_200 stays NaN cleanly while band fields still compute >= 34 bars."""
    # Case 1: 100 bars (>= 34, < 200)
    df_100 = pd.DataFrame({"close": np.linspace(50.0, 150.0, 100), "is_closed": True})
    res_100 = compute_mwhalekiller(df_100)
    assert res_100["ema_200"].isna().all()
    assert res_100["sma_21"].iloc[20:].notna().all()
    assert res_100["ema_34"].iloc[33:].notna().all()
    assert res_100["band_upper"].iloc[33:].notna().all()
    assert res_100["band_lower"].iloc[33:].notna().all()
    assert (res_100["band_state"].iloc[35:] == BULLISH).all()

    # Case 2: 15 bars (< 21) -> all indicators NaN, band_state == 0, no crash.
    df_15 = pd.DataFrame({"close": np.linspace(10.0, 25.0, 15), "is_closed": True})
    res_15 = compute_mwhalekiller(df_15)
    assert res_15["ema_34"].isna().all()
    assert res_15["sma_21"].isna().all()
    assert res_15["ema_200"].isna().all()
    assert res_15["band_upper"].isna().all()
    assert (res_15["band_state"] == NEUTRAL).all()

    # Case 3: Empty DataFrame -> no crash.
    df_empty = pd.DataFrame({"close": pd.Series(dtype="float64"), "is_closed": pd.Series(dtype="bool")})
    res_empty = compute_mwhalekiller(df_empty)
    assert res_empty.empty
    assert "ema_200" in res_empty.columns
    assert "band_state" in res_empty.columns


def test_compute_mwhalekiller_rejects_unclosed_candles() -> None:
    """Closed-candle invariant: indicators must refuse DataFrames with is_closed == False."""
    df = pd.DataFrame(
        {
            "close": np.linspace(100.0, 150.0, 50),
            "is_closed": [True] * 49 + [False],
        }
    )
    with pytest.raises(ValueError, match="Closed-candle invariant violated"):
        compute_mwhalekiller(df)


def test_ta_sma_pine_matches_rolling_mean() -> None:
    s = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0])
    sma = ta_sma_pine(s, 3)
    assert sma.iloc[:2].isna().all()
    assert list(sma.iloc[2:]) == [2.0, 3.0, 4.0]

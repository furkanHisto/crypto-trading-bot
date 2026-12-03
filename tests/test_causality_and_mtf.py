"""Zero look-ahead causality tests on swings/S&R zones & MTF close-time alignment tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from src.structure.features import compute_timeframe_features, compute_true_range
from src.structure.mtf import align_htf_to_ltf, build_mtf_frame, ensure_close_time_utc
from src.structure.swings import (
    SRZone,
    SwingPivot,
    build_causal_sr_zones,
    count_causal_zone_breaches,
    detect_causal_swings,
    get_active_sr_zones,
)


def _synthetic_ohlcv(n_bars: int = 120, timeframe_minutes: int = 60) -> pd.DataFrame:
    """Create a deterministic closed OHLCV series with oscillating swings."""
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    delta = timedelta(minutes=timeframe_minutes)
    rows = []
    for i in range(n_bars):
        wave = 120.0 * np.sin(i * 0.45) + 40.0 * np.cos(i * 0.22)
        base = 50_000.0 + i * 8.0 + wave
        open_px = base - 15.0
        close_px = base + 15.0
        high_px = max(open_px, close_px) + 60.0 + (i % 5) * 7.0
        low_px = min(open_px, close_px) - 60.0 - (i % 4) * 6.0
        ts = start + i * delta
        rows.append(
            {
                "timestamp": ts,
                "close_time": ts + delta,
                "open": float(open_px),
                "high": float(high_px),
                "low": float(low_px),
                "close": float(close_px),
                "volume": float(500.0 + (i % 9) * 50.0),
                "is_closed": True,
            }
        )
    df = pd.DataFrame(rows)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df["close_time"] = pd.to_datetime(df["close_time"], utc=True)
    return df


def test_zero_lookahead_swings_features_and_sr_zones_under_future_mutation() -> None:
    """Mutating future bars > t MUST leave swings, features, and S/R zones at index t unchanged."""
    df_full = _synthetic_ohlcv(n_bars=120, timeframe_minutes=60)
    cutoff_idx = 75
    as_of_close_utc = (df_full["timestamp"].iloc[cutoff_idx] + timedelta(hours=1)).to_pydatetime()

    # Truncated series up to bar t inclusive
    df_truncated = df_full.iloc[: cutoff_idx + 1].copy().reset_index(drop=True)

    # Aggressively mutated future series after index t (extreme +500% pump & -80% crash)
    df_mutated = df_full.copy()
    for j in range(cutoff_idx + 1, len(df_mutated)):
        factor = 6.0 if j % 2 == 0 else 0.2
        df_mutated.loc[j, "open"] *= factor
        df_mutated.loc[j, "high"] *= factor * 1.25
        df_mutated.loc[j, "low"] *= factor * 0.75
        df_mutated.loc[j, "close"] *= factor
        df_mutated.loc[j, "volume"] *= 50.0

    swings_trunc = detect_causal_swings(df_truncated, timeframe="1h", left=3, right=3)
    swings_full_at_t = [
        s
        for s in detect_causal_swings(df_full, timeframe="1h", left=3, right=3)
        if s.confirmed_index <= cutoff_idx
    ]
    swings_mut_at_t = [
        s
        for s in detect_causal_swings(df_mutated, timeframe="1h", left=3, right=3)
        if s.confirmed_index <= cutoff_idx
    ]

    assert len(swings_trunc) >= 4
    assert swings_trunc == swings_full_at_t
    assert swings_trunc == swings_mut_at_t

    # Every swing pivot at index i is strictly confirmed at i + 3 (never earlier).
    for pivot in swings_trunc:
        assert pivot.confirmed_index == pivot.pivot_index + 3
        assert pivot.confirmed_index <= cutoff_idx

    # Features up to cutoff_idx must be bit-for-bit identical despite future mutations.
    feat_trunc = compute_timeframe_features(df_truncated)
    feat_mut = compute_timeframe_features(df_mutated).iloc[: cutoff_idx + 1].reset_index(drop=True)
    for col in (
        "atr_14",
        "rvol_20",
        "band_width_atr",
        "wide_band_caution",
        "in_band_ratio",
        "band_flip_count",
        "band_slope_atr",
        "is_choppy",
    ):
        pd.testing.assert_series_equal(feat_trunc[col], feat_mut[col], check_names=True)

    # S/R zones at as_of_close_utc must be identical across truncated, full, and mutated futures.
    atr_at_t = float(feat_trunc["atr_14"].iloc[cutoff_idx])
    all_swings_mut = detect_causal_swings(df_mutated, timeframe="1h", left=3, right=3)
    zones_trunc = build_causal_sr_zones(
        swings_trunc, atr_value=atr_at_t, as_of_time_utc=as_of_close_utc, tolerance_atr=0.35
    )
    zones_mut = build_causal_sr_zones(
        all_swings_mut, atr_value=atr_at_t, as_of_time_utc=as_of_close_utc, tolerance_atr=0.35
    )
    assert len(zones_trunc) >= 1
    assert zones_trunc == zones_mut


def test_true_range_bar_zero_matches_pine_ta_tr_true() -> None:
    """Bar 0 True Range must equal high - low (matching TradingView ta.tr(true))."""
    df = _synthetic_ohlcv(n_bars=20, timeframe_minutes=15)
    tr = compute_true_range(df)
    assert tr.iloc[0] == pytest.approx(float(df["high"].iloc[0] - df["low"].iloc[0]))


def test_mtf_close_time_alignment_15m_to_1h_boundary() -> None:
    """15m 12:45-13:00 sees 1h 12:00-13:00, while 15m 12:30-12:45 sees ONLY 1h 11:00-12:00."""
    # Note: timestamp stores candle OPEN time (matching CCXT / Parquet).
    htf_1h = pd.DataFrame(
        [
            {
                "timestamp": datetime(2026, 5, 1, 11, 0, tzinfo=UTC),  # 11:00-12:00 UTC
                "open": 1090.0,
                "high": 1110.0,
                "low": 1080.0,
                "close": 1100.0,
                "volume": 100.0,
                "is_closed": True,
            },
            {
                "timestamp": datetime(2026, 5, 1, 12, 0, tzinfo=UTC),  # 12:00-13:00 UTC
                "open": 1100.0,
                "high": 1220.0,
                "low": 1095.0,
                "close": 1200.0,
                "volume": 150.0,
                "is_closed": True,
            },
        ]
    )

    ltf_15m = pd.DataFrame(
        [
            {
                "timestamp": datetime(2026, 5, 1, 12, 0, tzinfo=UTC),   # 12:00-12:15 UTC
                "open": 1100.0,
                "high": 1125.0,
                "low": 1095.0,
                "close": 1120.0,
                "volume": 30.0,
                "is_closed": True,
            },
            {
                "timestamp": datetime(2026, 5, 1, 12, 15, tzinfo=UTC),  # 12:15-12:30 UTC
                "open": 1120.0,
                "high": 1150.0,
                "low": 1115.0,
                "close": 1140.0,
                "volume": 35.0,
                "is_closed": True,
            },
            {
                "timestamp": datetime(2026, 5, 1, 12, 30, tzinfo=UTC),  # 12:30-12:45 UTC
                "open": 1140.0,
                "high": 1180.0,
                "low": 1135.0,
                "close": 1170.0,
                "volume": 40.0,
                "is_closed": True,
            },
            {
                "timestamp": datetime(2026, 5, 1, 12, 45, tzinfo=UTC),  # 12:45-13:00 UTC
                "open": 1170.0,
                "high": 1220.0,
                "low": 1165.0,
                "close": 1200.0,
                "volume": 45.0,
                "is_closed": True,
            },
        ]
    )

    aligned = align_htf_to_ltf(
        ltf_df=ltf_15m,
        htf_df=htf_1h,
        ltf_timeframe="15m",
        htf_timeframe="1h",
        columns=["close"],
    )

    # 12:30-12:45 UTC (index 2, close_time_utc = 12:45) MUST see ONLY 11:00-12:00 1h bar (1100.0)
    bar_1230 = aligned.iloc[2]
    assert bar_1230["close_time_utc"] == pd.Timestamp("2026-05-01T12:45:00Z")
    assert bar_1230["htf_1h_close_time_utc"] == pd.Timestamp("2026-05-01T12:00:00Z")
    assert bar_1230["htf_1h_close"] == pytest.approx(1100.0)

    # 12:45-13:00 UTC (index 3, close_time_utc = 13:00) NOW sees 12:00-13:00 1h bar (1200.0)
    bar_1245 = aligned.iloc[3]
    assert bar_1245["close_time_utc"] == pd.Timestamp("2026-05-01T13:00:00Z")
    assert bar_1245["htf_1h_close_time_utc"] == pd.Timestamp("2026-05-01T13:00:00Z")
    assert bar_1245["htf_1h_close"] == pytest.approx(1200.0)


def test_mtf_close_time_alignment_5m_to_15m_for_setup_c() -> None:
    """5m -> 15m alignment must enforce 15m_close_time_utc <= 5m_close_time_utc."""
    htf_15m = pd.DataFrame(
        [
            {
                "timestamp": datetime(2026, 5, 1, 11, 45, tzinfo=UTC),  # closes 12:00 UTC
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
                "volume": 10.0,
                "is_closed": True,
            },
            {
                "timestamp": datetime(2026, 5, 1, 12, 0, tzinfo=UTC),   # closes 12:15 UTC
                "open": 100.5,
                "high": 112.0,
                "low": 100.5,
                "close": 110.0,
                "volume": 80.0,
                "is_closed": True,
            },
        ]
    )
    ltf_5m = pd.DataFrame(
        [
            {
                "timestamp": datetime(2026, 5, 1, 12, 5, tzinfo=UTC),   # 12:05-12:10 UTC
                "open": 104.0,
                "high": 106.0,
                "low": 103.0,
                "close": 105.0,
                "volume": 20.0,
                "is_closed": True,
            },
            {
                "timestamp": datetime(2026, 5, 1, 12, 10, tzinfo=UTC),  # 12:10-12:15 UTC
                "open": 105.0,
                "high": 112.0,
                "low": 105.0,
                "close": 110.0,
                "volume": 30.0,
                "is_closed": True,
            },
        ]
    )

    merged = build_mtf_frame(ltf_5m, ltf_timeframe="5m", htf_frames={"15m": htf_15m}, columns=["close"])
    assert merged.iloc[0]["htf_15m_close"] == pytest.approx(100.5)
    assert merged.iloc[1]["htf_15m_close"] == pytest.approx(110.0)


def test_sr_zone_recency_and_breach_decay_zero_lookahead() -> None:
    """Prove 0% look-ahead on recency expiry & breach-decay when future bars (> t) whipsaw."""
    df_full = _synthetic_ohlcv(n_bars=260, timeframe_minutes=60)
    cutoff_idx = 140
    df_trunc = df_full.iloc[: cutoff_idx + 1].copy().reset_index(drop=True)

    # Mutate all future bars > cutoff_idx to violently whipsaw through all price levels
    df_future_whipsaw = df_full.copy()
    for j in range(cutoff_idx + 1, len(df_future_whipsaw)):
        px = 60_000.0 if j % 2 == 0 else 40_000.0
        df_future_whipsaw.loc[j, "open"] = 50_000.0
        df_future_whipsaw.loc[j, "high"] = 61_000.0
        df_future_whipsaw.loc[j, "low"] = 39_000.0
        df_future_whipsaw.loc[j, "close"] = px

    feat_trunc = ensure_close_time_utc(compute_timeframe_features(df_trunc), "1h")
    feat_whip = ensure_close_time_utc(compute_timeframe_features(df_future_whipsaw), "1h")
    as_of_utc = feat_trunc["close_time_utc"].iloc[cutoff_idx].to_pydatetime()
    atr_at_t = float(feat_trunc["atr_14"].iloc[cutoff_idx])

    pivots_trunc = detect_causal_swings(feat_trunc, timeframe="1h", left=3, right=3)
    pivots_whip = detect_causal_swings(feat_whip, timeframe="1h", left=3, right=3)

    active_trunc = get_active_sr_zones(
        pivots=pivots_trunc,
        df_with_close_time=feat_trunc,
        atr_value=atr_at_t,
        as_of_time_utc=as_of_utc,
        timeframe="1h",
        max_age_bars=200,
        max_zone_breaches=3,
    )
    active_whip = get_active_sr_zones(
        pivots=pivots_whip,
        df_with_close_time=feat_whip,
        atr_value=atr_at_t,
        as_of_time_utc=as_of_utc,
        timeframe="1h",
        max_age_bars=200,
        max_zone_breaches=3,
    )
    assert len(active_trunc) >= 1
    assert active_trunc == active_whip

    # Explicit breach-decay check (decays at >= 3 clean cross-zone closes)
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    pivots_manual = [
        SwingPivot(
            kind="HIGH",
            timeframe="1h",
            pivot_index=5,
            confirmed_index=8,
            pivot_time_utc=t0 + timedelta(hours=6),
            confirmed_time_utc=t0 + timedelta(hours=9),
            price=1002.0,
        ),
        SwingPivot(
            kind="HIGH",
            timeframe="1h",
            pivot_index=12,
            confirmed_index=15,
            pivot_time_utc=t0 + timedelta(hours=13),
            confirmed_time_utc=t0 + timedelta(hours=16),
            price=1004.0,
        ),
    ]
    # Closes starting at hour 9: below(990) -> above(1010)[#1] -> below(990)[#2] -> above(1010)[#3]
    closes_seq = [995.0] * 8 + [990.0, 1010.0, 990.0, 1010.0] + [1015.0] * 210
    rows = []
    for idx, c in enumerate(closes_seq):
        ts = t0 + idx * timedelta(hours=1)
        rows.append(
            {
                "timestamp": ts,
                "close_time_utc": ts + timedelta(hours=1),
                "open": c,
                "high": c + 2.0,
                "low": c - 2.0,
                "close": c,
                "volume": 100.0,
                "is_closed": True,
            }
        )
    breach_df = pd.DataFrame(rows)
    breach_df["timestamp"] = pd.to_datetime(breach_df["timestamp"], utc=True)
    breach_df["close_time_utc"] = pd.to_datetime(breach_df["close_time_utc"], utc=True)

    zone = SRZone(
        timeframe="1h",
        price_center=1003.0,
        price_low=1002.0,
        price_high=1004.0,
        touch_count=2,
        first_confirmed_time_utc=t0 + timedelta(hours=9),
        last_confirmed_time_utc=t0 + timedelta(hours=16),
        last_touch_time_utc=t0 + timedelta(hours=16),
        zone_type="RESISTANCE",
        pivot_prices=[1002.0, 1004.0],
    )
    # After 2 breaches (index 10 -> close_time t0 + 11h): still < 3
    assert count_causal_zone_breaches(zone, breach_df, t0 + timedelta(hours=11)) == 2
    # On 3rd breach (index 11 -> close_time t0 + 12h): reaches 3 -> inactive!
    assert count_causal_zone_breaches(zone, breach_df, t0 + timedelta(hours=12)) == 3
    assert (
        get_active_sr_zones(
            pivots=pivots_manual,
            df_with_close_time=breach_df,
            atr_value=20.0,
            as_of_time_utc=t0 + timedelta(hours=20),
            timeframe="1h",
            max_age_bars=200,
            max_zone_breaches=3,
        )
        == []
    )

    # Recency check: if max_zone_breaches is high (10), zone with last_touch at +16h
    # is active at +216h (exact 200h age) and expired at +217h (201h > 200h).
    assert (
        len(
            get_active_sr_zones(
                pivots=pivots_manual,
                df_with_close_time=breach_df,
                atr_value=20.0,
                as_of_time_utc=t0 + timedelta(hours=216),
                timeframe="1h",
                max_age_bars=200,
                max_zone_breaches=10,
            )
        )
        == 1
    )
    assert (
        get_active_sr_zones(
            pivots=pivots_manual,
            df_with_close_time=breach_df,
            atr_value=20.0,
            as_of_time_utc=t0 + timedelta(hours=217),
            timeframe="1h",
            max_age_bars=200,
            max_zone_breaches=10,
        )
        == []
    )

"""Unit tests for Phase 2 StrategyEngine: Setups A/B/C, all 5 hard vetos, chop, and intrabar rules."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from src.config import RiskConfig, StrategyConfig
from src.strategy.engine import StrategyEngine
from src.strategy.schemas import Direction, SetupTier, SetupType, SignalState
from src.structure.features import compute_timeframe_features


def _build_uptrend_base(
    n_bars: int = 80,
    start: datetime | None = None,
    tf_minutes: int = 15,
    start_price: float = 1000.0,
    step: float = 3.0,
    spread: float = 4.0,
) -> pd.DataFrame:
    """Build a clean, non-choppy uptrending closed OHLCV DataFrame (sma_21 > ema_34, close > band_upper)."""
    t0 = start or datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    delta = timedelta(minutes=tf_minutes)
    rows = []
    for i in range(n_bars):
        c = start_price + i * step
        o = c - step * 0.6
        h = c + spread * 0.5
        lo = o - spread * 0.5
        ts = t0 + i * delta
        rows.append(
            {
                "timestamp": ts,
                "close_time": ts + delta,
                "open": float(o),
                "high": float(h),
                "low": float(lo),
                "close": float(c),
                "volume": 100.0,
                "is_closed": True,
            }
        )
    df = pd.DataFrame(rows)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df["close_time"] = pd.to_datetime(df["close_time"], utc=True)
    return df


def _append_bar(
    df: pd.DataFrame,
    tf_minutes: int,
    open_px: float,
    high_px: float,
    low_px: float,
    close_px: float,
    volume: float = 100.0,
) -> pd.DataFrame:
    delta = timedelta(minutes=tf_minutes)
    next_ts = df["timestamp"].iloc[-1] + delta
    new_row = pd.DataFrame(
        [
            {
                "timestamp": next_ts,
                "close_time": next_ts + delta,
                "open": float(open_px),
                "high": float(high_px),
                "low": float(low_px),
                "close": float(close_px),
                "volume": float(volume),
                "is_closed": True,
            }
        ]
    )
    new_row["timestamp"] = pd.to_datetime(new_row["timestamp"], utc=True)
    new_row["close_time"] = pd.to_datetime(new_row["close_time"], utc=True)
    return pd.concat([df, new_row], ignore_index=True)


def test_setup_a_single_retest_and_deterministic_signal_id() -> None:
    """Clean uptrend pullback wick into band + close above band_upper emits CONFIRMED A_SINGLE."""
    df = _build_uptrend_base(n_bars=70, tf_minutes=15, start_price=1000.0, step=3.5, spread=6.0)
    feat = compute_timeframe_features(df)
    up = float(feat["band_upper"].iloc[-1])
    lo = float(feat["band_lower"].iloc[-1])

    # Add a single-retest bar: dips into band with >= 35% lower wick and closes just above band_upper
    wick_low = (up + lo) / 2.0
    close_px = up + 2.0
    open_px = up + 1.0
    high_px = close_px + 1.0
    df = _append_bar(df, 15, open_px=open_px, high_px=high_px, low_px=wick_low, close_px=close_px)

    engine = StrategyEngine()
    signals = engine.evaluate_closed_bars(symbol="BTC/USDT:USDT", entry_tf="15m", entry_df=df)
    assert len(signals) >= 1
    sig = signals[-1]
    assert sig.state is SignalState.CONFIRMED
    assert sig.setup_type is SetupType.A_SINGLE
    assert sig.tier is SetupTier.STANDARD
    assert sig.direction is Direction.LONG
    assert sig.signal_id.startswith("BTCUSDT_15M_LONG_")
    assert sig.veto_reasons == []


def test_setup_a_double_retest_emits_a_plus() -> None:
    """Touch #1 -> bounce >= 0.40 * ATR -> Touch #2 within 2..12 bars -> emits A_DOUBLE (A_PLUS)."""
    df = _build_uptrend_base(n_bars=68, tf_minutes=15, start_price=1000.0, step=3.5, spread=6.0)
    # Impulse leg establishing a high enough swing top (~1315) so pullback to band (~1215) has > 2R room to TP1
    df = _append_bar(df, 15, open_px=1238.0, high_px=1285.0, low_px=1236.0, close_px=1280.0)
    df = _append_bar(df, 15, open_px=1280.0, high_px=1320.0, low_px=1275.0, close_px=1260.0)

    feat = compute_timeframe_features(df)
    up = float(feat["band_upper"].iloc[-1])
    lo = float(feat["band_lower"].iloc[-1])
    atr = float(feat["atr_14"].iloc[-1])

    # Touch #1: shallow touch closing inside band (registers Touch #1 without firing A_SINGLE)
    mid = (up + lo) / 2.0
    df = _append_bar(df, 15, open_px=up + 4.0, high_px=up + 5.0, low_px=mid, close_px=mid + 0.5)

    # Bounce bar: rallies away >= 0.40 * ATR above band_upper
    feat2 = compute_timeframe_features(df)
    up2 = float(feat2["band_upper"].iloc[-1])
    bounce_close = up2 + max(0.65 * atr, 8.0)
    df = _append_bar(
        df, 15, open_px=up2 + 0.5, high_px=bounce_close + 2.0, low_px=up2, close_px=bounce_close
    )

    # Touch #2 (2 bars after Touch #1): dips back into band and closes back above band_upper
    feat3 = compute_timeframe_features(df)
    up3 = float(feat3["band_upper"].iloc[-1])
    lo3 = float(feat3["band_lower"].iloc[-1])
    df = _append_bar(
        df,
        15,
        open_px=up3 + 2.0,
        high_px=up3 + 8.0,
        low_px=(up3 + lo3) / 2.0,
        close_px=up3 + 7.0,
    )

    engine = StrategyEngine()
    signals = engine.evaluate_closed_bars(symbol="ETH/USDT:USDT", entry_tf="15m", entry_df=df)
    double_sigs = [s for s in signals if s.setup_type is SetupType.A_DOUBLE]
    assert len(double_sigs) == 1
    assert double_sigs[0].tier is SetupTier.A_PLUS
    assert double_sigs[0].state is SignalState.CONFIRMED


def test_setup_b_no_entry_on_step1_break_confirms_only_after_retest() -> None:
    """Setup B must NOT confirm on Step 1 break bar; confirms only after pullback retest + rejection."""
    # Start in clean downtrend for 65 bars so close < band_lower (last_full_side == -1)
    df = _build_uptrend_base(n_bars=65, tf_minutes=15, start_price=1500.0, step=-3.5, spread=6.0)
    feat = compute_timeframe_features(df)
    up = float(feat["band_upper"].iloc[-1])

    # Step 1 Break bar: closes decisively above band_upper from below
    break_close = up + 4.0
    df_step1 = _append_bar(
        df, 15, open_px=up - 8.0, high_px=break_close + 1.0, low_px=up - 9.0, close_px=break_close, volume=200.0
    )

    engine = StrategyEngine()
    step1_confirmed = engine.evaluate_closed_bars(
        symbol="SOL/USDT:USDT", entry_tf="15m", entry_df=df_step1
    )
    # Zero confirmed entries on the Step 1 break bar!
    assert all(s.timestamp_utc != df_step1["close_time"].iloc[-1].to_pydatetime() for s in step1_confirmed)

    # Step 1 emits POTENTIAL when include_potential=True
    step1_with_pot = engine.evaluate_closed_bars(
        symbol="SOL/USDT:USDT", entry_tf="15m", entry_df=df_step1, include_potential=True
    )
    assert any(
        s.setup_type is SetupType.B_BREAK_RETEST and s.state is SignalState.POTENTIAL
        for s in step1_with_pot
    )

    # Step 2 Retest + Step 3 Confirmation with RVOL >= 1.1
    feat_b = compute_timeframe_features(df_step1)
    up_b = float(feat_b["band_upper"].iloc[-1])
    lo_b = float(feat_b["band_lower"].iloc[-1])
    df_retest = _append_bar(
        df_step1,
        15,
        open_px=up_b + 1.0,
        high_px=up_b + 3.5,
        low_px=(up_b + lo_b) / 2.0,
        close_px=up_b + 3.0,
        volume=250.0,  # RVOL ~ 2.4 >= 1.1
    )
    confirmed_after = engine.evaluate_closed_bars(
        symbol="SOL/USDT:USDT", entry_tf="15m", entry_df=df_retest
    )
    b_sigs = [s for s in confirmed_after if s.setup_type is SetupType.B_BREAK_RETEST]
    assert len(b_sigs) == 1
    assert b_sigs[0].state is SignalState.CONFIRMED
    assert b_sigs[0].direction is Direction.LONG


def test_setup_c_requires_15m_extension_and_physical_5m_band_touch() -> None:
    """Setup C fires ONLY when 15m is extended > 1.2 * ATR_15m AND 5m physically touches 5m band."""
    t0 = datetime(2026, 6, 10, 0, 0, tzinfo=UTC)
    df_15m_normal = _build_uptrend_base(
        n_bars=60, start=t0, tf_minutes=15, start_price=1000.0, step=2.0, spread=25.0
    )
    # Build matching 5m series covering the exact same 15 hours (180 x 5m bars)
    df_5m = _build_uptrend_base(
        n_bars=180, start=t0, tf_minutes=5, start_price=1000.0, step=2.0 / 3.0, spread=10.0
    )
    feat_5m = compute_timeframe_features(df_5m)
    up_5m = float(feat_5m["band_upper"].iloc[-1])
    lo_5m = float(feat_5m["band_lower"].iloc[-1])

    # Add a 5m bar at 15:00-15:05 UTC that touches 5m band
    df_5m_touch = _append_bar(
        df_5m, 5, open_px=up_5m + 1.0, high_px=up_5m + 4.0, low_px=(up_5m + lo_5m) / 2.0, close_px=up_5m + 3.0
    )

    engine = StrategyEngine()
    # Case 1: 15m is NOT overextended (distance <= 1.2 * ATR_15m) -> 0 Setup C signals
    sigs_no_ext = engine.evaluate_closed_bars(
        symbol="BTC/USDT:USDT",
        entry_tf="5m",
        entry_df=df_5m_touch,
        htf_dfs={"15m": df_15m_normal},
    )
    assert sigs_no_ext == []

    # Create explosive 15m impulse bar closing at 15:00 UTC (> 1.2 * ATR_15m above 15m band_upper)
    df_15m_ext = df_15m_normal.copy()
    feat_15m = compute_timeframe_features(df_15m_ext)
    up_15m = float(feat_15m["band_upper"].iloc[-1])
    atr_15m = float(feat_15m["atr_14"].iloc[-1])
    impulse_close = up_15m + 2.5 * atr_15m
    df_15m_ext.loc[len(df_15m_ext) - 1, "high"] = impulse_close + 2.0
    df_15m_ext.loc[len(df_15m_ext) - 1, "close"] = impulse_close

    # Case 2: 15m extended, but 5m bar bounces in mid-air WITHOUT touching 5m band -> 0 signals
    df_5m_no_touch = _append_bar(
        df_5m, 5, open_px=up_5m + 4.0, high_px=up_5m + 6.0, low_px=up_5m + 2.5, close_px=up_5m + 5.0
    )
    sigs_no_touch = engine.evaluate_closed_bars(
        symbol="BTC/USDT:USDT",
        entry_tf="5m",
        entry_df=df_5m_no_touch,
        htf_dfs={"15m": df_15m_ext},
    )
    assert sigs_no_touch == []

    # Case 3: 15m extended AND 5m physically touches 5m band -> CONFIRMED C_5M_FALLBACK (SEMI_RISKY)
    sigs_ok = engine.evaluate_closed_bars(
        symbol="BTC/USDT:USDT",
        entry_tf="5m",
        entry_df=df_5m_touch,
        htf_dfs={"15m": df_15m_ext},
    )
    assert len(sigs_ok) == 1
    assert sigs_ok[0].setup_type is SetupType.C_5M_FALLBACK
    assert sigs_ok[0].tier is SetupTier.SEMI_RISKY
    assert sigs_ok[0].effective_risk_pct == pytest.approx(0.005)


def test_all_five_hard_vetos_and_choppy_filter() -> None:
    """Verify CHOPPY_REGIME plus all 5 deterministic vetos block candidates with exact reasons."""
    t0 = datetime(2026, 7, 1, 0, 0, tzinfo=UTC)
    engine = StrategyEngine()

    # --- 0. CHOPPY_REGIME blocks sideways whipsaws ---
    rows = []
    for i in range(80):
        c = 1000.0 + (8.0 if i % 2 == 0 else -8.0)
        ts = t0 + i * timedelta(minutes=15)
        rows.append(
            {
                "timestamp": ts,
                "close_time": ts + timedelta(minutes=15),
                "open": 1000.0,
                "high": c + 12.0,
                "low": c - 12.0,
                "close": c,
                "volume": 100.0,
                "is_closed": True,
            }
        )
    choppy_df = pd.DataFrame(rows)
    choppy_df["timestamp"] = pd.to_datetime(choppy_df["timestamp"], utc=True)
    choppy_df["close_time"] = pd.to_datetime(choppy_df["close_time"], utc=True)
    assert engine.evaluate_closed_bars(symbol="BTC/USDT:USDT", entry_tf="15m", entry_df=choppy_df) == []

    # Base clean 15m candidate setup for Veto #1, #2, #3, #4, #5 tests
    base_15m = _build_uptrend_base(
        n_bars=80, start=t0, tf_minutes=15, start_price=1000.0, step=3.5, spread=6.0
    )
    feat = compute_timeframe_features(base_15m)
    up = float(feat["band_upper"].iloc[-1])
    lo = float(feat["band_lower"].iloc[-1])
    atr = float(feat["atr_14"].iloc[-1])

    retest_15m = _append_bar(
        base_15m,
        15,
        open_px=up + 1.0,
        high_px=up + 3.0,
        low_px=(up + lo) / 2.0,
        close_px=up + 2.0,
    )
    entry_close = up + 2.0

    # --- 1. Veto #1 (HTF_BAND_TRAP) & Veto #2 (OBSTRUCTION_RR): overhead 1h band right above entry ---
    # Build 1h series ending before retest_15m whose band_lower sits just +3 points above entry_close
    htf_1h_ceiling = _build_uptrend_base(
        n_bars=50, start=t0 - timedelta(hours=35), tf_minutes=60, start_price=entry_close + 60.0, step=-1.0, spread=4.0
    )
    # Align 1h band right overhead entry_close + 3.0
    feat_1h = compute_timeframe_features(htf_1h_ceiling)
    shift_needed = (entry_close + 3.0) - float(feat_1h["band_lower"].iloc[-1])
    for col in ("open", "high", "low", "close"):
        htf_1h_ceiling[col] = htf_1h_ceiling[col] + shift_needed

    vetoed_trap = engine.evaluate_closed_bars(
        symbol="BTC/USDT:USDT",
        entry_tf="15m",
        entry_df=retest_15m,
        htf_dfs={"1h": htf_1h_ceiling},
        include_vetoed=True,
    )
    last_trap = vetoed_trap[-1]
    assert last_trap.state is SignalState.INVALIDATED
    assert any("HTF_BAND_TRAP" in v for v in last_trap.veto_reasons)
    assert any("OBSTRUCTION_RR" in v for v in last_trap.veto_reasons)

    # --- 3. Veto #3 (ANTI_CHASING): entry close > 1.0 * ATR above band_upper ---
    chased_close = up + 2.5 * atr
    chased_15m = _append_bar(
        base_15m,
        15,
        open_px=up + 0.5,
        high_px=chased_close + 1.0,
        low_px=lo,
        close_px=chased_close,
    )
    vetoed_chase = engine.evaluate_closed_bars(
        symbol="BTC/USDT:USDT",
        entry_tf="15m",
        entry_df=chased_15m,
        include_vetoed=True,
    )
    assert vetoed_chase[-1].state is SignalState.INVALIDATED
    assert any("ANTI_CHASING" in v for v in vetoed_chase[-1].veto_reasons)

    # --- 4. Veto #4 (COUNTERTREND_LOCK): 15m Long against clean bearish 4h trend ---
    htf_4h_bear = _build_uptrend_base(
        n_bars=60,
        start=t0 - timedelta(hours=220),
        tf_minutes=240,
        start_price=entry_close + 800.0,
        step=-8.0,
        spread=10.0,
    )
    vetoed_ct = engine.evaluate_closed_bars(
        symbol="BTC/USDT:USDT",
        entry_tf="15m",
        entry_df=retest_15m,
        htf_dfs={"4h": htf_4h_bear},
        include_vetoed=True,
    )
    assert vetoed_ct[-1].state is SignalState.INVALIDATED
    assert any("COUNTERTREND_LOCK" in v for v in vetoed_ct[-1].veto_reasons)

    # --- 5. Veto #5 (MIN_SL_FLOOR): ultra-compressed volatility on high-priced asset (< 0.35% SL) ---
    tiny_vol_df = _build_uptrend_base(
        n_bars=75, start=t0, tf_minutes=15, start_price=100_000.0, step=5.0, spread=8.0
    )
    feat_tv = compute_timeframe_features(tiny_vol_df)
    up_tv = float(feat_tv["band_upper"].iloc[-1])
    lo_tv = float(feat_tv["band_lower"].iloc[-1])
    tiny_retest = _append_bar(
        tiny_vol_df,
        15,
        open_px=up_tv + 4.0,
        high_px=up_tv + 7.0,
        low_px=(up_tv + lo_tv) / 2.0,
        close_px=up_tv + 6.0,
    )
    vetoed_sl = engine.evaluate_closed_bars(
        symbol="BTC/USDT:USDT",
        entry_tf="15m",
        entry_df=tiny_retest,
        include_vetoed=True,
    )
    assert vetoed_sl[-1].state is SignalState.INVALIDATED
    assert any("MIN_SL_FLOOR" in v for v in vetoed_sl[-1].veto_reasons)


def test_intrabar_warning_strictly_emits_only_early_warning_and_closed_rejects_open_bars() -> None:
    """evaluate_intrabar_warning emits ONLY EARLY_WARNING; evaluate_closed_bars rejects unclosed bars."""
    df = _build_uptrend_base(n_bars=70, tf_minutes=15, start_price=1000.0, step=3.5, spread=6.0)
    feat = compute_timeframe_features(df)
    up = float(feat["band_upper"].iloc[-1])
    lo = float(feat["band_lower"].iloc[-1])

    engine = StrategyEngine(StrategyConfig(), RiskConfig())
    live_candle = {
        "timestamp": df["timestamp"].iloc[-1] + timedelta(minutes=15),
        "open": up + 2.0,
        "high": up + 4.0,
        "low": (up + lo) / 2.0,
        "close": up + 1.0,
        "volume": 25.0,
    }
    warn_sig = engine.evaluate_intrabar_warning(
        symbol="BTC/USDT:USDT",
        entry_tf="15m",
        closed_df=df,
        live_candle=live_candle,
    )
    assert warn_sig is not None
    assert warn_sig.state is SignalState.EARLY_WARNING

    # Passing unclosed bar into evaluate_closed_bars must raise ValueError
    unclosed_df = df.copy()
    unclosed_df.loc[len(unclosed_df) - 1, "is_closed"] = False
    with pytest.raises(ValueError, match="Closed-candle invariant violated"):
        engine.evaluate_closed_bars(symbol="BTC/USDT:USDT", entry_tf="15m", entry_df=unclosed_df)


def test_fix1_4h_sr_zone_blocks_15m_tp1_until_decayed_by_three_breaches() -> None:
    """Active 4h_sr_zone blocks 15m TP1 when too close, and stops blocking once breached >= 3 times."""
    t0 = datetime(2026, 8, 1, 0, 0, tzinfo=UTC)
    base_15m = _build_uptrend_base(
        n_bars=80, start=t0, tf_minutes=15, start_price=1000.0, step=3.5, spread=6.0
    )
    feat = compute_timeframe_features(base_15m)
    up = float(feat["band_upper"].iloc[-1])
    lo = float(feat["band_lower"].iloc[-1])
    retest_15m = _append_bar(
        base_15m, 15, open_px=up + 1.0, high_px=up + 3.0, low_px=(up + lo) / 2.0, close_px=up + 2.5
    )
    entry_close = up + 2.5
    zone_level = entry_close + 4.0  # Overhead resistance much closer than 1.5R

    # Build 4h history ending before retest_15m with 2 confirmed swing highs at zone_level (0 breaches)
    h4_start = t0 - timedelta(hours=200)
    h4_rows = []
    for k in range(50):
        ts = h4_start + k * timedelta(hours=4)
        # Create two clear pivot highs at k=20 and k=32 around zone_level, staying below afterwards
        if k in (20, 32):
            c, h, l_px = zone_level - 8.0, zone_level, zone_level - 15.0
        else:
            c, h, l_px = zone_level - 30.0, zone_level - 20.0, zone_level - 40.0
        h4_rows.append(
            {
                "timestamp": ts,
                "close_time": ts + timedelta(hours=4),
                "open": c - 2.0,
                "high": h,
                "low": l_px,
                "close": c,
                "volume": 500.0,
                "is_closed": True,
            }
        )
    df_4h_active = pd.DataFrame(h4_rows)
    df_4h_active["timestamp"] = pd.to_datetime(df_4h_active["timestamp"], utc=True)
    df_4h_active["close_time"] = pd.to_datetime(df_4h_active["close_time"], utc=True)

    # Allow countertrend so we isolate 4h_sr_zone TP1 obstruction specifically
    engine = StrategyEngine(StrategyConfig(allow_countertrend=True))
    sigs_blocked = engine.evaluate_closed_bars(
        symbol="BTC/USDT:USDT",
        entry_tf="15m",
        entry_df=retest_15m,
        htf_dfs={"4h": df_4h_active},
        include_vetoed=True,
    )
    assert sigs_blocked[-1].state is SignalState.INVALIDATED
    assert any("OBSTRUCTION_RR" in v and "4h_sr_zone" in v for v in sigs_blocked[-1].veto_reasons)

    # Now make price slice cleanly across zone_level 3 times on closed 4h bars k=38..42 (still <= as_of),
    # rallying far above (+150 pts > 3R) so the new 4h swing high leaves ample room for TP1/TP2.
    df_4h_decayed = df_4h_active.copy()
    whipsaw_closes = [zone_level - 25.0, zone_level + 150.0, zone_level - 25.0, zone_level + 150.0]
    for offset, wc in enumerate(whipsaw_closes):
        idx = 38 + offset
        df_4h_decayed.loc[idx, "open"] = zone_level
        df_4h_decayed.loc[idx, "high"] = wc + 5.0
        df_4h_decayed.loc[idx, "low"] = wc - 5.0
        df_4h_decayed.loc[idx, "close"] = wc
    # Pull back cleanly so final 4h band sits below entry_close (not overhead)
    for idx in range(42, 50):
        df_4h_decayed.loc[idx, "open"] = entry_close - 80.0
        df_4h_decayed.loc[idx, "high"] = entry_close - 70.0
        df_4h_decayed.loc[idx, "low"] = entry_close - 90.0
        df_4h_decayed.loc[idx, "close"] = entry_close - 75.0

    sigs_decayed = engine.evaluate_closed_bars(
        symbol="BTC/USDT:USDT",
        entry_tf="15m",
        entry_df=retest_15m,
        htf_dfs={"4h": df_4h_decayed},
    )
    assert len(sigs_decayed) >= 1
    assert sigs_decayed[-1].state is SignalState.CONFIRMED


def test_fix2_strict_counter_color_wick_ratio_requirement() -> None:
    """Counter-color confirmation candle requires >= 0.45 rejection wick; < 0.45 is rejected."""
    base = _build_uptrend_base(n_bars=70, tf_minutes=15, start_price=1000.0, step=3.5, spread=6.0)
    feat = compute_timeframe_features(base)
    up = float(feat["band_upper"].iloc[-1])

    engine = StrategyEngine()

    # Bearish close (close < open) on a LONG pullback with lower_wick / range = 8 / 20 = 0.40 (< 0.45)
    # Range = 20 (low = up - 4, high = up + 16), open = up + 6, close = up + 4 -> lower_wick = (up+4)-(up-4) = 8 (0.40)
    weak_red = _append_bar(
        base, 15, open_px=up + 6.0, high_px=up + 16.0, low_px=up - 4.0, close_px=up + 4.0
    )
    assert engine.evaluate_closed_bars(symbol="BTC/USDT:USDT", entry_tf="15m", entry_df=weak_red) == []

    # Bearish close (close < open) with strong lower rejection wick = 12 / 20 = 0.60 (>= 0.45) -> CONFIRMED!
    strong_red_pinbar = _append_bar(
        base, 15, open_px=up + 5.0, high_px=up + 8.0, low_px=up - 12.0, close_px=up + 4.0
    )
    sigs = engine.evaluate_closed_bars(
        symbol="BTC/USDT:USDT", entry_tf="15m", entry_df=strong_red_pinbar
    )
    assert len(sigs) == 1
    assert sigs[0].state is SignalState.CONFIRMED


def test_fix3_band_pinch_blocks_setup_a() -> None:
    """Setup A is blocked with BAND_PINCH when band_width_atr < min_band_width_atr_setup_a (0.15)."""
    # High intrabar spread (ATR ~ 60) with tiny trend drift (step = 0.3) -> band_width ~ 3 -> bw_atr ~ 0.05 < 0.15
    t0 = datetime(2026, 8, 5, 0, 0, tzinfo=UTC)
    rows = []
    for i in range(75):
        base_px = 1000.0 + i * 0.35
        ts = t0 + i * timedelta(minutes=15)
        rows.append(
            {
                "timestamp": ts,
                "close_time": ts + timedelta(minutes=15),
                "open": base_px - 2.0,
                "high": base_px + 35.0,
                "low": base_px - 35.0,
                "close": base_px + 10.0,
                "volume": 100.0,
                "is_closed": True,
            }
        )
    pinch_df = pd.DataFrame(rows)
    pinch_df["timestamp"] = pd.to_datetime(pinch_df["timestamp"], utc=True)
    pinch_df["close_time"] = pd.to_datetime(pinch_df["close_time"], utc=True)

    feat = compute_timeframe_features(pinch_df)
    up = float(feat["band_upper"].iloc[-1])
    lo = float(feat["band_lower"].iloc[-1])
    assert float(feat["band_width_atr"].iloc[-1]) < 0.15

    pinch_retest = _append_bar(
        pinch_df, 15, open_px=up + 1.0, high_px=up + 6.0, low_px=lo - 8.0, close_px=up + 4.0
    )
    engine = StrategyEngine()
    assert engine.evaluate_closed_bars(symbol="BTC/USDT:USDT", entry_tf="15m", entry_df=pinch_retest) == []

    vetoed = engine.evaluate_closed_bars(
        symbol="BTC/USDT:USDT", entry_tf="15m", entry_df=pinch_retest, include_vetoed=True
    )
    assert any("BAND_PINCH" in v for v in vetoed[-1].veto_reasons)


def test_fix4_signal_cooldown_suppresses_3_bars_allows_bar_i_plus_4() -> None:
    """After CONFIRMED at bar i, bars i+1..i+3 are suppressed and bar i+4 is allowed again."""
    df = _build_uptrend_base(n_bars=68, tf_minutes=15, start_price=1000.0, step=3.5, spread=6.0)
    # High impulse peak (~1350) so confirmed local top leaves > 3R room across all 5 retest bars
    df = _append_bar(df, 15, open_px=1238.0, high_px=1300.0, low_px=1236.0, close_px=1295.0)
    df = _append_bar(df, 15, open_px=1295.0, high_px=1350.0, low_px=1260.0, close_px=1265.0)

    # Append 5 consecutive valid pullback rejection candles (indices 70, 71, 72, 73, 74)
    for _ in range(5):
        feat = compute_timeframe_features(df)
        up = float(feat["band_upper"].iloc[-1])
        lo = float(feat["band_lower"].iloc[-1])
        df = _append_bar(
            df,
            15,
            open_px=up + 1.5,
            high_px=up + 6.5,
            low_px=(up + lo) / 2.0,
            close_px=up + 5.5,
        )

    engine = StrategyEngine(StrategyConfig(signal_cooldown_bars=3))
    confirmed = engine.evaluate_closed_bars(symbol="BTC/USDT:USDT", entry_tf="15m", entry_df=df)
    # Bar 70 confirms, 71/72/73 suppressed by 3-bar cooldown, Bar 74 (70 + 4) confirms!
    assert len(confirmed) == 2
    diff_minutes = (confirmed[1].timestamp_utc - confirmed[0].timestamp_utc).total_seconds() / 60.0
    assert diff_minutes == pytest.approx(4 * 15.0)

    all_eval = engine.evaluate_closed_bars(
        symbol="BTC/USDT:USDT", entry_tf="15m", entry_df=df, include_vetoed=True
    )
    cooldown_vetos = [
        s for s in all_eval if any(v.startswith("SIGNAL_COOLDOWN:") for v in s.veto_reasons)
    ]
    assert len(cooldown_vetos) == 3


def test_fix5_full_countertrend_lock_ladder_across_5m_1h_and_4h() -> None:
    """Verify 5m blocked by clean 1h, and 1h & 4h blocked by clean 1d opposing trend."""
    t0 = datetime(2026, 9, 1, 0, 0, tzinfo=UTC)
    engine = StrategyEngine(StrategyConfig(allow_countertrend=False))

    # --- A) 5m Setup C LONG blocked by clean bearish 1h band ---
    df_15m = _build_uptrend_base(
        n_bars=60, start=t0, tf_minutes=15, start_price=1000.0, step=2.0, spread=25.0
    )
    feat_15m = compute_timeframe_features(df_15m)
    up_15m = float(feat_15m["band_upper"].iloc[-1])
    atr_15m = float(feat_15m["atr_14"].iloc[-1])
    df_15m.loc[len(df_15m) - 1, "high"] = up_15m + 2.5 * atr_15m + 2.0
    df_15m.loc[len(df_15m) - 1, "close"] = up_15m + 2.5 * atr_15m

    df_5m = _build_uptrend_base(
        n_bars=180, start=t0, tf_minutes=5, start_price=1000.0, step=2.0 / 3.0, spread=10.0
    )
    feat_5m = compute_timeframe_features(df_5m)
    up_5m = float(feat_5m["band_upper"].iloc[-1])
    lo_5m = float(feat_5m["band_lower"].iloc[-1])
    df_5m = _append_bar(
        df_5m, 5, open_px=up_5m + 1.0, high_px=up_5m + 4.0, low_px=(up_5m + lo_5m) / 2.0, close_px=up_5m + 3.0
    )

    htf_1h_bear = _build_uptrend_base(
        n_bars=60, start=t0 - timedelta(hours=45), tf_minutes=60, start_price=2500.0, step=-6.0, spread=8.0
    )
    veto_5m = engine.evaluate_closed_bars(
        symbol="BTC/USDT:USDT",
        entry_tf="5m",
        entry_df=df_5m,
        htf_dfs={"15m": df_15m, "1h": htf_1h_bear},
        include_vetoed=True,
    )
    assert veto_5m[-1].state is SignalState.INVALIDATED
    assert any("COUNTERTREND_LOCK: 5m LONG opposes clean 1h" in v for v in veto_5m[-1].veto_reasons)

    # --- B) 1h & 4h Setup A LONG blocked by clean bearish 1d band ---
    htf_1d_bear = _build_uptrend_base(
        n_bars=60, start=t0 - timedelta(days=55), tf_minutes=1440, start_price=5000.0, step=-25.0, spread=30.0
    )
    for tf_name, tf_min in (("1h", 60), ("4h", 240)):
        ltf_start = t0 - timedelta(minutes=tf_min * 69)
        df_ltf = _build_uptrend_base(
            n_bars=70, start=ltf_start, tf_minutes=tf_min, start_price=1000.0, step=4.0, spread=7.0
        )
        f_ltf = compute_timeframe_features(df_ltf)
        u_ltf = float(f_ltf["band_upper"].iloc[-1])
        l_ltf = float(f_ltf["band_lower"].iloc[-1])
        df_ltf = _append_bar(
            df_ltf, tf_min, open_px=u_ltf + 1.0, high_px=u_ltf + 4.0, low_px=(u_ltf + l_ltf) / 2.0, close_px=u_ltf + 3.0
        )
        veto_htf = engine.evaluate_closed_bars(
            symbol="BTC/USDT:USDT",
            entry_tf=tf_name,
            entry_df=df_ltf,
            htf_dfs={"1d": htf_1d_bear},
            include_vetoed=True,
        )
        assert veto_htf[-1].state is SignalState.INVALIDATED
        assert any(
            f"COUNTERTREND_LOCK: {tf_name} LONG opposes clean 1d" in v
            for v in veto_htf[-1].veto_reasons
        )

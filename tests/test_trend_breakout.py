"""Unit tests for Track 1A (``trend_breakout_v1``) causal breakout engine & walk-forward."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from src.config import BacktestConfig, RiskConfig
from src.strategy.schemas import Direction
from src.strategy.trend_breakout import (
    STRATEGY_ID,
    TrendBreakoutExitReason,
    TrendBreakoutOrderOutcome,
    TrendBreakoutParams,
    TrendBreakoutStream,
    build_walkforward_folds,
    compute_funding_stress_metrics,
    compute_trend_breakout_features,
    generate_trend_breakout_signals,
    prepare_trend_breakout_stream,
    run_rolling_walkforward,
    select_best_train_params,
    simulate_trend_breakout_portfolio,
)


def _make_ohlcv(
    opens: list[float] | np.ndarray,
    highs: list[float] | np.ndarray,
    lows: list[float] | np.ndarray,
    closes: list[float] | np.ndarray,
    *,
    start: datetime = datetime(2024, 1, 1, 0, 0, tzinfo=UTC),
    step: timedelta = timedelta(hours=4),
    is_closed: bool = True,
) -> pd.DataFrame:
    n = len(closes)
    ts = [start + i * step for i in range(n)]
    close_ts = [t + step for t in ts]
    return pd.DataFrame(
        {
            "timestamp": pd.Series(ts, dtype="datetime64[ns, UTC]"),
            "close_time": pd.Series(close_ts, dtype="datetime64[ns, UTC]"),
            "open": np.asarray(opens, dtype=np.float64),
            "high": np.asarray(highs, dtype=np.float64),
            "low": np.asarray(lows, dtype=np.float64),
            "close": np.asarray(closes, dtype=np.float64),
            "volume": np.full(n, 1_000.0, dtype=np.float64),
            "is_closed": np.full(n, is_closed, dtype=bool),
        }
    )


def _make_synthetic_walk(
    n_bars: int,
    *,
    start: datetime,
    step: timedelta,
    seed: int = 42,
    base_price: float = 100.0,
    drift_pattern: list[tuple[int, float]] | None = None,
) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    opens = np.empty(n_bars, dtype=np.float64)
    highs = np.empty(n_bars, dtype=np.float64)
    lows = np.empty(n_bars, dtype=np.float64)
    closes = np.empty(n_bars, dtype=np.float64)

    price = base_price
    for i in range(n_bars):
        drift = 0.001
        if drift_pattern is not None:
            for threshold, val in drift_pattern:
                if i >= threshold:
                    drift = val
        ret = drift + rng.normal(0.0, 0.015)
        o = price
        c = max(1.0, o * (1.0 + ret))
        wick_up = abs(rng.normal(0.0, 0.008)) * max(o, c)
        wick_dn = abs(rng.normal(0.0, 0.008)) * min(o, c)
        h = max(o, c) + wick_up
        lo = max(0.5, min(o, c) - wick_dn)
        opens[i] = o
        highs[i] = h
        lows[i] = lo
        closes[i] = c
        price = c

    return _make_ohlcv(opens, highs, lows, closes, start=start, step=step)


def _make_flat_with_events(
    n_bars: int,
    *,
    base: float = 100.0,
    half_range: float = 1.0,
    start: datetime = datetime(2024, 1, 1, tzinfo=UTC),
    step: timedelta = timedelta(days=1),
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, datetime, timedelta]:
    o = np.full(n_bars, base, dtype=np.float64)
    h = np.full(n_bars, base + half_range, dtype=np.float64)
    lo = np.full(n_bars, base - half_range, dtype=np.float64)
    c = np.full(n_bars, base, dtype=np.float64)
    return o, h, lo, c, start, step


def _make_direct_stream(
    *,
    symbol: str = "BTC/USDT:USDT",
    entry_tf: str = "4h",
    df: pd.DataFrame,
    atr_14: np.ndarray,
    macro_regime: np.ndarray,
    funding_df: pd.DataFrame | None = None,
    macro_ema_period: int = 200,
) -> TrendBreakoutStream:
    from src.backtest.simulator import FundingSchedule

    open_ns = df["timestamp"].dt.tz_convert("UTC").dt.as_unit("ns").to_numpy(dtype=np.int64)
    close_ns = df["close_time"].dt.tz_convert("UTC").dt.as_unit("ns").to_numpy(dtype=np.int64)
    return TrendBreakoutStream(
        symbol=symbol,
        entry_tf=entry_tf,
        macro_ema_period=macro_ema_period,
        open_ns=open_ns,
        close_ns=close_ns,
        opens=df["open"].to_numpy(dtype=np.float64, copy=True),
        highs=df["high"].to_numpy(dtype=np.float64, copy=True),
        lows=df["low"].to_numpy(dtype=np.float64, copy=True),
        closes=df["close"].to_numpy(dtype=np.float64, copy=True),
        atr_14=np.asarray(atr_14, dtype=np.float64),
        macro_regime=np.asarray(macro_regime, dtype=np.int8),
        funding=FundingSchedule.from_dataframe(funding_df),
    )


def test_zero_lookahead_future_bar_mutation_4h_with_1d_macro() -> None:
    """Mutating future 4h bars and the in-progress 1d bar must NOT alter any output <= cutoff."""
    df_1d = _make_synthetic_walk(
        340,
        start=datetime(2023, 1, 1, tzinfo=UTC),
        step=timedelta(days=1),
        seed=7,
        drift_pattern=[(0, 0.002), (180, 0.004), (250, -0.005)],
    )
    df_4h = _make_synthetic_walk(
        720,  # 120 days starting 2023-08-01 (after 200d 1d EMA warmup!)
        start=datetime(2023, 8, 1, tzinfo=UTC),
        step=timedelta(hours=4),
        seed=19,
        drift_pattern=[(0, 0.0015), (250, -0.002), (500, 0.003)],
    )

    # Pick cutoff strictly mid-day (12:00 UTC) so the ongoing 1d bar closing at next 00:00 UTC
    # is NOT yet closed at `cutoff_utc`.
    cutoff_utc = datetime(2023, 10, 15, 12, 0, tzinfo=UTC)
    params = TrendBreakoutParams(
        entry_lookback=20,
        atr_sl_mult=2.5,
        macro_ema_period=200,
        exit_mode="chandelier",
    )

    mut_4h = df_4h.copy()
    mask_4h_future = mut_4h["close_time"] > cutoff_utc
    assert mask_4h_future.any()
    mut_4h.loc[mask_4h_future, ["open", "high", "low", "close"]] *= 10.0
    mut_4h.loc[mask_4h_future, "high"] += 500.0
    mut_4h.loc[mask_4h_future, "low"] *= 0.1

    mut_1d = df_1d.copy()
    mask_1d_future = mut_1d["close_time"] > cutoff_utc
    assert mask_1d_future.any()
    # Includes the in-progress 2023-10-15 daily bar (closes 2023-10-16 00:00 UTC > cutoff_utc)!
    mut_1d.loc[mask_1d_future, ["open", "high", "low", "close"]] *= 0.05

    feat_orig = compute_trend_breakout_features(df_4h, entry_tf="4h", params=params, macro_df=df_1d)
    feat_mut = compute_trend_breakout_features(
        mut_4h, entry_tf="4h", params=params, macro_df=mut_1d
    )

    past_mask = feat_orig["close_time_utc"] <= cutoff_utc
    assert past_mask.sum() > 200
    for col in (
        "atr_14",
        "donchian_high",
        "donchian_low",
        "exit_donchian_low",
        "exit_donchian_high",
        "macro_close",
        "macro_ema",
        "macro_regime",
    ):
        a = feat_orig.loc[past_mask, col].to_numpy()
        b = feat_mut.loc[past_mask, col].to_numpy()
        assert np.array_equal(a, b, equal_nan=True), f"Look-ahead leak in feature '{col}'!"

    sig_orig = [
        s
        for s in generate_trend_breakout_signals(
            symbol="BTC/USDT:USDT", entry_tf="4h", entry_df=df_4h, params=params, macro_df=df_1d
        )
        if s.timestamp_utc <= cutoff_utc
    ]
    sig_mut = [
        s
        for s in generate_trend_breakout_signals(
            symbol="BTC/USDT:USDT", entry_tf="4h", entry_df=mut_4h, params=params, macro_df=mut_1d
        )
        if s.timestamp_utc <= cutoff_utc
    ]
    assert len(sig_orig) > 0
    assert sig_orig == sig_mut

    st_orig = prepare_trend_breakout_stream(
        symbol="BTC/USDT:USDT", entry_tf="4h", entry_df=df_4h, macro_df=df_1d
    )
    st_mut = prepare_trend_breakout_stream(
        symbol="BTC/USDT:USDT", entry_tf="4h", entry_df=mut_4h, macro_df=mut_1d
    )
    res_orig = simulate_trend_breakout_portfolio([st_orig], params=params)
    res_mut = simulate_trend_breakout_portfolio([st_mut], params=params)

    closed_orig = [t for t in res_orig.trades if t.exit_time_utc <= cutoff_utc]
    closed_mut = [t for t in res_mut.trades if t.exit_time_utc <= cutoff_utc]
    assert closed_orig == closed_mut


def test_donchian_excludes_current_bar_warmup_and_closed_candle_guard() -> None:
    """Donchian uses strictly [i - N .. i - 1], blocks NaN warmup, and rejects unclosed bars."""
    o, h, lo, c, start, step = _make_flat_with_events(40, base=100.0, half_range=1.0)
    # Place a spike on bar 15: donchian_high[15] MUST still be 101.0 (excludes bar 15!).
    h[15] = 150.0
    c[15] = 140.0
    lo[25] = 50.0
    c[25] = 55.0
    df = _make_ohlcv(o, h, lo, c, start=start, step=step)

    params = TrendBreakoutParams(entry_lookback=10, atr_sl_mult=2.0, macro_ema_period=20)
    feat = compute_trend_breakout_features(df, entry_tf="1d", params=params)

    assert feat["donchian_high"].iloc[:10].isna().all()
    assert feat["donchian_low"].iloc[:10].isna().all()
    assert feat["donchian_high"].iloc[15] == pytest.approx(101.0)
    assert feat["donchian_high"].iloc[16] == pytest.approx(150.0)
    assert feat["donchian_low"].iloc[25] == pytest.approx(99.0)
    assert feat["donchian_low"].iloc[26] == pytest.approx(50.0)

    # Bar 15 broke out, but macro_ema (period=20) is NaN until bar index 19 -> MUST NOT fire!
    sigs = generate_trend_breakout_signals(
        symbol="ETH/USDT:USDT", entry_tf="1d", entry_df=df, params=params
    )
    assert all(s.bar_idx >= 19 for s in sigs)
    assert all(s.strategy_id == STRATEGY_ID for s in sigs)

    # Unclosed candle rejection on entry_df and macro_df.
    bad_df = df.copy()
    bad_df.loc[len(bad_df) - 1, "is_closed"] = False
    with pytest.raises(ValueError, match="Closed-candle invariant"):
        compute_trend_breakout_features(bad_df, entry_tf="1d", params=params)

    good_4h = _make_ohlcv(
        [100.0] * 6, [101.0] * 6, [99.0] * 6, [100.0] * 6, start=start, step=timedelta(hours=4)
    )
    with pytest.raises(ValueError, match="Closed-candle invariant"):
        compute_trend_breakout_features(good_4h, entry_tf="4h", params=params, macro_df=bad_df)


def test_next_bar_open_fill_gap_past_sl_and_no_next_bar() -> None:
    """Signal on bar i fills strictly at open[i+1], skips gap-past-SL and final-bar signals."""
    o, h, lo, c, start, step = _make_flat_with_events(16, base=100.0, half_range=1.0)
    # Bar 6 closes at 105 > donchian_high(5)=101 -> LONG signal, initial_sl = 105 - 2*2 = 101.
    c[6] = 105.0
    h[6] = 106.0
    # Bar 7 opens at 107 (distinct from close[6]=105!), survives cleanly.
    o[7] = 107.0
    h[7] = 108.0
    lo[7] = 106.0
    c[7] = 107.5
    # Bar 8 hits initial/trailing stop clearly.
    o[8] = 106.0
    h[8] = 106.5
    lo[8] = 95.0
    c[8] = 96.0
    # Final bar 15 breaks out again -> SKIPPED_NO_NEXT_BAR.
    o[15] = 110.0
    h[15] = 121.0
    lo[15] = 110.0
    c[15] = 120.0

    df = _make_ohlcv(o, h, lo, c, start=start, step=step)
    stream = _make_direct_stream(
        entry_tf="1d",
        df=df,
        atr_14=np.full(16, 2.0),
        macro_regime=np.ones(16, dtype=np.int8),
    )
    params = TrendBreakoutParams(entry_lookback=5, atr_sl_mult=2.0, exit_mode="chandelier")
    bt_cfg = BacktestConfig(initial_equity_usd=10_000.0, taker_fee_pct=0.0005, slippage_pct=0.0002)
    res = simulate_trend_breakout_portfolio([stream], params=params, backtest_config=bt_cfg)

    assert len(res.trades) == 1
    tr = res.trades[0]
    assert tr.signal_bar_idx == 6
    assert tr.entry_bar_idx == 7
    assert tr.signal_close_price == pytest.approx(105.0)
    assert tr.raw_entry_price == pytest.approx(107.0)
    assert tr.entry_fill_price == pytest.approx(107.0 * 1.0002)
    assert tr.initial_sl_price == pytest.approx(101.0)
    assert any(
        r.outcome is TrendBreakoutOrderOutcome.SKIPPED_NO_NEXT_BAR for r in res.order_records
    )

    # Gap-past-SL check: open[7] == 100.0 <= initial_sl (101.0) -> SKIPPED_GAP_PAST_SL.
    o_gap = o.copy()
    h_gap = h.copy()
    lo_gap = lo.copy()
    c_gap = c.copy()
    o_gap[7], h_gap[7], lo_gap[7], c_gap[7] = 100.0, 101.0, 99.0, 100.2
    df_gap = _make_ohlcv(o_gap, h_gap, lo_gap, c_gap, start=start, step=step)
    st_gap = _make_direct_stream(
        entry_tf="1d",
        df=df_gap,
        atr_14=np.full(16, 2.0),
        macro_regime=np.ones(16, dtype=np.int8),
    )
    res_gap = simulate_trend_breakout_portfolio([st_gap], params=params, backtest_config=bt_cfg)
    assert len(res_gap.trades) == 0
    assert any(
        r.outcome is TrendBreakoutOrderOutcome.SKIPPED_GAP_PAST_SL for r in res_gap.order_records
    )


def test_fill_bar_uses_only_initial_sl_no_same_bar_trail() -> None:
    """On fill bar j, only initial_sl applies; intraday spike does not tighten stop until j+1."""
    # Scenario A: spikes to 130 (candidate trail = 130 - 4 = 126), dips to 102 (> initial_sl=101).
    # Must SURVIVE fill bar j=7, and then gap-exit on bar j+1=8 at open[8]=103 (< 126).
    o, h, lo, c, start, step = _make_flat_with_events(10, base=100.0, half_range=1.0)
    c[6] = 105.0
    h[6] = 105.0
    o[7] = 105.0
    h[7] = 130.0
    lo[7] = 102.0
    c[7] = 103.0
    o[8] = 103.0
    h[8] = 104.0
    lo[8] = 102.0
    c[8] = 103.0

    df = _make_ohlcv(o, h, lo, c, start=start, step=step)
    st = _make_direct_stream(
        entry_tf="1d", df=df, atr_14=np.full(10, 2.0), macro_regime=np.ones(10, dtype=np.int8)
    )
    params = TrendBreakoutParams(entry_lookback=5, atr_sl_mult=2.0, exit_mode="chandelier")
    res = simulate_trend_breakout_portfolio([st], params=params)

    assert len(res.trades) == 1
    tr = res.trades[0]
    assert tr.entry_bar_idx == 7
    assert tr.exit_bar_idx == 8
    assert tr.exit_reason is TrendBreakoutExitReason.TRAILING_SL
    assert tr.final_stop_price == pytest.approx(126.0)
    # Gap-aware fill: open[8]=103 < active_stop=126 -> exits at 103 (never phantom 126!).
    assert tr.raw_exit_price == pytest.approx(103.0)

    # Scenario B: on fill bar j=7, spikes to 130 AND drops to 100 <= initial_sl=101 -> INITIAL_SL!
    lo_b = lo.copy()
    lo_b[7] = 100.0
    df_b = _make_ohlcv(o, h, lo_b, c, start=start, step=step)
    st_b = _make_direct_stream(
        entry_tf="1d", df=df_b, atr_14=np.full(10, 2.0), macro_regime=np.ones(10, dtype=np.int8)
    )
    res_b = simulate_trend_breakout_portfolio([st_b], params=params)
    assert len(res_b.trades) == 1
    assert res_b.trades[0].exit_bar_idx == 7
    assert res_b.trades[0].exit_reason is TrendBreakoutExitReason.INITIAL_SL
    assert res_b.trades[0].raw_exit_price == pytest.approx(101.0)


def test_chandelier_monotonic_ratchet_and_pessimistic_intrabar_long_and_short() -> None:
    """Stop never widens when ATR expands; stop check precedes high/low extreme update."""
    # LONG test:
    # bar 6: close=105 -> LONG, atr=2, k=2 -> initial_sl=101.
    # bar 7 (fill): open=105, high=110, low=104 -> survives; new stop = 110 - 4 = 106.
    # bar 8: atr jumps to 10 (candidate = 111 - 20 = 91 < 106!) -> MUST stay frozen at 106.
    # bar 9: high spikes to 140 AND low drops to 105 <= 106 -> MUST stop at 106 (not tightened!).
    o, h, lo, c, start, step = _make_flat_with_events(12, base=100.0, half_range=1.0)
    atr = np.full(12, 2.0)
    c[6] = 105.0
    h[6] = 105.0
    o[7], h[7], lo[7], c[7] = 105.0, 110.0, 104.0, 109.0
    o[8], h[8], lo[8], c[8] = 109.0, 111.0, 107.0, 110.0
    atr[8] = 10.0
    o[9], h[9], lo[9], c[9] = 110.0, 140.0, 105.0, 106.5

    st_long = _make_direct_stream(
        entry_tf="1d",
        df=_make_ohlcv(o, h, lo, c, start=start, step=step),
        atr_14=atr,
        macro_regime=np.ones(12, dtype=np.int8),
    )
    params = TrendBreakoutParams(entry_lookback=5, atr_sl_mult=2.0, exit_mode="chandelier")
    res_l = simulate_trend_breakout_portfolio([st_long], params=params)
    assert len(res_l.trades) == 1
    tl = res_l.trades[0]
    assert tl.exit_bar_idx == 9
    assert tl.final_stop_price == pytest.approx(106.0)
    assert tl.raw_exit_price == pytest.approx(106.0)
    assert tl.exit_reason is TrendBreakoutExitReason.TRAILING_SL

    # SHORT symmetric test + adverse gap-up fill:
    # bar 6: close=95 -> SHORT, atr=2, k=2 -> initial_sl=99.
    # bar 7 (fill): open=95, low=90, high=96 -> survives; new stop = 90 + 4 = 94.
    # bar 8: atr jumps to 10 (candidate = 89 + 20 = 109 > 94!) -> MUST stay frozen at 94.
    # bar 9: gaps UP to open=96 (> 94), drops to low=70 -> MUST stop at open=96 (gap-aware!).
    os_, hs, ls, cs, start, step = _make_flat_with_events(12, base=100.0, half_range=1.0)
    atr_s = np.full(12, 2.0)
    cs[6] = 95.0
    ls[6] = 95.0
    os_[7], hs[7], ls[7], cs[7] = 95.0, 96.0, 90.0, 91.0
    os_[8], hs[8], ls[8], cs[8] = 91.0, 93.0, 89.0, 90.0
    atr_s[8] = 10.0
    os_[9], hs[9], ls[9], cs[9] = 96.0, 97.0, 70.0, 72.0

    st_short = _make_direct_stream(
        entry_tf="1d",
        df=_make_ohlcv(os_, hs, ls, cs, start=start, step=step),
        atr_14=atr_s,
        macro_regime=np.full(12, -1, dtype=np.int8),
    )
    res_s = simulate_trend_breakout_portfolio([st_short], params=params)
    assert len(res_s.trades) == 1
    ts = res_s.trades[0]
    assert ts.direction is Direction.SHORT
    assert ts.exit_bar_idx == 9
    assert ts.final_stop_price == pytest.approx(94.0)
    assert ts.raw_exit_price == pytest.approx(96.0)
    assert ts.exit_reason is TrendBreakoutExitReason.TRAILING_SL


def test_donchian_half_trailing_stop_long_and_short() -> None:
    """Donchian exit channel uses M = max(5, N // 2), freezes at close[b-1], and never widens."""
    assert TrendBreakoutParams(entry_lookback=6, atr_sl_mult=2.0).exit_lookback == 5
    assert TrendBreakoutParams(entry_lookback=12, atr_sl_mult=2.0).exit_lookback == 6

    # LONG with N=10 -> M=5. Initial wide SL so exit channel takes over cleanly.
    o, h, lo, c, start, step = _make_flat_with_events(22, base=100.0, half_range=1.0)
    # Breakout on bar 10: close=110, atr=5, k=3 -> initial_sl = 95.
    c[10] = 110.0
    h[10] = 111.0
    lo[10] = 108.0
    # Bars 11..15 rally higher so min(low[11..15]) = 109.0!
    for idx, lv in ((11, 109.0), (12, 112.0), (13, 114.0), (14, 115.0), (15, 116.0)):
        o[idx] = lv + 1.0
        lo[idx] = lv
        h[idx] = lv + 4.0
        c[idx] = lv + 3.0
    # After close[15]: exit_low[15] = min(109, 112, 114, 115, 116) = 109.0.
    # Bar 16 pulls back to low=110 (> 109, survives!); exit_low[16] = min(112,114,115,116,110) = 110.
    o[16], h[16], lo[16], c[16] = 118.0, 119.0, 110.0, 112.0
    # Bar 17 drops through 110.0 -> exits strictly at 110.0 (DONCHIAN_EXIT)!
    o[17], h[17], lo[17], c[17] = 112.0, 120.0, 108.0, 111.0

    params = TrendBreakoutParams(entry_lookback=10, atr_sl_mult=3.0, exit_mode="donchian_half")
    st = _make_direct_stream(
        entry_tf="1d",
        df=_make_ohlcv(o, h, lo, c, start=start, step=step),
        atr_14=np.full(22, 5.0),
        macro_regime=np.ones(22, dtype=np.int8),
    )
    res = simulate_trend_breakout_portfolio([st], params=params)
    assert len(res.trades) == 1
    tr = res.trades[0]
    assert tr.exit_bar_idx == 17
    assert tr.final_stop_price == pytest.approx(110.0)
    assert tr.raw_exit_price == pytest.approx(110.0)
    assert tr.exit_reason is TrendBreakoutExitReason.DONCHIAN_EXIT

    # SHORT with N=10 -> M=5.
    os_, hs, ls, cs, start, step = _make_flat_with_events(22, base=100.0, half_range=1.0)
    cs[10], hs[10], ls[10] = 90.0, 92.0, 89.0
    for idx, hv in ((11, 91.0), (12, 88.0), (13, 86.0), (14, 85.0), (15, 84.0)):
        os_[idx] = hv - 1.0
        hs[idx] = hv
        ls[idx] = hv - 4.0
        cs[idx] = hv - 3.0
    # exit_high[15] = 91; bar 16 bounces to 90 (< 91, survives!) -> exit_high[16] = 90.
    os_[16], hs[16], ls[16], cs[16] = 82.0, 90.0, 81.0, 88.0
    # bar 17 hits high=92 >= 90 -> exits at 90.0 (DONCHIAN_EXIT).
    os_[17], hs[17], ls[17], cs[17] = 88.0, 92.0, 80.0, 85.0

    st_s = _make_direct_stream(
        entry_tf="1d",
        df=_make_ohlcv(os_, hs, ls, cs, start=start, step=step),
        atr_14=np.full(22, 5.0),
        macro_regime=np.full(22, -1, dtype=np.int8),
    )
    res_s = simulate_trend_breakout_portfolio([st_s], params=params)
    assert len(res_s.trades) == 1
    ts = res_s.trades[0]
    assert ts.exit_bar_idx == 17
    assert ts.final_stop_price == pytest.approx(90.0)
    assert ts.raw_exit_price == pytest.approx(90.0)
    assert ts.exit_reason is TrendBreakoutExitReason.DONCHIAN_EXIT


def test_exact_accounting_leverage_cap_funding_and_stress_test() -> None:
    """Verify exact PnL identity, 10x leverage cap, funding sign, and stress-test formula."""
    # Entry on 2024-01-02 00:00 UTC (bar 6, 4h bars -> 6 bars = 24h), exit 2024-01-03 00:00 UTC.
    # Tight SL ~0.6% -> triggers 10x max_leverage cap (1% / (0.6% + 0.12%) = 1.38x? Wait:
    # 0.01 / 0.0072 = 1.39x; use risk_per_trade_pct=0.08 to verify 10x leverage cap cleanly!).
    start = datetime(2024, 1, 1, 0, 0, tzinfo=UTC)
    step = timedelta(hours=4)
    n = 15
    o, h, lo, c, start, step = _make_flat_with_events(n, base=100.0, half_range=0.2, start=start, step=step)
    # Signal at bar 5 (close_time = 2024-01-02 00:00 UTC); fill at bar 6 (open_time = 2024-01-02 00:00 UTC).
    c[5] = 101.0
    h[5] = 101.1
    # initial_sl = 101.0 - 2.0 * 0.4 = 100.2 (dist ~0.79% >= 0.50% floor).
    for b in range(6, 12):
        o[b], h[b], lo[b], c[b] = 101.0, 101.5, 100.9, 101.2
    # Bar 12 closes 2024-01-03 04:00 UTC, exits on stop.
    o[12], h[12], lo[12], c[12] = 101.2, 101.3, 99.0, 99.5

    # Expected 8h funding timestamps in (2024-01-02 00:00, 2024-01-03 04:00]:
    # 2024-01-02 08:00, 2024-01-02 16:00, 2024-01-03 00:00 -> 3 events!
    # Supply ONLY 1 matched record (+0.001) so 2 events are missing (booked at 0.0 honestly!).
    funding_df = pd.DataFrame(
        {
            "timestamp": pd.Series(
                [datetime(2024, 1, 2, 8, 0, tzinfo=UTC)], dtype="datetime64[ns, UTC]"
            ),
            "symbol": pd.Series(["BTC/USDT:USDT"], dtype="string"),
            "funding_rate": pd.Series([0.001], dtype="float64"),
        }
    )

    df = _make_ohlcv(o, h, lo, c, start=start, step=step)
    st_long = _make_direct_stream(
        df=df,
        atr_14=np.full(n, 0.4),
        macro_regime=np.ones(n, dtype=np.int8),
        funding_df=funding_df,
    )
    bt_cfg = BacktestConfig(initial_equity_usd=10_000.0, taker_fee_pct=0.0005, slippage_pct=0.0002)
    rsk_cfg = RiskConfig(risk_per_trade_pct=0.095, max_leverage=10.0)
    params = TrendBreakoutParams(entry_lookback=5, atr_sl_mult=2.0, exit_mode="chandelier")

    res_l = simulate_trend_breakout_portfolio(
        [st_long], params=params, backtest_config=bt_cfg, risk_config=rsk_cfg
    )
    assert len(res_l.trades) == 1
    tl = res_l.trades[0]
    assert tl.leverage_capped is True
    assert tl.effective_leverage == pytest.approx(10.0)
    assert tl.entry_notional_usd == pytest.approx(100_000.0)

    # Funding check: 1 matched (+0.001 => LONG pays -$100), 2 missing (booked at $0.0!).
    assert tl.funding_events_expected == 3
    assert tl.funding_events_matched == 1
    assert tl.funding_events_missing == 2
    assert tl.funding_pnl_usd == pytest.approx(-100.0)

    # Exact accounting identity.
    reconstructed = tl.gross_pnl_usd - tl.slippage_usd - tl.fees_usd + tl.funding_pnl_usd
    assert abs(tl.net_pnl_usd - reconstructed) <= 1e-9
    expected_gross = tl.entry_qty * (tl.raw_exit_price - tl.raw_entry_price)
    assert tl.gross_pnl_usd == pytest.approx(expected_gross)

    # Stress-test check: LONG deducts 2 missing * 0.0001 * $100,000 = -$20.0 extra; trade unchanged!
    orig_net = tl.net_pnl_usd
    stress_l = compute_funding_stress_metrics(
        label="stress_long",
        trades=res_l.trades,
        initial_equity_usd=10_000.0,
        start_utc=res_l.start_utc,
        end_utc=res_l.end_utc,
    )
    assert tl.net_pnl_usd == orig_net  # zero mutation
    assert stress_l.extra_stress_funding_usd == pytest.approx(-20.0)
    assert stress_l.net_pnl_usd == pytest.approx(orig_net - 20.0)

    # Mirror SHORT trade: receives +$100 on matched +0.001, stress deducts $0.0 on missing events!
    os_, hs, ls, cs, start, step = _make_flat_with_events(
        n, base=100.0, half_range=0.2, start=start, step=step
    )
    cs[5], ls[5] = 99.0, 98.9
    for b in range(6, 12):
        os_[b], hs[b], ls[b], cs[b] = 99.0, 99.1, 98.5, 98.8
    os_[12], hs[12], ls[12], cs[12] = 98.8, 101.0, 98.7, 100.5
    st_short = _make_direct_stream(
        df=_make_ohlcv(os_, hs, ls, cs, start=start, step=step),
        atr_14=np.full(n, 0.4),
        macro_regime=np.full(n, -1, dtype=np.int8),
        funding_df=funding_df,
    )
    res_s = simulate_trend_breakout_portfolio(
        [st_short], params=params, backtest_config=bt_cfg, risk_config=rsk_cfg
    )
    assert len(res_s.trades) == 1
    ts = res_s.trades[0]
    assert ts.funding_pnl_usd == pytest.approx(+100.0)
    stress_s = compute_funding_stress_metrics(
        label="stress_short",
        trades=res_s.trades,
        initial_equity_usd=10_000.0,
        start_utc=res_s.start_utc,
        end_utc=res_s.end_utc,
    )
    assert stress_s.extra_stress_funding_usd == pytest.approx(0.0)
    assert stress_s.net_pnl_usd == pytest.approx(ts.net_pnl_usd)


def test_max_concurrent_positions_per_symbol_one_allows_cross_symbol() -> None:
    """Suppresses overlapping entries on same symbol while allowing independent symbols."""
    o, h, lo, c, start, step = _make_flat_with_events(14, base=100.0, half_range=1.0)
    # Bar 6 breaks out -> enters bar 7. Bars 8 and 9 break out higher while still open!
    c[6], h[6] = 105.0, 105.0
    o[7], h[7], lo[7], c[7] = 105.0, 108.0, 104.5, 107.0
    o[8], h[8], lo[8], c[8] = 107.0, 112.0, 106.5, 111.0
    o[9], h[9], lo[9], c[9] = 111.0, 116.0, 110.5, 115.0
    for b in range(10, 14):
        o[b], h[b], lo[b], c[b] = 115.0, 116.0, 114.5, 115.5

    df = _make_ohlcv(o, h, lo, c, start=start, step=step)
    btc = _make_direct_stream(
        symbol="BTC/USDT:USDT",
        entry_tf="1d",
        df=df,
        atr_14=np.full(14, 2.0),
        macro_regime=np.ones(14, dtype=np.int8),
    )
    eth = _make_direct_stream(
        symbol="ETH/USDT:USDT",
        entry_tf="1d",
        df=df,
        atr_14=np.full(14, 2.0),
        macro_regime=np.ones(14, dtype=np.int8),
    )
    params = TrendBreakoutParams(entry_lookback=5, atr_sl_mult=2.0)
    res = simulate_trend_breakout_portfolio([btc, eth], params=params)

    # Exactly 1 trade per symbol (closed at END_OF_DATA), both held concurrently.
    assert len(res.trades) == 2
    assert {t.symbol for t in res.trades} == {"BTC/USDT:USDT", "ETH/USDT:USDT"}
    assert res.max_concurrent_open_positions == 2
    assert all(t.exit_reason is TrendBreakoutExitReason.END_OF_DATA for t in res.trades)
    skipped_conc = [
        r for r in res.order_records if r.outcome is TrendBreakoutOrderOutcome.SKIPPED_CONCURRENT
    ]
    assert len(skipped_conc) >= 2


def test_walkforward_train_selection_zero_leakage_from_test_window() -> None:
    """Mutating all bars inside the blind test window must NOT affect train selection."""
    start = datetime(2022, 6, 1, tzinfo=UTC)
    n_days = 850  # ~2.3 years of daily bars (plenty for EMA-200 warmup + 12m train + 3m tests)
    symbols = ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"]
    dfs_orig = {
        sym: _make_synthetic_walk(
            n_days,
            start=start,
            step=timedelta(days=1),
            seed=100 + idx,
            drift_pattern=[(0, 0.002), (350, -0.0025), (520, 0.0035)],
        )
        for idx, sym in enumerate(symbols)
    }

    streams_orig = [
        prepare_trend_breakout_stream(symbol=s, entry_tf="1d", entry_df=dfs_orig[s])
        for s in symbols
    ]
    grid = [
        TrendBreakoutParams(entry_lookback=n, atr_sl_mult=k, macro_ema_period=200)
        for n in (20, 40)
        for k in (2.0, 3.0)
    ]
    folds = build_walkforward_folds(streams_orig, max_entry_lookback=40)
    assert len(folds) >= 2
    fold0 = folds[0]

    # Severely mutate every bar opening at or after fold0.train_end_utc (blind test window).
    dfs_mut = {}
    for sym, df in dfs_orig.items():
        m = df.copy()
        mask = m["timestamp"] >= fold0.train_end_utc
        assert mask.any()
        m.loc[mask, ["open", "high", "low", "close"]] *= 25.0
        dfs_mut[sym] = m

    streams_mut = [
        prepare_trend_breakout_stream(symbol=s, entry_tf="1d", entry_df=dfs_mut[s])
        for s in symbols
    ]

    dec_orig = select_best_train_params(
        streams_orig, fold=fold0, param_grid=grid, min_train_trades=3
    )
    dec_mut = select_best_train_params(
        streams_mut, fold=fold0, param_grid=grid, min_train_trades=3
    )

    assert dec_orig.selected_params == dec_mut.selected_params
    assert dec_orig.fallback_used == dec_mut.fallback_used
    for (p1, m1), (p2, m2) in zip(dec_orig.grid_results, dec_mut.grid_results, strict=True):
        assert p1 == p2
        assert m1.trades == m2.trades
        assert m1.sharpe_ratio == pytest.approx(m2.sharpe_ratio, abs=1e-12)
        assert m1.net_pnl_usd == pytest.approx(m2.net_pnl_usd, abs=1e-12)

    # End-to-end rolling walk-forward sanity check.
    report = run_rolling_walkforward(
        streams_orig,
        entry_tf="1d",
        exit_mode="chandelier",
        param_grid=grid,
        min_train_trades=3,
    )
    assert len(report.folds) == len(folds)
    for t in report.wf_result.trades:
        assert t.strategy_id == STRATEGY_ID
        assert t.entry_time_utc >= folds[0].test_start_utc
        assert t.fold_idx is not None

    # Concurrent replay zero-rate identity: stress helper at 0.0 matches honest metrics exactly!
    zero_stress = compute_funding_stress_metrics(
        label="zero_stress",
        trades=report.wf_result.trades,
        initial_equity_usd=10_000.0,
        start_utc=report.wf_metrics.start_utc,
        end_utc=report.wf_metrics.end_utc,
        long_missing_rate=0.0,
        short_missing_rate=0.0,
    )
    assert zero_stress.net_pnl_usd == pytest.approx(report.wf_metrics.net_pnl_usd, abs=1e-9)
    assert zero_stress.max_drawdown_pct == pytest.approx(
        report.wf_metrics.max_drawdown_pct, abs=1e-9
    )
    assert zero_stress.sharpe_ratio == pytest.approx(report.wf_metrics.sharpe_ratio, abs=1e-9)
    if any(
        t.direction is Direction.LONG and t.funding_events_missing > 0
        for t in report.wf_result.trades
    ):
        assert report.wf_stress_metrics.extra_stress_funding_usd < 0.0
        assert report.wf_stress_metrics.net_pnl_usd < report.wf_metrics.net_pnl_usd


"""Unit tests for Phase 3 deterministic backtester, funding validation, and swings equivalence."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import numpy as np
import pandas as pd
import pytest

from src.backtest.metrics import (
    compute_chronological_split_time,
    compute_daily_returns_all_calendar_days,
    compute_metrics_from_simulation,
    evaluate_timeframe_is_oos,
)
from src.backtest.schemas import ExecutionVariant, ExitReason, OrderOutcome
from src.backtest.simulator import prepare_stream_input, simulate_portfolio, simulate_stream
from src.config import BacktestConfig, ExchangeOptions, RiskConfig, timeframe_to_ms
from src.data.exchange_client import CCXTExchangeClient
from src.data.storage import (
    funding_parquet_path,
    load_funding_rates,
    upsert_funding_rates,
    validate_funding_dataframe,
)
from src.strategy.schemas import (
    Direction,
    SetupTier,
    SetupType,
    SignalState,
    TradeSignal,
    format_signal_id,
)
from src.structure.mtf import ensure_close_time_utc
from src.structure.swings import (
    SRZone,
    SwingPivot,
    build_causal_sr_zones,
    count_causal_zone_breaches,
    detect_causal_swings,
    filter_unbroken_pivots,
)


def _make_bars(
    start_utc: datetime,
    rows: list[tuple[float, float, float, float, float, float]],
    timeframe: str = "1h",
) -> pd.DataFrame:
    """Build synthetic closed OHLCV DataFrame with explicit band_lower and band_upper columns.

    Each tuple in ``rows`` is ``(open, high, low, close, band_lower, band_upper)``.
    """
    tf_delta = timedelta(milliseconds=timeframe_to_ms(timeframe))
    records = []
    for i, (o, h, lo, c, b_lo, b_up) in enumerate(rows):
        ts = start_utc + i * tf_delta
        records.append(
            {
                "timestamp": ts,
                "close_time": ts + tf_delta,
                "open": float(o),
                "high": float(h),
                "low": float(lo),
                "close": float(c),
                "volume": 100.0,
                "is_closed": True,
                "band_lower": float(b_lo),
                "band_upper": float(b_up),
            }
        )
    df = pd.DataFrame(records)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df["close_time"] = pd.to_datetime(df["close_time"], utc=True)
    df["is_closed"] = df["is_closed"].astype(bool)
    return df


def _make_signal(
    *,
    symbol: str = "BTC/USDT:USDT",
    entry_tf: str = "1h",
    close_time_utc: datetime,
    direction: Direction,
    entry_price: float,
    sl_price: float,
    tp1_price: float,
    tp2_price: float,
    effective_risk_pct: float = 0.01,
    confluence: float = 70.0,
    setup_type: SetupType = SetupType.A_SINGLE,
    tier: SetupTier = SetupTier.STANDARD,
) -> TradeSignal:
    return TradeSignal(
        signal_id=format_signal_id(symbol, entry_tf, direction, close_time_utc),
        timestamp_utc=close_time_utc,
        symbol=symbol,
        entry_tf=entry_tf,
        setup_type=setup_type,
        direction=direction,
        tier=tier,
        state=SignalState.CONFIRMED,
        entry_price=entry_price,
        sl_price=sl_price,
        tp1_price=tp1_price,
        tp2_price=tp2_price,
        net_rr_tp1=1.8,
        net_rr_tp2=3.0,
        effective_risk_pct=effective_risk_pct,
        position_notional_usd=5_000.0,
        wide_band_caution=False,
        htf_confluence_score=confluence,
        veto_reasons=[],
        metadata={},
    )


def _make_funding(entries: list[tuple[datetime, float]], symbol: str = "BTC/USDT:USDT") -> pd.DataFrame:
    df = pd.DataFrame(
        [{"timestamp": ts, "symbol": symbol, "funding_rate": float(r)} for ts, r in entries]
    )
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df["symbol"] = df["symbol"].astype("string")
    df["funding_rate"] = df["funding_rate"].astype("float64")
    return df


# =============================================================================
# 1. Pessimistic Intrabar Conflict Resolution
# =============================================================================


@pytest.mark.parametrize("direction", [Direction.LONG, Direction.SHORT])
def test_pessimistic_intrabar_sl_beats_tp1_variant_a(direction: Direction) -> None:
    """When SL and TP1 both lie within [low, high] on the same bar, SL MUST win."""
    t0 = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    if direction is Direction.LONG:
        rows = [
            (100.0, 102.0, 99.0, 101.0, 98.0, 100.0),   # bar 0: signal closes at 01:00 UTC
            (101.0, 110.0, 94.0, 108.0, 98.0, 100.0),   # bar 1: hits BOTH SL=95 and TP1=106
        ]
        sig = _make_signal(
            close_time_utc=t0 + timedelta(hours=1),
            direction=Direction.LONG,
            entry_price=101.0,
            sl_price=95.0,
            tp1_price=106.0,
            tp2_price=112.0,
        )
    else:
        rows = [
            (100.0, 101.0, 98.0, 99.0, 100.0, 102.0),   # bar 0: signal
            (99.0, 106.0, 90.0, 92.0, 100.0, 102.0),    # bar 1: hits BOTH SL=105 and TP1=94
        ]
        sig = _make_signal(
            close_time_utc=t0 + timedelta(hours=1),
            direction=Direction.SHORT,
            entry_price=99.0,
            sl_price=105.0,
            tp1_price=94.0,
            tp2_price=88.0,
        )

    df = _make_bars(t0, rows, timeframe="1h")
    stream = prepare_stream_input(
        symbol="BTC/USDT:USDT", entry_tf="1h", entry_df=df, signals=[sig], compute_features=False
    )
    res = simulate_stream(stream, variant=ExecutionVariant.CLOSED_CANDLE)

    assert len(res.trades) == 1
    tr = res.trades[0]
    assert tr.exit_reason is ExitReason.SL
    assert tr.tp1_hit is False
    assert tr.entry_bar_idx == 1
    assert tr.exit_bar_idx == 1
    assert tr.net_pnl_usd < 0.0


def test_pessimistic_intrabar_variant_b_limit_and_sl_same_bar_and_no_same_bar_tp1() -> None:
    """Variant B: limit + SL on same bar -> SL wins; limit + TP1 on same bar -> NO same-bar TP1."""
    t0 = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    # Case A: limit (100.0) and SL (95.0) both inside bar 1 [94, 108] -> immediate SL!
    rows_sl = [
        (99.0, 102.0, 98.5, 101.5, 98.0, 100.0),   # bar 0: signal; band_upper[0] = 100.0
        (101.5, 108.0, 94.0, 107.0, 98.0, 100.0),  # bar 1: open > 100, touches 100 AND 95 AND 106
    ]
    sig = _make_signal(
        close_time_utc=t0 + timedelta(hours=1),
        direction=Direction.LONG,
        entry_price=101.5,
        sl_price=95.0,
        tp1_price=106.0,
        tp2_price=112.0,
    )
    s_sl = prepare_stream_input(
        symbol="BTC/USDT:USDT",
        entry_tf="1h",
        entry_df=_make_bars(t0, rows_sl),
        signals=[sig],
        compute_features=False,
    )
    res_sl = simulate_stream(s_sl, variant=ExecutionVariant.CAUSAL_LIMIT)
    assert len(res_sl.trades) == 1
    assert res_sl.trades[0].raw_entry_price == 100.0
    assert res_sl.trades[0].exit_reason is ExitReason.SL
    assert res_sl.trades[0].exit_bar_idx == 1

    # Case B: limit (100.0) and TP1 (106.0) both inside bar 1 [99.5, 108.0] (SL=95 untouched).
    # Without tick data, TP1 MUST NOT fill on bar 1; it fills on bar 2 if hit, or stops out if bar 2 dumps.
    rows_tp = [
        (99.0, 102.0, 98.5, 101.5, 98.0, 100.0),   # bar 0: signal; limit=100
        (101.5, 108.0, 99.5, 100.5, 98.0, 100.0),  # bar 1: spikes to 108, dips to 99.5 -> fill only
        (100.5, 101.0, 94.5, 95.0, 98.0, 100.0),   # bar 2: hits SL=95 -> proves TP1 wasn't claimed on bar 1
    ]
    s_tp = prepare_stream_input(
        symbol="BTC/USDT:USDT",
        entry_tf="1h",
        entry_df=_make_bars(t0, rows_tp),
        signals=[sig],
        compute_features=False,
    )
    res_tp = simulate_stream(s_tp, variant=ExecutionVariant.CAUSAL_LIMIT)
    assert len(res_tp.trades) == 1
    assert res_tp.trades[0].tp1_hit is False
    assert res_tp.trades[0].exit_reason is ExitReason.SL
    assert res_tp.trades[0].exit_bar_idx == 2


# =============================================================================
# 2. Exact Hand-Calculated Fees, Slippage, Gross PnL & Funding (incl. TP1 Halving)
# =============================================================================


def test_exact_hand_calculated_fees_slippage_and_funding_with_tp1_halving() -> None:
    """Verify every dollar component & PnL identity against hand calculation (Long + Short)."""
    # Timeline (4h bars):
    #   bar 0: 04:00 - 08:00 UTC -> signal closes at 08:00 UTC
    #   bar 1: 08:00 - 12:00 UTC -> Variant A opens at 08:00 UTC (open=100.0)
    #   bar 2: 12:00 - 16:00 UTC -> holds through 16:00 UTC (TP1 hits on bar 2, tp1_time=16:00 UTC)
    #   bar 3: 16:00 - 20:00 UTC -> runner holds (50%)
    #   bar 4: 20:00 - 00:00 UTC (next day) -> runner hits TP2 on bar 4, exit_time=00:00 UTC
    # Funding timestamps:
    #   08:00 UTC: rate=+0.0050 -> EXACTLY at entry_time_utc -> MUST BE EXCLUDED (strict `(entry, exit]`)
    #   16:00 UTC: rate=+0.0010 -> <= tp1_time_utc (16:00) -> 100% notional!
    #   00:00 UTC: rate=-0.0020 -> > tp1_time_utc (16:00) and <= exit_time_utc (00:00) -> 50% notional!
    t0 = datetime(2026, 6, 1, 4, 0, tzinfo=UTC)
    bt_cfg = BacktestConfig(
        initial_equity_usd=10_000.0,
        taker_fee_pct=0.0005,
        maker_fee_pct=0.0002,
        slippage_pct=0.0002,
        tp1_partial_pct=0.50,
        breakeven_fee_buffer_pct=0.0012,
    )
    risk_cfg = RiskConfig(
        risk_per_trade_pct=0.01,
        est_round_trip_cost_pct=0.0,  # simplifies hand calculation: sl_pct=0.02 -> notional=$5,000, qty=50
        max_leverage=10.0,
    )
    funding_df = _make_funding(
        [
            (datetime(2026, 6, 1, 8, 0, tzinfo=UTC), 0.0050),   # excluded (== entry_time)
            (datetime(2026, 6, 1, 16, 0, tzinfo=UTC), 0.0010),  # 100% notional
            (datetime(2026, 6, 2, 0, 0, tzinfo=UTC), -0.0020),  # 50% notional (negative rate)
        ]
    )

    # --- LONG ---
    long_rows = [
        (99.0, 100.5, 98.5, 100.0, 97.0, 99.0),   # bar 0 (04:00-08:00)
        (100.0, 102.0, 99.0, 101.0, 97.0, 99.0),  # bar 1 (08:00-12:00) entry @ open=100
        (101.0, 105.0, 100.5, 104.5, 98.0, 99.5), # bar 2 (12:00-16:00) TP1=104 hit (close=16:00)
        (104.5, 106.0, 103.0, 105.5, 99.0, 101.0),# bar 3 (16:00-20:00) hold runner
        (105.5, 109.0, 105.0, 108.5, 100.0, 102.0),# bar 4 (20:00-00:00) TP2=108 hit (close=00:00)
    ]
    long_sig = _make_signal(
        entry_tf="4h",
        close_time_utc=datetime(2026, 6, 1, 8, 0, tzinfo=UTC),
        direction=Direction.LONG,
        entry_price=100.0,
        sl_price=98.0,   # sl_dist_pct = 2% -> notional = $100 / 0.02 = $5,000, qty = 50
        tp1_price=104.0,
        tp2_price=108.0,
    )
    stream_l = prepare_stream_input(
        symbol="BTC/USDT:USDT",
        entry_tf="4h",
        entry_df=_make_bars(t0, long_rows, "4h"),
        funding_df=funding_df,
        signals=[long_sig],
        compute_features=False,
    )
    res_l = simulate_stream(
        stream_l,
        variant=ExecutionVariant.CLOSED_CANDLE,
        backtest_config=bt_cfg,
        risk_config=risk_cfg,
    )
    tr_l = res_l.trades[0]

    exp_entry_fill = 100.0 * 1.0002
    exp_notional = 5_000.0
    exp_qty = 50.0
    exp_gross = 25.0 * (104.0 - 100.0) + 25.0 * (108.0 - 100.0)  # 100 + 200 = 300.0
    exp_slip = 50.0 * (exp_entry_fill - 100.0)  # 1.0 (TP1 & TP2 are passive maker limits -> 0 slip)
    exp_fees = (
        50.0 * exp_entry_fill * 0.0005  # entry taker fee
        + 25.0 * 104.0 * 0.0002         # TP1 maker fee
        + 25.0 * 108.0 * 0.0002         # TP2 maker fee
    )
    # Long: pays +0.0010 on $5,000 (-$5.00), receives -0.0020 on $2,500 (+$5.00) -> net $0.00
    # Let's double check exact sum: -5.0 + 5.0 = 0.0; verify separately on SHORT too!
    exp_funding_l = -(5_000.0 * 0.0010) - (2_500.0 * -0.0020)
    exp_net_l = exp_gross - exp_slip - exp_fees + exp_funding_l

    assert tr_l.exit_reason is ExitReason.TP1_THEN_TP2
    assert tr_l.entry_notional_usd == pytest.approx(exp_notional, abs=1e-12)
    assert tr_l.entry_qty == pytest.approx(exp_qty, abs=1e-12)
    assert tr_l.gross_pnl_usd == pytest.approx(exp_gross, abs=1e-12)
    assert tr_l.slippage_usd == pytest.approx(exp_slip, abs=1e-12)
    assert tr_l.fees_usd == pytest.approx(exp_fees, abs=1e-12)
    assert tr_l.funding_pnl_usd == pytest.approx(exp_funding_l, abs=1e-12)
    assert tr_l.net_pnl_usd == pytest.approx(exp_net_l, abs=1e-12)
    assert tr_l.r_multiple == pytest.approx(exp_net_l / 100.0, abs=1e-12)
    assert tr_l.funding_events_expected == 2
    assert tr_l.funding_events_matched == 2
    assert tr_l.funding_events_missing == 0
    assert res_l.final_equity_usd == pytest.approx(10_000.0 + exp_net_l, abs=1e-10)

    # --- SHORT with asymmetric funding rates so net funding != 0 ---
    funding_asym = _make_funding(
        [
            (datetime(2026, 6, 1, 8, 0, tzinfo=UTC), 0.0099),   # excluded (== entry_time)
            (datetime(2026, 6, 1, 16, 0, tzinfo=UTC), 0.0012),  # SHORT receives +$6.00 (100% * $5k)
            (datetime(2026, 6, 2, 0, 0, tzinfo=UTC), -0.0008),  # SHORT pays -$2.00 (50% * $2.5k)
        ]
    )
    short_rows = [
        (101.0, 101.5, 99.5, 100.0, 101.0, 103.0),
        (100.0, 101.0, 98.0, 99.0, 101.0, 103.0),
        (99.0, 99.5, 95.5, 96.0, 100.0, 102.0),   # TP1=96 hit
        (96.0, 97.0, 94.0, 95.0, 99.0, 101.0),
        (95.0, 95.5, 91.5, 92.0, 98.0, 100.0),    # TP2=92 hit
    ]
    short_sig = _make_signal(
        entry_tf="4h",
        close_time_utc=datetime(2026, 6, 1, 8, 0, tzinfo=UTC),
        direction=Direction.SHORT,
        entry_price=100.0,
        sl_price=102.0,
        tp1_price=96.0,
        tp2_price=92.0,
    )
    stream_s = prepare_stream_input(
        symbol="BTC/USDT:USDT",
        entry_tf="4h",
        entry_df=_make_bars(t0, short_rows, "4h"),
        funding_df=funding_asym,
        signals=[short_sig],
        compute_features=False,
    )
    res_s = simulate_stream(
        stream_s,
        variant=ExecutionVariant.CLOSED_CANDLE,
        backtest_config=bt_cfg,
        risk_config=risk_cfg,
    )
    tr_s = res_s.trades[0]
    exp_funding_s = +(5_000.0 * 0.0012) + (2_500.0 * -0.0008)  # +6.0 - 2.0 = +4.0
    assert tr_s.funding_pnl_usd == pytest.approx(exp_funding_s, abs=1e-12)
    assert tr_s.net_pnl_usd == pytest.approx(
        tr_s.gross_pnl_usd - tr_s.slippage_usd - tr_s.fees_usd + tr_s.funding_pnl_usd,
        abs=1e-12,
    )


# =============================================================================
# 3. TP1 Partial (50%) + BE-Stop from k+1 + Runner Band-Invalidation Exit
# =============================================================================


def test_tp1_partial_no_same_bar_be_stop_then_be_on_next_bar() -> None:
    """Bar k hitting TP1 and dipping below BE must NOT stop out on BE until bar k + 1."""
    t0 = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    bt_cfg = BacktestConfig(breakeven_fee_buffer_pct=0.0012, slippage_pct=0.0002)
    rows = [
        (99.0, 100.5, 98.5, 100.0, 97.0, 99.0),    # bar 0: signal
        (100.0, 106.0, 99.0, 105.0, 97.0, 99.0),   # bar 1 (k): hits TP1=105 AND dips to 99 (< BE ~100.14), > SL=95
        (105.0, 115.0, 100.0, 114.0, 97.0, 99.0),  # bar 2 (k+1): hits BOTH BE (~100.14) and TP2=112 -> BE wins!
    ]
    sig = _make_signal(
        close_time_utc=t0 + timedelta(hours=1),
        direction=Direction.LONG,
        entry_price=100.0,
        sl_price=95.0,
        tp1_price=105.0,
        tp2_price=112.0,
    )
    stream = prepare_stream_input(
        symbol="BTC/USDT:USDT",
        entry_tf="1h",
        entry_df=_make_bars(t0, rows),
        signals=[sig],
        compute_features=False,
    )
    res = simulate_stream(stream, variant=ExecutionVariant.CLOSED_CANDLE, backtest_config=bt_cfg)
    tr = res.trades[0]

    expected_entry_fill = 100.0 * 1.0002
    expected_be = expected_entry_fill * (1.0 + 0.0012)
    assert tr.tp1_hit is True
    assert tr.tp1_bar_idx == 1
    assert tr.exit_bar_idx == 2
    assert tr.exit_reason is ExitReason.TP1_THEN_BE
    assert tr.be_stop_price == pytest.approx(expected_be, abs=1e-12)
    assert tr.runner_raw_exit_price == pytest.approx(expected_be, abs=1e-12)


@pytest.mark.parametrize("direction", [Direction.LONG, Direction.SHORT])
def test_runner_band_invalidation_exit_only_after_tp1(direction: Direction) -> None:
    """Pre-TP1 band breach must NOT close; post-TP1 (bar >= k+1) band breach closes runner at close."""
    t0 = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    if direction is Direction.LONG:
        rows = [
            (99.0, 100.5, 98.5, 100.0, 98.0, 99.5),   # bar 0: signal
            (100.0, 101.0, 97.0, 97.5, 98.0, 99.5),   # bar 1: pre-TP1 close < band_lower (97.5 < 98), SL=94 safe -> HOLD
            (97.5, 106.5, 97.2, 106.0, 98.0, 99.5),   # bar 2 (k): TP1=106 hit
            (106.0, 107.0, 102.5, 103.0, 104.0, 105.5),  # bar 3 (k+1): above BE (~100.14), below TP2=115, close 103 < band_lower 104 -> BAND EXIT!
        ]
        sig = _make_signal(
            close_time_utc=t0 + timedelta(hours=1),
            direction=Direction.LONG,
            entry_price=100.0,
            sl_price=94.0,
            tp1_price=106.0,
            tp2_price=115.0,
        )
        expected_exit = 103.0
    else:
        rows = [
            (101.0, 101.5, 99.5, 100.0, 100.5, 102.0),  # bar 0: signal
            (100.0, 103.0, 99.0, 102.5, 100.5, 102.0),  # bar 1: pre-TP1 close > band_upper, SL=106 safe -> HOLD
            (102.5, 102.8, 93.5, 94.0, 100.5, 102.0),   # bar 2 (k): TP1=94 hit
            (94.0, 97.5, 93.0, 97.0, 94.5, 96.0),       # bar 3 (k+1): below BE (~99.86), above TP2=85, close 97 > band_upper 96 -> BAND EXIT!
        ]
        sig = _make_signal(
            close_time_utc=t0 + timedelta(hours=1),
            direction=Direction.SHORT,
            entry_price=100.0,
            sl_price=106.0,
            tp1_price=94.0,
            tp2_price=85.0,
        )
        expected_exit = 97.0

    stream = prepare_stream_input(
        symbol="BTC/USDT:USDT",
        entry_tf="1h",
        entry_df=_make_bars(t0, rows),
        signals=[sig],
        compute_features=False,
    )
    res = simulate_stream(stream, variant=ExecutionVariant.CLOSED_CANDLE)
    assert len(res.trades) == 1
    tr = res.trades[0]
    assert tr.tp1_hit is True
    assert tr.tp1_bar_idx == 2
    assert tr.exit_bar_idx == 3
    assert tr.exit_reason is ExitReason.TP1_THEN_BAND_EXIT
    assert tr.runner_raw_exit_price == pytest.approx(expected_exit, abs=1e-12)


# =============================================================================
# 4. Variant B `causal_limit` TTL Expiration, Zero Look-Ahead & Sizing / Leverage Cap
# =============================================================================


def test_variant_b_ttl_expiration_zero_lookahead_and_post_only_reject() -> None:
    """Never fills on signal bar i; expires after TTL=2; rejects Post-Only gap on bar i+1."""
    t0 = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    bt_cfg = BacktestConfig(limit_order_ttl_bars=2)

    # Signal bar 0 touches band_upper=100.0 itself (low=99.0); bars 1 & 2 stay above 100; bar 3 drops to 99.5.
    rows_exp = [
        (99.5, 102.0, 99.0, 101.5, 98.0, 100.0),  # bar 0: signal (MUST NOT fill here)
        (101.5, 103.0, 100.5, 102.0, 98.0, 100.0),  # bar 1 (TTL 1/2): miss
        (102.0, 103.5, 100.2, 102.5, 98.0, 100.0),  # bar 2 (TTL 2/2): miss -> expires!
        (102.5, 103.0, 99.5, 102.0, 98.0, 100.0),   # bar 3: too late!
    ]
    sig = _make_signal(
        close_time_utc=t0 + timedelta(hours=1),
        direction=Direction.LONG,
        entry_price=101.5,
        sl_price=95.0,
        tp1_price=110.0,
        tp2_price=118.0,
    )
    s_exp = prepare_stream_input(
        symbol="BTC/USDT:USDT",
        entry_tf="1h",
        entry_df=_make_bars(t0, rows_exp),
        signals=[sig],
        compute_features=False,
    )
    res_exp = simulate_stream(s_exp, variant=ExecutionVariant.CAUSAL_LIMIT, backtest_config=bt_cfg)
    assert len(res_exp.trades) == 0
    assert res_exp.order_records[0].outcome is OrderOutcome.EXPIRED_TTL

    # Post-Only rejection when open[i + 1] gaps below limit_price (100.0) for LONG.
    rows_po = [
        (99.5, 102.0, 99.0, 101.5, 98.0, 100.0),
        (99.8, 105.0, 99.2, 104.0, 98.0, 100.0),  # open 99.8 < limit 100.0 -> would cross as taker
    ]
    s_po = prepare_stream_input(
        symbol="BTC/USDT:USDT",
        entry_tf="1h",
        entry_df=_make_bars(t0, rows_po),
        signals=[sig],
        compute_features=False,
    )
    res_po = simulate_stream(s_po, variant=ExecutionVariant.CAUSAL_LIMIT, backtest_config=bt_cfg)
    assert len(res_po.trades) == 0
    assert res_po.order_records[0].outcome is OrderOutcome.EXPIRED_POST_ONLY


def test_variant_b_fill_on_bar_2_causal_sizing_and_leverage_cap() -> None:
    """Variant B fills on bar i+2 at band_upper[i] with 0 slippage, maker fee, and max_leverage cap."""
    t0 = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    bt_cfg = BacktestConfig(
        initial_equity_usd=10_000.0,
        maker_fee_pct=0.0002,
        slippage_pct=0.0002,
        limit_order_ttl_bars=2,
    )
    # Tight SL (100 -> 99.5 = 0.5%) + 0.0% cost + 5% risk -> raw notional = $100,000 (10x),
    # capped by max_leverage = 4.0 -> $40,000!
    risk_cfg = RiskConfig(
        risk_per_trade_pct=0.05,
        est_round_trip_cost_pct=0.0,
        max_leverage=4.0,
    )
    rows = [
        (99.8, 101.5, 99.6, 101.2, 99.7, 100.0),  # bar 0: signal, band_upper[0] = 100.0
        (101.2, 102.0, 100.3, 101.5, 99.7, 100.2),  # bar 1: miss (band shifted, must still use 100.0!)
        (101.5, 101.8, 99.9, 101.0, 99.7, 100.5),   # bar 2 (TTL 2/2): touches 100.0!
        (101.0, 103.5, 100.5, 103.0, 99.8, 100.6),  # bar 3: TP1=103 hit
        (103.0, 106.5, 102.5, 106.0, 100.0, 101.0), # bar 4: TP2=106 hit
    ]
    sig = _make_signal(
        close_time_utc=t0 + timedelta(hours=1),
        direction=Direction.LONG,
        entry_price=101.2,
        sl_price=99.5,
        tp1_price=103.0,
        tp2_price=106.0,
        effective_risk_pct=0.05,
    )
    stream = prepare_stream_input(
        symbol="BTC/USDT:USDT",
        entry_tf="1h",
        entry_df=_make_bars(t0, rows),
        signals=[sig],
        compute_features=False,
    )
    res = simulate_stream(
        stream,
        variant=ExecutionVariant.CAUSAL_LIMIT,
        backtest_config=bt_cfg,
        risk_config=risk_cfg,
    )
    assert len(res.trades) == 1
    tr = res.trades[0]
    assert tr.entry_bar_idx == 2
    assert tr.raw_entry_price == 100.0
    assert tr.entry_fill_price == 100.0
    assert tr.slippage_usd == 0.0
    assert tr.leverage_capped is True
    assert tr.entry_notional_usd == pytest.approx(40_000.0, abs=1e-9)
    assert tr.effective_leverage == pytest.approx(4.0, abs=1e-9)
    assert tr.entry_qty == pytest.approx(400.0, abs=1e-9)
    expected_fees = (400.0 * 100.0 + 200.0 * 103.0 + 200.0 * 106.0) * 0.0002
    assert tr.fees_usd == pytest.approx(expected_fees, abs=1e-9)


# =============================================================================
# 5. Strict Chronological IS/OOS Split & Anti-Mixing Guard
# =============================================================================


def test_chronological_is_oos_split_and_multi_tf_guard() -> None:
    """All OOS entries MUST be strictly > split_time_utc, deterministic, never mixed across TFs."""
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    # 20 hourly bars -> 70% IS = 14 bars (indices 0..13), split_time = close_time of bar 13 (14:00 UTC).
    rows = [(100.0, 101.0, 99.0, 100.0, 97.0, 99.0) for _ in range(20)]
    # Make bar 3 hit TP1, bar 4 hit TP2 (IS trade 1: signal bar 1, entry bar 2 @ 02:00 UTC)
    rows[3] = (100.0, 105.0, 99.5, 104.0, 97.0, 99.0)
    rows[4] = (104.0, 109.0, 103.0, 108.0, 97.0, 99.0)
    # IS trade 2: signal bar 8, entry bar 9 @ 09:00 UTC, hits SL on bar 10
    rows[10] = (100.0, 100.5, 95.0, 96.0, 97.0, 99.0)
    # OOS trade 1: signal bar 15 (close 16:00 > 14:00), entry bar 16 @ 16:00 UTC, TP1 bar 17, TP2 bar 18
    rows[17] = (100.0, 105.0, 99.5, 104.0, 97.0, 99.0)
    rows[18] = (104.0, 109.0, 103.0, 108.0, 97.0, 99.0)

    sigs = [
        _make_signal(
            close_time_utc=t0 + timedelta(hours=2),
            direction=Direction.LONG,
            entry_price=100.0,
            sl_price=96.0,
            tp1_price=104.0,
            tp2_price=108.0,
        ),
        _make_signal(
            close_time_utc=t0 + timedelta(hours=9),
            direction=Direction.LONG,
            entry_price=100.0,
            sl_price=96.0,
            tp1_price=104.0,
            tp2_price=108.0,
        ),
        _make_signal(
            close_time_utc=t0 + timedelta(hours=16),
            direction=Direction.LONG,
            entry_price=100.0,
            sl_price=96.0,
            tp1_price=104.0,
            tp2_price=108.0,
        ),
    ]
    stream_1h = prepare_stream_input(
        symbol="BTC/USDT:USDT",
        entry_tf="1h",
        entry_df=_make_bars(t0, rows, "1h"),
        signals=sigs,
        compute_features=False,
    )
    rep1 = evaluate_timeframe_is_oos(
        timeframe="1h",
        tf_streams=[stream_1h],
        variant=ExecutionVariant.CLOSED_CANDLE,
        backtest_config=BacktestConfig(oos_split_ratio=0.30),
    )
    rep2 = evaluate_timeframe_is_oos(
        timeframe="1h",
        tf_streams=[stream_1h],
        variant=ExecutionVariant.CLOSED_CANDLE,
        backtest_config=BacktestConfig(oos_split_ratio=0.30),
    )

    assert rep1.split_time_utc == t0 + timedelta(hours=14)
    assert rep1.full_metrics.trades == 3
    assert rep1.is_metrics.trades == 2
    assert rep1.oos_metrics.trades == 1
    assert rep1.is_metrics.initial_equity_usd == 10_000.0
    assert rep1.oos_metrics.initial_equity_usd == 10_000.0
    # Deterministic (no shuffling).
    assert rep1.is_metrics.model_dump() == rep2.is_metrics.model_dump()
    assert rep1.oos_metrics.model_dump() == rep2.oos_metrics.model_dump()
    # Every OOS equity exit point is strictly after split_time_utc.
    oos_exits = [pt.timestamp_utc for pt in rep1.oos_equity_curve if pt.event_type == "EXIT"]
    is_exits = [pt.timestamp_utc for pt in rep1.is_equity_curve if pt.event_type == "EXIT"]
    assert all(ts > rep1.split_time_utc for ts in oos_exits)
    assert max(is_exits) < min(oos_exits)

    # Guard: mixing distinct timeframes into one IS/OOS split MUST raise ValueError.
    stream_4h = prepare_stream_input(
        symbol="BTC/USDT:USDT",
        entry_tf="4h",
        entry_df=_make_bars(t0, rows[:5], "4h"),
        signals=[],
        compute_features=False,
    )
    with pytest.raises(ValueError, match="single timeframe"):
        compute_chronological_split_time([stream_1h, stream_4h], oos_split_ratio=0.30)


# =============================================================================
# 6. Funding Rate Storage, Validation, Missing-Coverage Honesty & Backfill
# =============================================================================


def test_funding_storage_validation_and_missing_coverage_honesty(tmp_path: Path) -> None:
    """Upsert deduplicates/sorts; validator flags gaps/dups/naive/NaN; simulator never fabricates."""
    t0 = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    part1 = _make_funding(
        [(t0 + timedelta(hours=8 * i), 0.0001 * (i + 1)) for i in range(4)]
    )
    part2 = _make_funding(
        [(t0 + timedelta(hours=8 * i), 0.0002) for i in range(2, 6)]  # overlaps indices 2 & 3
    )

    path, count = upsert_funding_rates(part1, tmp_path, "okx", "BTC/USDT:USDT")
    assert path == funding_parquet_path(tmp_path, "okx", "BTC/USDT:USDT")
    assert count == 4

    _, count2 = upsert_funding_rates(part2, tmp_path, "okx", "BTC/USDT:USDT")
    assert count2 == 6
    reloaded = load_funding_rates(tmp_path, "okx", "BTC/USDT:USDT")
    clean = validate_funding_dataframe(reloaded)
    assert clean.is_valid
    assert clean.duplicate_count == 0
    assert clean.gaps == []
    assert clean.nan_or_inf_count == 0
    # Overlapped timestamp index 2 kept latest value (0.0002).
    assert reloaded["funding_rate"].iloc[2] == pytest.approx(0.0002)

    # Gap detection (drop 08:00 and 16:00 -> 2 missing 8h records)
    gapped = reloaded.drop(index=[1, 2]).reset_index(drop=True)
    g_rep = validate_funding_dataframe(gapped)
    assert not g_rep.is_valid
    assert len(g_rep.gaps) == 1
    assert g_rep.gaps[0].missing_bars == 2

    # Duplicates, unsorted, NaN, naive timestamp, and extreme rate
    dup_rep = validate_funding_dataframe(pd.concat([reloaded, reloaded.iloc[[0]]], ignore_index=True))
    assert not dup_rep.is_valid and dup_rep.duplicate_count == 1

    unsorted_rep = validate_funding_dataframe(reloaded.iloc[::-1].reset_index(drop=True))
    assert not unsorted_rep.is_valid and not unsorted_rep.is_monotonic_increasing

    nan_df = reloaded.copy()
    nan_df.loc[1, "funding_rate"] = float("nan")
    nan_rep = validate_funding_dataframe(nan_df)
    assert not nan_rep.is_valid and nan_rep.nan_or_inf_count == 1

    naive_df = reloaded.copy()
    naive_df["timestamp"] = naive_df["timestamp"].dt.tz_localize(None)
    assert not validate_funding_dataframe(naive_df).is_valid

    extreme_df = reloaded.copy()
    extreme_df.loc[0, "funding_rate"] = 0.25
    assert not validate_funding_dataframe(extreme_df).is_valid

    # Simulator with EMPTY funding over a 24h trade (3 expected 8h events) -> 0.0 charged, 0% coverage.
    rows = [
        (100.0, 101.0, 99.0, 100.0, 97.0, 99.0),
        (100.0, 101.0, 99.0, 100.0, 97.0, 99.0),
    ]
    sig = _make_signal(
        entry_tf="1d",
        close_time_utc=t0 + timedelta(days=1),
        direction=Direction.LONG,
        entry_price=100.0,
        sl_price=95.0,
        tp1_price=110.0,
        tp2_price=120.0,
    )
    stream = prepare_stream_input(
        symbol="BTC/USDT:USDT",
        entry_tf="1d",
        entry_df=_make_bars(t0, rows, "1d"),
        funding_df=None,
        signals=[sig],
        compute_features=False,
    )
    sim = simulate_stream(stream, variant=ExecutionVariant.CLOSED_CANDLE)
    tr = sim.trades[0]
    assert tr.funding_pnl_usd == 0.0
    assert tr.funding_events_expected == 3
    assert tr.funding_events_matched == 0
    assert tr.funding_events_missing == 3
    m = compute_metrics_from_simulation(sim)
    assert m.funding_coverage_pct == 0.0


class _FakeFundingExchange:
    """Mock CCXT venue implementing OKX-style `params={'until': ts}` backward pagination."""

    has: ClassVar[dict[str, bool]] = {"fetchFundingRateHistory": True}

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = sorted(rows, key=lambda r: r["timestamp"])

    async def load_markets(self) -> dict[str, Any]:
        return {}

    async def close(self) -> None:
        return None

    async def fetch_funding_rate_history(
        self,
        symbol: str,
        since: int | None = None,
        limit: int = 100,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        until = (params or {}).get("until")
        filtered = self._rows
        if until is not None:
            filtered = [r for r in filtered if r["timestamp"] < until]
        if since is not None:
            filtered = [r for r in filtered if r["timestamp"] >= since]
        return filtered[-limit:]


@pytest.mark.asyncio
async def test_funding_pure_until_backward_pagination() -> None:
    """fetch_funding_rates walks cleanly backward across multiple pages and stops at start."""
    t0_ms = int(datetime(2026, 1, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)
    step_ms = 8 * 3_600 * 1_000
    rows = [
        {"timestamp": t0_ms + i * step_ms, "fundingRate": 0.0001}
        for i in range(135)
    ]
    now_utc = datetime.fromtimestamp((t0_ms + 140 * step_ms) / 1000, tz=UTC)
    client = CCXTExchangeClient(
        exchange_id="okx",
        options=ExchangeOptions(funding_batch_limit=50),
        exchange_instance=_FakeFundingExchange(rows),
    )
    df = await client.fetch_funding_rates("BTC/USDT:USDT", limit=500, now_utc=now_utc)
    assert len(df) == 135
    rep = validate_funding_dataframe(df)
    assert rep.is_valid

    # Resumable backward backfill strictly before index 80.
    anchor_ms = t0_ms + 80 * step_ms
    bwd = await client.fetch_funding_rates(
        "BTC/USDT:USDT", limit=500, now_utc=now_utc, before_ts_ms=anchor_ms
    )
    assert len(bwd) == 80
    assert int(bwd["timestamp"].iloc[-1].timestamp() * 1000) == t0_ms + 79 * step_ms


# =============================================================================
# 7. Honest All-Calendar-Day Sharpe Ratio & Multi-Stream Concurrency Telemetry
# =============================================================================


def test_sharpe_ratio_pads_all_flat_calendar_days_with_zero() -> None:
    """Sharpe MUST include 0.0 returns for every calendar day with no closed trade."""
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    # 10 daily bars -> 10 calendar days (+ anchor day before Day 1).
    # Only Day 2 closes a winning trade; all other days have 0.0 return.
    rows = [(100.0, 101.0, 99.0, 100.0, 97.0, 99.0) for _ in range(10)]
    rows[1] = (100.0, 106.0, 99.5, 105.0, 97.0, 99.0)  # TP1=105
    rows[2] = (105.0, 111.0, 104.0, 110.0, 97.0, 99.0) # TP2=110
    sig = _make_signal(
        entry_tf="1d",
        close_time_utc=t0 + timedelta(days=1),
        direction=Direction.LONG,
        entry_price=100.0,
        sl_price=95.0,
        tp1_price=105.0,
        tp2_price=110.0,
    )
    stream = prepare_stream_input(
        symbol="BTC/USDT:USDT",
        entry_tf="1d",
        entry_df=_make_bars(t0, rows, "1d"),
        signals=[sig],
        compute_features=False,
    )
    sim = simulate_stream(stream, variant=ExecutionVariant.CLOSED_CANDLE)
    daily_r, n_days = compute_daily_returns_all_calendar_days(
        equity_curve=sim.equity_curve,
        initial_equity_usd=sim.initial_equity_usd,
        start_utc=sim.start_utc,
        end_utc=sim.end_utc,
    )
    # start=2026-01-01 00:00, end=2026-01-11 00:00 -> 11 calendar days inclusive.
    assert n_days == 11
    assert np.count_nonzero(daily_r == 0.0) >= 8
    expected_sharpe = float(np.mean(daily_r) / np.std(daily_r, ddof=1) * math.sqrt(365.0))
    m = compute_metrics_from_simulation(sim)
    assert m.calendar_days == 11
    assert m.sharpe_ratio == pytest.approx(expected_sharpe, abs=1e-12)


def test_portfolio_max_concurrent_positions_and_max_open_risk_pct() -> None:
    """Simultaneous open trades across BTC & ETH accurately record peak count and open risk %."""
    t0 = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    rows = [
        (100.0, 101.0, 99.0, 100.0, 97.0, 99.0),
        (100.0, 101.0, 99.0, 100.0, 97.0, 99.0),
        (100.0, 106.0, 99.5, 105.0, 97.0, 99.0),
    ]
    sig_btc = _make_signal(
        symbol="BTC/USDT:USDT",
        close_time_utc=t0 + timedelta(hours=1),
        direction=Direction.LONG,
        entry_price=100.0,
        sl_price=95.0,
        tp1_price=110.0,
        tp2_price=120.0,
        effective_risk_pct=0.01,
    )
    sig_eth = _make_signal(
        symbol="ETH/USDT:USDT",
        close_time_utc=t0 + timedelta(hours=1),
        direction=Direction.LONG,
        entry_price=100.0,
        sl_price=95.0,
        tp1_price=110.0,
        tp2_price=120.0,
        effective_risk_pct=0.005,
    )
    s_btc = prepare_stream_input(
        symbol="BTC/USDT:USDT",
        entry_tf="1h",
        entry_df=_make_bars(t0, rows),
        signals=[sig_btc],
        compute_features=False,
    )
    s_eth = prepare_stream_input(
        symbol="ETH/USDT:USDT",
        entry_tf="1h",
        entry_df=_make_bars(t0, rows),
        signals=[sig_eth],
        compute_features=False,
    )
    res = simulate_portfolio([s_btc, s_eth], variant=ExecutionVariant.CLOSED_CANDLE)
    assert res.max_concurrent_open_positions == 2
    assert res.max_open_risk_pct == pytest.approx(1.5, abs=1e-12)


# =============================================================================
# 8. Exact Brute-Force Equivalence + Zero Look-Ahead Test for `swings.py`
# =============================================================================


def _brute_force_filter_unbroken(
    pivots: list[SwingPivot],
    df: pd.DataFrame,
    as_of_time_utc: datetime,
) -> list[SwingPivot]:
    as_of_ts = pd.Timestamp(as_of_time_utc).tz_convert("UTC")
    eligible = [p for p in pivots if pd.Timestamp(p.confirmed_time_utc).tz_convert("UTC") <= as_of_ts]
    if not eligible or df.empty:
        return []
    sub = df.loc[df["close_time_utc"] <= as_of_ts]
    if sub.empty:
        return []
    out: list[SwingPivot] = []
    for p in eligible:
        p_ts = pd.Timestamp(p.pivot_time_utc).tz_convert("UTC")
        after = sub.loc[sub["close_time_utc"] > p_ts]
        if after.empty:
            out.append(p)
            continue
        if (
            (p.kind == "HIGH" and float(after["high"].to_numpy(dtype=np.float64).max()) <= p.price)
            or (p.kind == "LOW" and float(after["low"].to_numpy(dtype=np.float64).min()) >= p.price)
        ):
            out.append(p)
    return out


def _brute_force_count_breaches(
    zone: SRZone,
    df: pd.DataFrame,
    as_of_time_utc: datetime,
) -> int:
    as_of_ts = pd.Timestamp(as_of_time_utc).tz_convert("UTC")
    start_ts = pd.Timestamp(zone.first_confirmed_time_utc).tz_convert("UTC")
    sub = df.loc[(df["close_time_utc"] >= start_ts) & (df["close_time_utc"] <= as_of_ts)]
    breaches = 0
    last_side = 0
    for c in sub["close"].to_numpy(dtype=np.float64):
        if np.isnan(c):
            continue
        if c > zone.price_high:
            if last_side == -1:
                breaches += 1
            last_side = 1
        elif c < zone.price_low:
            if last_side == 1:
                breaches += 1
            last_side = -1
    return breaches


def _brute_force_build_zones(
    pivots: list[SwingPivot],
    atr_value: float,
    as_of_time_utc: datetime,
    tolerance_atr: float = 0.35,
    timeframe: str | None = None,
) -> list[SRZone]:
    as_of_ts = pd.Timestamp(as_of_time_utc).tz_convert("UTC")
    eligible = [
        p
        for p in pivots
        if pd.Timestamp(p.confirmed_time_utc).tz_convert("UTC") <= as_of_ts
        and (timeframe is None or p.timeframe == timeframe.strip().lower())
    ]
    eligible.sort(key=lambda p: (p.confirmed_time_utc, p.pivot_index, p.kind))
    tol = tolerance_atr * float(atr_value)
    clusters: list[dict[str, Any]] = []
    for p in eligible:
        best_idx = None
        best_dist = float("inf")
        for idx, cl in enumerate(clusters):
            d = abs(p.price - cl["center"])
            if d <= tol and d < best_dist:
                best_dist = d
                best_idx = idx
        if best_idx is None:
            clusters.append(
                {
                    "tf": p.timeframe,
                    "prices": [p.price],
                    "kinds": {p.kind},
                    "center": p.price,
                    "first": p.confirmed_time_utc,
                    "last": p.confirmed_time_utc,
                }
            )
        else:
            cl = clusters[best_idx]
            cl["prices"].append(p.price)
            cl["kinds"].add(p.kind)
            cl["center"] = float(np.mean(cl["prices"]))
            cl["last"] = max(cl["last"], p.confirmed_time_utc)
    out = []
    for cl in clusters:
        ztype = "RESISTANCE" if cl["kinds"] == {"HIGH"} else ("SUPPORT" if cl["kinds"] == {"LOW"} else "FLIP")
        out.append(
            SRZone(
                timeframe=cl["tf"],
                price_center=float(cl["center"]),
                price_low=float(min(cl["prices"])),
                price_high=float(max(cl["prices"])),
                touch_count=len(cl["prices"]),
                first_confirmed_time_utc=cl["first"],
                last_confirmed_time_utc=cl["last"],
                last_touch_time_utc=cl["last"],
                breach_count=0,
                zone_type=ztype,
                pivot_prices=list(cl["prices"]),
            )
        )
    out.sort(key=lambda z: z.price_center)
    return out


def test_accelerated_swings_matches_brute_force_and_has_zero_lookahead() -> None:
    """Optimized searchsorted/suffix swings helpers MUST be 100% identical to brute-force across all bars."""
    rng = np.random.default_rng(42)
    n = 120
    t0 = datetime(2026, 3, 1, 0, 0, tzinfo=UTC)
    steps = rng.normal(0.0, 2.0, size=n)
    close = 100.0 + np.cumsum(steps)
    open_px = np.roll(close, 1)
    open_px[0] = 100.0
    high = np.maximum(open_px, close) + rng.uniform(0.2, 2.5, size=n)
    low = np.minimum(open_px, close) - rng.uniform(0.2, 2.5, size=n)
    # Inject equal touches and a few NaN values to stress edge-case parity.
    high[35] = high[20]
    low[60] = low[45]

    rows = [
        {
            "timestamp": t0 + timedelta(hours=i),
            "open": float(open_px[i]),
            "high": float(high[i]),
            "low": float(low[i]),
            "close": float(close[i]),
            "volume": 50.0,
            "is_closed": True,
        }
        for i in range(n)
    ]
    df = ensure_close_time_utc(pd.DataFrame(rows), "1h")
    pivots = detect_causal_swings(df, timeframe="1h", left=3, right=3)
    assert len(pivots) >= 10

    # Compare every single bar `i` against brute-force reference.
    for i in range(n):
        as_of = df["close_time_utc"].iloc[i].to_pydatetime()
        fast_pivots = filter_unbroken_pivots(pivots, df, as_of)
        ref_pivots = _brute_force_filter_unbroken(pivots, df, as_of)
        assert fast_pivots == ref_pivots, f"Pivot mismatch at bar {i}"

        if i in (25, 50, 75, 100, n - 1):
            zones = build_causal_sr_zones(pivots, atr_value=3.0, as_of_time_utc=as_of, timeframe="1h")
            ref_zones = _brute_force_build_zones(pivots, atr_value=3.0, as_of_time_utc=as_of, timeframe="1h")
            assert len(zones) == len(ref_zones)
            for z, rz in zip(zones, ref_zones, strict=True):
                assert z.touch_count == rz.touch_count
                assert z.zone_type == rz.zone_type
                assert z.price_low == rz.price_low
                assert z.price_high == rz.price_high
                assert z.price_center == pytest.approx(rz.price_center, rel=0.0, abs=1e-12)
                assert z.first_confirmed_time_utc == rz.first_confirmed_time_utc
                assert z.last_confirmed_time_utc == rz.last_confirmed_time_utc
                assert count_causal_zone_breaches(z, df, as_of) == _brute_force_count_breaches(
                    z, df, as_of
                )

    # Zero look-ahead mutation check: wildly corrupt all bars strictly after cutoff index 60.
    cutoff_idx = 60
    cutoff_dt = df["close_time_utc"].iloc[cutoff_idx].to_pydatetime()
    zones_before = build_causal_sr_zones(
        pivots, atr_value=3.0, as_of_time_utc=cutoff_dt, timeframe="1h"
    )
    pivots_before = filter_unbroken_pivots(pivots, df, cutoff_dt)
    breaches_before = [count_causal_zone_breaches(z, df, cutoff_dt) for z in zones_before]

    mutated = df.copy()
    mutated.loc[cutoff_idx + 1 :, "high"] = 999_999.0
    mutated.loc[cutoff_idx + 1 :, "low"] = 0.01
    mutated.loc[cutoff_idx + 1 :, "close"] = np.where(
        np.arange(n - cutoff_idx - 1) % 2 == 0, 999_999.0, 0.01
    )
    mutated_pivots = detect_causal_swings(mutated, timeframe="1h", left=3, right=3)
    assert filter_unbroken_pivots(mutated_pivots, mutated, cutoff_dt) == pivots_before
    zones_after = build_causal_sr_zones(
        mutated_pivots, atr_value=3.0, as_of_time_utc=cutoff_dt, timeframe="1h"
    )
    assert zones_after == zones_before
    assert [count_causal_zone_breaches(z, mutated, cutoff_dt) for z in zones_after] == breaches_before

    # Unsorted DataFrame fallback parity.
    shuffled_df = df.sample(frac=1.0, random_state=7).reset_index(drop=True)
    assert filter_unbroken_pivots(pivots, shuffled_df, cutoff_dt) == _brute_force_filter_unbroken(
        pivots, shuffled_df, cutoff_dt
    )
    for z in zones_before:
        assert count_causal_zone_breaches(z, shuffled_df, cutoff_dt) == _brute_force_count_breaches(
            z, shuffled_df, cutoff_dt
        )

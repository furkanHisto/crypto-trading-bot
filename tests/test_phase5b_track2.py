"""Phase 5B unit tests for Track 2 (``mwhalekiller_scanner_v1``) auto-paper engine.

Zero real network calls: every exchange and Telegram HTTP call is mocked locally.
Covers:
  1. Track 2 YAML/Pydantic config defaults, priority validation & backward compat.
  2. ZEC variable funding-rate validation (1h/2h/4h/8h), dynamic switches, pagination & accrual.
  3. Causal 1D/1W macro S/R zones (left=4, right=4 confirmation delay & 0% look-ahead bias).
  4. Graceful short 1W history handling (ZEC scenario, ``limited_1w_history`` flag).
  5. Opt-in ``ema_200`` NaN warmup guard in ``StrategyEngine``.
  6. Strict MTF priority ladder (4h > 1h > 15m) & ``SKIPPED_CONCURRENT`` concurrency guard.
  7. 15m mandatory causal HTF alignment veto (1h + 4h) & silent Telegram payload
     (``disable_notification=True`` + inline ``TAKEN``/``SKIPPED`` buttons).
  8. Chronological position management (pessimistic SL-before-TP1, 50% TP1 maker partial + BE,
     entry_tf-only band exit, variable 4h funding, restart recovery, ``<= 1e-9`` PnL identity).
  9. Lossless SQLite schema migration ``user_version = 1 -> 2`` & ``strategy_id`` isolation.
 10. Telegram ``TAKEN``/``SKIPPED`` callback polling (open + closed trades, chat-ID filter,
     idempotent offset, token redaction) & split ``--status`` metrics.
 11. Daily heartbeat throttling (max 1x/UTC day) & CLI smoke tests.
"""

from __future__ import annotations

import io
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import numpy as np
import pandas as pd
import pytest

from scripts.run_track2_paper import main as track2_cli_main
from src.backtest.simulator import FundingSchedule
from src.config import (
    ExchangeOptions,
    Settings,
    StrategyConfig,
    TelegramConfig,
    Track2Config,
    Track2TimeframeRule,
    load_settings,
)
from src.data.exchange_client import CCXTExchangeClient, ExchangeClient
from src.data.storage import (
    infer_funding_interval_hours,
    upsert_funding_rates,
    upsert_ohlcv,
    validate_funding_dataframe,
)
from src.notifications.telegram import (
    AlertEvent,
    AlertEventType,
    TelegramNotifier,
    build_review_reply_markup,
    format_alert_message,
    parse_review_callback_data,
)
from src.paper.track2_runner import (
    OUTCOME_FILLED,
    OUTCOME_SKIPPED_CONCURRENT,
    OUTCOME_SKIPPED_HTF_MISALIGNED,
    OUTCOME_SKIPPED_MIN_SL_FLOOR,
    format_track2_status,
    run_track2_cycle,
    sync_telegram_review_tags,
)
from src.state.db import (
    SCHEMA_VERSION,
    USER_DECISION_SKIPPED,
    USER_DECISION_TAKEN,
    USER_DECISION_UNREVIEWED,
    PaperPositionRecord,
    PaperTradeRecord,
    SignalRecord,
    StateDB,
)
from src.strategy.engine import StrategyEngine
from src.strategy.schemas import (
    Direction,
    SetupTier,
    SetupType,
    SignalState,
    TradeSignal,
    format_signal_id,
)
from src.structure.features import compute_timeframe_features
from src.structure.macro_sr import attach_macro_sr_to_ltf, compute_macro_sr_context

# ---------------------------------------------------------------------------
# Synthetic data helpers
# ---------------------------------------------------------------------------


def _make_trend_ohlcv(
    *,
    start_utc: datetime,
    count: int,
    tf_minutes: int,
    start_price: float = 100.0,
    step: float = 0.5,
    spread: float = 1.0,
    volume: float = 100.0,
) -> pd.DataFrame:
    delta = timedelta(minutes=tf_minutes)
    rows: list[dict[str, Any]] = []
    for i in range(count):
        ts = start_utc + i * delta
        c = max(1.0, start_price + i * step)
        o = max(1.0, c - step * 0.5)
        hi = max(o, c) + spread * 0.5
        lo = max(0.5, min(o, c) - spread * 0.5)
        rows.append(
            {
                "timestamp": ts,
                "close_time": ts + delta,
                "open": float(o),
                "high": float(hi),
                "low": float(lo),
                "close": float(c),
                "volume": float(volume),
                "is_closed": True,
            }
        )
    df = pd.DataFrame(rows)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df["close_time"] = pd.to_datetime(df["close_time"], utc=True)
    df["is_closed"] = df["is_closed"].astype(bool)
    return df


def _make_ohlcv_from_closes(
    *,
    start_utc: datetime,
    tf_minutes: int,
    highs: list[float],
    lows: list[float],
    closes: list[float],
    opens: list[float] | None = None,
) -> pd.DataFrame:
    delta = timedelta(minutes=tf_minutes)
    rows: list[dict[str, Any]] = []
    for i, (h, lo, c) in enumerate(zip(highs, lows, closes, strict=True)):
        o = opens[i] if opens is not None else c
        ts = start_utc + i * delta
        rows.append(
            {
                "timestamp": ts,
                "close_time": ts + delta,
                "open": float(o),
                "high": float(max(h, o, c)),
                "low": float(min(lo, o, c)),
                "close": float(c),
                "volume": 500.0,
                "is_closed": True,
            }
        )
    df = pd.DataFrame(rows)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df["close_time"] = pd.to_datetime(df["close_time"], utc=True)
    df["is_closed"] = df["is_closed"].astype(bool)
    return df


def _make_funding_df(
    timestamps: list[datetime],
    rates: list[float] | float = 0.0001,
    symbol: str = "ZEC/USDT:USDT",
) -> pd.DataFrame:
    rate_list = (
        [float(rates)] * len(timestamps)
        if isinstance(rates, (int, float))
        else [float(r) for r in rates]
    )
    df = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(timestamps, utc=True),
            "symbol": pd.Series([symbol] * len(timestamps), dtype="string"),
            "funding_rate": pd.Series(rate_list, dtype="float64"),
        }
    )
    return df


def _make_confirmed_signal(
    *,
    symbol: str,
    entry_tf: str,
    close_time_utc: datetime,
    direction: Direction = Direction.LONG,
    setup_type: SetupType = SetupType.B_BREAK_RETEST,
    entry_price: float = 100.0,
    sl_price: float = 95.0,
    tp1_price: float = 110.0,
    tp2_price: float = 120.0,
    tier: SetupTier = SetupTier.STANDARD,
    wide_band_caution: bool = False,
    effective_risk_pct: float = 0.01,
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
        net_rr_tp1=1.9,
        net_rr_tp2=3.8,
        effective_risk_pct=effective_risk_pct,
        position_notional_usd=1_000.0,
        wide_band_caution=wide_band_caution,
        htf_confluence_score=82.0,
        veto_reasons=[],
        metadata={"atr_14": 2.0, "band_lower": 96.0, "band_upper": 98.0},
    )


def _make_test_settings(
    tmp_path: Path,
    *,
    symbols: list[str] | None = None,
    telegram_enabled: bool = False,
    send_daily_heartbeat: bool = True,
) -> Settings:
    syms = symbols or ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT", "ZEC/USDT:USDT"]
    return Settings(
        exchange_id="okx",
        symbols=syms,
        timeframes=["15m", "1h", "4h", "1d", "1w"],
        data_dir=tmp_path / "parquet",
        track2=Track2Config(
            symbols=syms,
            send_daily_heartbeat=send_daily_heartbeat,
        ),
        telegram=TelegramConfig(enabled=telegram_enabled, parse_mode="HTML"),
    )


# ---------------------------------------------------------------------------
# 1. Config & validation
# ---------------------------------------------------------------------------


def test_track2_config_defaults_and_validation() -> None:
    settings = load_settings(config_path="config/settings.yaml", env_path=None)
    t2 = settings.track2
    assert t2.strategy_id == "mwhalekiller_scanner_v1"
    assert t2.symbols == [
        "BTC/USDT:USDT",
        "ETH/USDT:USDT",
        "SOL/USDT:USDT",
        "ZEC/USDT:USDT",
    ]
    rules = t2.ordered_timeframe_rules()
    assert [(r.timeframe, r.priority, r.risk_per_trade_pct, r.silent) for r in rules] == [
        ("4h", 1, 0.01, False),
        ("1h", 2, 0.0075, False),
        ("15m", 3, 0.005, True),
    ]
    assert rules[2].require_htf_alignment == ["1h", "4h"]
    assert t2.macro_sr_timeframes == ["1d", "1w"]
    assert t2.macro_pivot_left == 4
    assert t2.macro_pivot_right == 4
    assert t2.require_ema200_warmup is True
    assert t2.allowed_setup_types == ["B_BREAK_RETEST", "A_DOUBLE", "A_SINGLE"]
    assert t2.initial_equity_usd == pytest.approx(10_000.0)
    assert t2.all_sync_timeframes() == ["15m", "1h", "4h", "1d", "1w"]
    # Backward compatibility: global StrategyConfig default stays False for Phase 2 tests.
    assert StrategyConfig().require_ema200_warmup is False

    # Reject non-higher HTF alignment
    with pytest.raises(ValueError, match="strictly higher"):
        Track2TimeframeRule(
            timeframe="1h",
            priority=1,
            risk_per_trade_pct=0.01,
            min_sl_pct=0.005,
            require_htf_alignment=["1h"],
        )

    # Reject duplicate priority
    with pytest.raises(ValueError, match="Duplicate priority"):
        Track2Config(
            execution_timeframes=[
                Track2TimeframeRule(
                    timeframe="4h", priority=1, risk_per_trade_pct=0.01, min_sl_pct=0.005
                ),
                Track2TimeframeRule(
                    timeframe="1h", priority=1, risk_per_trade_pct=0.0075, min_sl_pct=0.005
                ),
            ]
        )


# ---------------------------------------------------------------------------
# 2. Variable OKX funding validation (ZEC 4h / 1h) & pagination
# ---------------------------------------------------------------------------


class _FakeWindowedFundingExchange:
    """Mock CCXT exchange that ignores bare ``until`` and supports ``since`` + ``until``."""

    has: ClassVar[dict[str, bool]] = {"fetchFundingRateHistory": True}

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = sorted(rows, key=lambda r: int(r["timestamp"]))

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
        _ = symbol
        until = (params or {}).get("until")
        if since is None:
            # Deliberately ignore bare `until` to trigger windowed `since`+`until` fallback.
            return self._rows[-limit:]
        filtered = [
            r
            for r in self._rows
            if int(r["timestamp"]) >= int(since)
            and (until is None or int(r["timestamp"]) <= int(until))
        ]
        return filtered[:limit]


@pytest.mark.asyncio
async def test_zec_variable_funding_validation_pagination_and_accrual() -> None:
    t0 = datetime(2026, 10, 1, 0, 0, tzinfo=UTC)

    # Pure 4h ZEC funding (valid)
    ts_4h = [t0 + timedelta(hours=4 * i) for i in range(18)]
    df_4h = _make_funding_df(ts_4h, rates=0.00015)
    rep_4h = validate_funding_dataframe(df_4h)
    assert rep_4h.is_valid
    assert rep_4h.observed_intervals_hours == [4]
    assert infer_funding_interval_hours(df_4h) == 4

    # Pure 1h extreme-rate ZEC funding (valid)
    ts_1h = [t0 + timedelta(hours=i) for i in range(24)]
    df_1h = _make_funding_df(ts_1h, rates=-0.0012)
    rep_1h = validate_funding_dataframe(df_1h)
    assert rep_1h.is_valid
    assert rep_1h.observed_intervals_hours == [1]
    assert infer_funding_interval_hours(df_1h) == 1

    # Pure 2h funding (valid)
    ts_2h = [t0 + timedelta(hours=2 * i) for i in range(12)]
    rep_2h = validate_funding_dataframe(_make_funding_df(ts_2h))
    assert rep_2h.is_valid
    assert rep_2h.observed_intervals_hours == [2]

    # Dynamic OKX regime switch: 8h -> 4h -> 1h -> 4h -> 8h with +/- 20s jitter (valid)
    steps_h = [8, 8, 4, 4, 1, 1, 1, 1, 4, 4, 8]
    mixed_ts = [t0]
    for i, sh in enumerate(steps_h):
        jitter = timedelta(seconds=20 if i % 2 == 0 else -15)
        mixed_ts.append(mixed_ts[-1] + timedelta(hours=sh) + (jitter if i == 2 else timedelta(0)))
    # Re-align subsequent timestamp back onto grid within tolerance
    mixed_ts_clean = [t0]
    for sh in steps_h:
        mixed_ts_clean.append(mixed_ts_clean[-1] + timedelta(hours=sh))
    mixed_ts_clean[3] = mixed_ts_clean[3] + timedelta(seconds=25)
    rep_mixed = validate_funding_dataframe(_make_funding_df(mixed_ts_clean))
    assert rep_mixed.is_valid
    assert rep_mixed.observed_intervals_hours == [1, 4, 8]

    # Invalid non-divisor intervals (3h, 5h, 6h, 7h, 90m) MUST fail
    for bad_minutes in (90, 180, 300, 360, 420):
        bad_ts = [t0, t0 + timedelta(hours=8), t0 + timedelta(hours=8, minutes=bad_minutes)]
        bad_rep = validate_funding_dataframe(_make_funding_df(bad_ts))
        assert not bad_rep.is_valid, f"Expected interval {bad_minutes}m to fail validation"

    # Real 4h gap (drop 3 records -> 16h jump -> missing_bars == 3)
    gapped_4h = df_4h.drop(index=[4, 5, 6]).reset_index(drop=True)
    gap_rep = validate_funding_dataframe(gapped_4h)
    assert not gap_rep.is_valid
    assert len(gap_rep.gaps) == 1
    assert gap_rep.gaps[0].missing_bars == 3

    # Backward-compat 8h gap (drop 2 records -> 24h jump -> missing_bars == 2)
    ts_8h = [t0 + timedelta(hours=8 * i) for i in range(6)]
    df_8h = _make_funding_df(ts_8h, symbol="BTC/USDT:USDT")
    gap_8h = validate_funding_dataframe(df_8h.drop(index=[1, 2]).reset_index(drop=True))
    assert not gap_8h.is_valid
    assert gap_8h.gaps[0].missing_bars == 2

    # Duplicates, NaN, unsorted still fail
    dup_df = pd.concat([df_4h, df_4h.iloc[[0]]], ignore_index=True)
    assert not validate_funding_dataframe(dup_df).is_valid
    nan_df = df_4h.copy()
    nan_df.loc[2, "funding_rate"] = float("nan")
    assert not validate_funding_dataframe(nan_df).is_valid
    assert not validate_funding_dataframe(df_4h.iloc[::-1].reset_index(drop=True)).is_valid

    # Windowed backward pagination over mixed 4h -> 1h ZEC history skips 0 records
    t_start_ms = int(t0.timestamp() * 1000)
    rows: list[dict[str, Any]] = []
    cur = t_start_ms
    for _ in range(40):
        rows.append({"timestamp": cur, "fundingRate": 0.0001})
        cur += 4 * 3_600_000
    for _ in range(55):
        rows.append({"timestamp": cur, "fundingRate": 0.0005})
        cur += 1 * 3_600_000
    now_utc = datetime.fromtimestamp((cur + 3_600_000) / 1000, tz=UTC)
    client = CCXTExchangeClient(
        exchange_id="okx",
        options=ExchangeOptions(funding_batch_limit=25),
        exchange_instance=_FakeWindowedFundingExchange(rows),
    )
    fetched = await client.fetch_funding_rates("ZEC/USDT:USDT", limit=200, now_utc=now_utc)
    assert len(fetched) == 95
    assert validate_funding_dataframe(fetched).is_valid

    # FundingSchedule.accrue with step_hours=4 reports honest missing count on 12h trade
    sched = FundingSchedule.from_dataframe(
        _make_funding_df(
            [t0 + timedelta(hours=4), t0 + timedelta(hours=12)],
            rates=[0.001, 0.002],
        )
    )
    entry_ns = int(pd.Timestamp(t0).as_unit("ns").value)
    exit_ns = int(pd.Timestamp(t0 + timedelta(hours=12)).as_unit("ns").value)
    pnl, exp, matched, missing = sched.accrue(
        direction=Direction.LONG,
        entry_ns=entry_ns,
        exit_ns=exit_ns,
        entry_notional_usd=1_000.0,
        runner_notional_usd=500.0,
        tp1_hit=False,
        tp1_ns=None,
        step_hours=4,
    )
    assert pnl == pytest.approx(-3.0, abs=1e-12)
    assert (exp, matched, missing) == (3, 2, 1)


# ---------------------------------------------------------------------------
# 3 & 4. Causal 1D/1W macro S/R zones + ZEC short 1W history
# ---------------------------------------------------------------------------


def _build_macro_wave(start_utc: datetime, tf_minutes: int, n_bars: int) -> pd.DataFrame:
    """Create OHLCV containing clean left=4, right=4 swing high & swing low pivots."""
    closes: list[float] = []
    highs: list[float] = []
    lows: list[float] = []
    for i in range(n_bars):
        base = 100.0 + 15.0 * np.sin(i * 0.45)
        closes.append(float(base))
        highs.append(float(base + 2.0))
        lows.append(float(base - 2.0))
    # Inject unmistakable swing high at index 8 (confirmed at index 12 with right=4)
    if n_bars > 8:
        highs[8] = 160.0
        closes[8] = 155.0
        lows[8] = 150.0
    # Inject unmistakable swing low at index 16 (confirmed at index 20 with right=4)
    if n_bars > 16:
        lows[16] = 55.0
        closes[16] = 60.0
        highs[16] = 65.0
    return _make_ohlcv_from_closes(
        start_utc=start_utc,
        tf_minutes=tf_minutes,
        highs=highs,
        lows=lows,
        closes=closes,
    )


def test_causal_macro_sr_zero_lookahead_and_pivot_confirmation_delay() -> None:
    t0 = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)  # Monday
    df_1d = _build_macro_wave(t0, tf_minutes=1440, n_bars=40)
    df_1w = _build_macro_wave(t0 - timedelta(weeks=30), tf_minutes=10_080, n_bars=36)

    # Swing high at index 8 (closes t0 + 9d) MUST be invisible at bar 11 (p+3 -> t0 + 12d)
    # and MUST become visible at bar 12 (p+4 -> t0 + 13d).
    before_conf = t0 + timedelta(days=12)
    at_conf = t0 + timedelta(days=13)
    ctx_before = compute_macro_sr_context(
        reference_price=110.0,
        as_of_time_utc=before_conf,
        df_1d=df_1d,
        df_1w=None,
        pivot_left=4,
        pivot_right=4,
    )
    ctx_at = compute_macro_sr_context(
        reference_price=110.0,
        as_of_time_utc=at_conf,
        df_1d=df_1d,
        df_1w=None,
        pivot_left=4,
        pivot_right=4,
    )
    assert ctx_before.nearest_resistance_1d is None or ctx_before.nearest_resistance_1d.price_high != pytest.approx(160.0)
    assert ctx_at.nearest_resistance_1d is not None
    assert ctx_at.nearest_resistance_1d.price_center == pytest.approx(160.0)

    # Zero look-ahead test: mutate & append extreme future 1d and 1w bars after cutoff
    cutoff = t0 + timedelta(days=25)
    base_ctx = compute_macro_sr_context(
        reference_price=105.0,
        as_of_time_utc=cutoff,
        df_1d=df_1d,
        df_1w=df_1w,
        pivot_left=4,
        pivot_right=4,
    )

    mut_1d = df_1d.copy()
    future_1d_mask = mut_1d["close_time"] > pd.Timestamp(cutoff)
    mut_1d.loc[future_1d_mask, "high"] = 999.0
    mut_1d.loc[future_1d_mask, "low"] = 1.0
    mut_1d.loc[future_1d_mask, "close"] = 500.0
    extra_1d = _make_trend_ohlcv(
        start_utc=t0 + timedelta(days=40), count=15, tf_minutes=1440, start_price=500.0, step=20.0
    )
    mut_1d = pd.concat([mut_1d, extra_1d], ignore_index=True)

    mut_1w = df_1w.copy()
    future_1w_mask = mut_1w["close_time"] > pd.Timestamp(cutoff)
    mut_1w.loc[future_1w_mask, "high"] = 2_000.0
    mut_1w.loc[future_1w_mask, "low"] = 0.5
    mut_1w.loc[future_1w_mask, "close"] = 1_500.0

    mut_ctx = compute_macro_sr_context(
        reference_price=105.0,
        as_of_time_utc=cutoff,
        df_1d=mut_1d,
        df_1w=mut_1w,
        pivot_left=4,
        pivot_right=4,
    )
    assert base_ctx.to_metadata_dict() == mut_ctx.to_metadata_dict()

    # Batch attach_macro_sr_to_ltf also exhibits 0% look-ahead across 4h candles <= cutoff
    ltf_4h = _make_trend_ohlcv(start_utc=t0, count=150, tf_minutes=240, start_price=100.0, step=0.05)
    a_base = attach_macro_sr_to_ltf(ltf_4h, ltf_timeframe="4h", df_1d=df_1d, df_1w=df_1w)
    a_mut = attach_macro_sr_to_ltf(ltf_4h, ltf_timeframe="4h", df_1d=mut_1d, df_1w=mut_1w)
    pd.testing.assert_frame_equal(a_base, a_mut)

    # Unclosed HTF bar must raise ValueError
    unclosed = df_1d.copy()
    unclosed.loc[len(unclosed) - 1, "is_closed"] = False
    with pytest.raises(ValueError, match="unclosed"):
        compute_macro_sr_context(reference_price=100.0, as_of_time_utc=cutoff, df_1d=unclosed)


def test_macro_sr_short_1w_history_zec_graceful_fallback() -> None:
    t0 = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    df_1d = _build_macro_wave(t0, tf_minutes=1440, n_bars=30)
    as_of = t0 + timedelta(days=30)

    # 0 weekly bars (None / empty)
    c0 = compute_macro_sr_context(reference_price=100.0, as_of_time_utc=as_of, df_1d=df_1d, df_1w=None)
    assert c0.limited_1w_history is True
    assert c0.zones_1w_count == 0
    assert "1w ltd" in c0.format_compact()

    # 5 weekly bars (< left + right + 1 = 9)
    w5 = _build_macro_wave(as_of - timedelta(weeks=5), tf_minutes=10_080, n_bars=5)
    c5 = compute_macro_sr_context(reference_price=100.0, as_of_time_utc=as_of, df_1d=df_1d, df_1w=w5)
    assert c5.limited_1w_history is True
    assert c5.zones_1w_count == 0

    # 11 weekly bars (9..13: pivot exists, ATR(14) is NaN -> causal mean TR fallback)
    w11 = _make_ohlcv_from_closes(
        start_utc=as_of - timedelta(weeks=11),
        tf_minutes=10_080,
        highs=[50, 52, 54, 56, 80, 58, 55, 53, 51, 50, 49],
        lows=[46, 48, 50, 52, 70, 52, 50, 48, 46, 45, 44],
        closes=[48, 50, 52, 54, 75, 55, 52, 50, 48, 47, 46],
    )
    c11 = compute_macro_sr_context(reference_price=50.0, as_of_time_utc=as_of, df_1d=df_1d, df_1w=w11)
    assert c11.limited_1w_history is True
    assert c11.nearest_resistance_1w is not None
    assert c11.nearest_resistance_1w.price_center == pytest.approx(80.0)

    # 24 weekly bars (>= 14) -> full history flag
    w24 = _build_macro_wave(as_of - timedelta(weeks=24), tf_minutes=10_080, n_bars=24)
    c24 = compute_macro_sr_context(reference_price=100.0, as_of_time_utc=as_of, df_1d=df_1d, df_1w=w24)
    assert c24.limited_1w_history is False
    assert "1w ltd" not in c24.format_compact()


# ---------------------------------------------------------------------------
# 5. Opt-in EMA-200 warmup guard in StrategyEngine
# ---------------------------------------------------------------------------


def test_strategy_engine_ema200_warmup_guard_opt_in() -> None:
    t0 = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    df = _make_trend_ohlcv(start_utc=t0, count=70, tf_minutes=15, start_price=1000.0, step=3.5, spread=6.0)
    feat = compute_timeframe_features(df)
    up = float(feat["band_upper"].iloc[-1])
    lo = float(feat["band_lower"].iloc[-1])
    retest = pd.DataFrame(
        [
            {
                "timestamp": df["timestamp"].iloc[-1] + timedelta(minutes=15),
                "close_time": df["timestamp"].iloc[-1] + timedelta(minutes=30),
                "open": up + 1.0,
                "high": up + 3.0,
                "low": (up + lo) / 2.0,
                "close": up + 2.0,
                "volume": 100.0,
                "is_closed": True,
            }
        ]
    )
    retest["timestamp"] = pd.to_datetime(retest["timestamp"], utc=True)
    retest["close_time"] = pd.to_datetime(retest["close_time"], utc=True)
    df = pd.concat([df, retest], ignore_index=True)

    # Default (require_ema200_warmup=False) preserves backward compatibility
    legacy_sigs = StrategyEngine().evaluate_closed_bars(
        symbol="BTC/USDT:USDT", entry_tf="15m", entry_df=df
    )
    assert len(legacy_sigs) >= 1

    # Track 2 setting (require_ema200_warmup=True) suppresses all NaN ema_200 bars (< 200)
    guarded_sigs = StrategyEngine(
        strategy_config=StrategyConfig(require_ema200_warmup=True)
    ).evaluate_closed_bars(symbol="BTC/USDT:USDT", entry_tf="15m", entry_df=df)
    assert guarded_sigs == []


# ---------------------------------------------------------------------------
# 6. Priority ladder (4h > 1h > 15m) & concurrency guard
# ---------------------------------------------------------------------------


def _seed_aligned_parquet(
    settings: Settings,
    symbol: str,
    *,
    as_of_utc: datetime,
    step_15m: float = 0.2,
    step_1h: float = 0.5,
    step_4h: float = 1.0,
    base_price: float = 100.0,
    include_1w: bool = True,
) -> None:
    """Write closed 15m/1h/4h/1d/(1w) Parquet frames all ending exactly at ``as_of_utc``."""
    for tf, mins, cnt, step in (
        ("15m", 15, 60, step_15m),
        ("1h", 60, 60, step_1h),
        ("4h", 240, 60, step_4h),
    ):
        start = as_of_utc - timedelta(minutes=mins * cnt)
        start_px = base_price - step * (cnt - 1)
        if start_px <= 5.0:
            start_px = base_price + abs(step) * cnt
        df = _make_trend_ohlcv(
            start_utc=start, count=cnt, tf_minutes=mins, start_price=start_px, step=step, spread=1.0
        )
        upsert_ohlcv(df, settings.data_dir, settings.exchange_id, symbol, tf)

    d_start = as_of_utc.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=30)
    upsert_ohlcv(
        _build_macro_wave(d_start, tf_minutes=1440, n_bars=30),
        settings.data_dir,
        settings.exchange_id,
        symbol,
        "1d",
    )
    if include_1w:
        w_start = d_start - timedelta(weeks=24)
        upsert_ohlcv(
            _build_macro_wave(w_start, tf_minutes=10_080, n_bars=24),
            settings.data_dir,
            settings.exchange_id,
            symbol,
            "1w",
        )


@pytest.mark.asyncio
async def test_priority_ladder_4h_beats_1h_and_15m_and_open_1h_blocks_15m(tmp_path: Path) -> None:
    as_of = datetime(2026, 11, 10, 4, 0, tzinfo=UTC)
    settings = _make_test_settings(
        tmp_path,
        symbols=["BTC/USDT:USDT", "ETH/USDT:USDT", "ZEC/USDT:USDT"],
        send_daily_heartbeat=False,
    )
    for sym in settings.track2.symbols:
        _seed_aligned_parquet(settings, sym, as_of_utc=as_of, include_1w=(sym != "ZEC/USDT:USDT"))

    db_path = tmp_path / "bot_state.db"
    overrides = {
        # Simultaneous 4h + 1h + 15m on BTC -> ONLY 4h fills!
        ("BTC/USDT:USDT", "4h"): [
            _make_confirmed_signal(symbol="BTC/USDT:USDT", entry_tf="4h", close_time_utc=as_of)
        ],
        ("BTC/USDT:USDT", "1h"): [
            _make_confirmed_signal(symbol="BTC/USDT:USDT", entry_tf="1h", close_time_utc=as_of)
        ],
        ("BTC/USDT:USDT", "15m"): [
            _make_confirmed_signal(symbol="BTC/USDT:USDT", entry_tf="15m", close_time_utc=as_of)
        ],
        # Simultaneous 1h + 15m on ETH -> ONLY 1h fills!
        ("ETH/USDT:USDT", "1h"): [
            _make_confirmed_signal(symbol="ETH/USDT:USDT", entry_tf="1h", close_time_utc=as_of)
        ],
        ("ETH/USDT:USDT", "15m"): [
            _make_confirmed_signal(symbol="ETH/USDT:USDT", entry_tf="15m", close_time_utc=as_of)
        ],
        # Single 1h on ZEC -> opens 1h now; later 15m must be blocked!
        ("ZEC/USDT:USDT", "1h"): [
            _make_confirmed_signal(symbol="ZEC/USDT:USDT", entry_tf="1h", close_time_utc=as_of)
        ],
    }

    buf = io.StringIO()
    notifier = TelegramNotifier(config=settings.telegram, output_stream=buf)
    res1 = await run_track2_cycle(
        settings,
        as_of_utc=as_of,
        dry_run=True,
        offline=True,
        db_path=db_path,
        notifier=notifier,
        signal_overrides=overrides,
    )
    assert res1.entries_opened == 3
    assert res1.skipped_concurrent == 3
    assert len(res1.alerts_emitted) == 3  # zero alert spam for skipped lower TFs

    with StateDB(db_path) as db:
        btc_pos = db.get_open_position("mwhalekiller_scanner_v1", "BTC/USDT:USDT")
        eth_pos = db.get_open_position("mwhalekiller_scanner_v1", "ETH/USDT:USDT")
        zec_pos = db.get_open_position("mwhalekiller_scanner_v1", "ZEC/USDT:USDT")
        assert btc_pos is not None and btc_pos.timeframe == "4h"
        assert btc_pos.effective_risk_pct == pytest.approx(0.01)
        assert btc_pos.priority_rank == 1
        assert eth_pos is not None and eth_pos.timeframe == "1h"
        assert eth_pos.effective_risk_pct == pytest.approx(0.0075)
        assert eth_pos.priority_rank == 2
        assert zec_pos is not None and zec_pos.timeframe == "1h"

        sigs = db.list_signals("mwhalekiller_scanner_v1")
        outcomes = {(s.symbol, s.timeframe): s.outcome for s in sigs}
        assert outcomes[("BTC/USDT:USDT", "4h")] == OUTCOME_FILLED
        assert outcomes[("BTC/USDT:USDT", "1h")] == OUTCOME_SKIPPED_CONCURRENT
        assert outcomes[("BTC/USDT:USDT", "15m")] == OUTCOME_SKIPPED_CONCURRENT
        assert outcomes[("ETH/USDT:USDT", "1h")] == OUTCOME_FILLED
        assert outcomes[("ETH/USDT:USDT", "15m")] == OUTCOME_SKIPPED_CONCURRENT
        assert outcomes[("ZEC/USDT:USDT", "1h")] == OUTCOME_FILLED

        # ZEC signal metadata must explicitly flag limited_1w_history=True
        zec_sig = next(s for s in sigs if s.symbol == "ZEC/USDT:USDT")
        zec_meta = json.loads(zec_sig.metadata_json or "{}")
        assert zec_meta["macro_sr"]["limited_1w_history"] is True

    # Repeat identical cycle -> 100% idempotent (0 opened, 0 skipped, 0 alerts)
    res_dup = await run_track2_cycle(
        settings,
        as_of_utc=as_of,
        dry_run=True,
        offline=True,
        db_path=db_path,
        notifier=notifier,
        signal_overrides=overrides,
    )
    assert res_dup.entries_opened == 0
    assert res_dup.signals_skipped == 0
    assert len(res_dup.alerts_emitted) == 0

    # Advance 15m (04:15 UTC): open ZEC 1h position MUST block new 15m ZEC signal!
    as_of_next = as_of + timedelta(minutes=15)
    bar_next = _make_ohlcv_from_closes(
        start_utc=as_of,
        tf_minutes=15,
        highs=[101.0],
        lows=[99.0],
        closes=[100.5],
        opens=[100.0],
    )
    upsert_ohlcv(bar_next, settings.data_dir, settings.exchange_id, "ZEC/USDT:USDT", "15m")
    res2 = await run_track2_cycle(
        settings,
        as_of_utc=as_of_next,
        dry_run=True,
        offline=True,
        db_path=db_path,
        notifier=notifier,
        signal_overrides={
            ("ZEC/USDT:USDT", "15m"): [
                _make_confirmed_signal(
                    symbol="ZEC/USDT:USDT", entry_tf="15m", close_time_utc=as_of_next
                )
            ]
        },
    )
    assert res2.entries_opened == 0
    assert res2.skipped_concurrent == 1
    assert len(res2.alerts_emitted) == 0


# ---------------------------------------------------------------------------
# 7. 15m HTF alignment veto + disable_notification=True + inline buttons
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_15m_htf_alignment_veto_and_silent_telegram_payload(tmp_path: Path) -> None:
    as_of = datetime(2026, 11, 11, 4, 0, tzinfo=UTC)
    settings = _make_test_settings(
        tmp_path,
        symbols=["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"],
        telegram_enabled=True,
        send_daily_heartbeat=False,
    )
    # BTC: 1h bullish, 4h BEARISH -> 15m LONG MUST be vetoed (SKIPPED_HTF_MISALIGNED)
    _seed_aligned_parquet(settings, "BTC/USDT:USDT", as_of_utc=as_of, step_1h=0.5, step_4h=-1.0)
    # ETH: BOTH 1h & 4h bullish -> 15m LONG MUST fill silently (disable_notification=True)
    _seed_aligned_parquet(settings, "ETH/USDT:USDT", as_of_utc=as_of, step_1h=0.5, step_4h=1.0)
    # SOL: 4h bullish -> 4h LONG fills with normal (non-silent) notification
    _seed_aligned_parquet(settings, "SOL/USDT:USDT", as_of_utc=as_of, step_1h=0.5, step_4h=1.0)

    captured_calls: list[tuple[str, dict[str, Any]]] = []
    msg_counter = 100

    def fake_transport(url: str, payload: dict[str, Any], timeout: float) -> tuple[int, str]:
        nonlocal msg_counter
        _ = timeout
        msg_counter += 1
        captured_calls.append((url, payload))
        return 200, json.dumps({"ok": True, "result": {"message_id": msg_counter}})

    notifier = TelegramNotifier(
        config=settings.telegram,
        token="123456:SECRET_TEST_TOKEN",
        chat_id="99887766",
        transport=fake_transport,
    )
    db_path = tmp_path / "bot_state.db"
    res = await run_track2_cycle(
        settings,
        as_of_utc=as_of,
        dry_run=False,
        offline=True,
        db_path=db_path,
        notifier=notifier,
        signal_overrides={
            ("BTC/USDT:USDT", "15m"): [
                _make_confirmed_signal(symbol="BTC/USDT:USDT", entry_tf="15m", close_time_utc=as_of)
            ],
            ("ETH/USDT:USDT", "15m"): [
                _make_confirmed_signal(symbol="ETH/USDT:USDT", entry_tf="15m", close_time_utc=as_of)
            ],
            ("SOL/USDT:USDT", "4h"): [
                _make_confirmed_signal(symbol="SOL/USDT:USDT", entry_tf="4h", close_time_utc=as_of)
            ],
        },
    )
    assert res.entries_opened == 2
    assert res.skipped_htf_misaligned == 1
    assert res.alerts_sent == 2
    assert len(captured_calls) == 2

    # First alert is SOL 4h (priority 1, normal notification)
    sol_payload = captured_calls[0][1]
    assert "SOL/USDT (4h)" in sol_payload["text"]
    assert sol_payload.get("disable_notification") is not True
    assert "LOW PRIO" not in sol_payload["text"]

    # Second alert is ETH 15m (priority 3, SILENT + inline buttons)
    eth_payload = captured_calls[1][1]
    assert "ETH/USDT (15m)" in eth_payload["text"]
    assert eth_payload.get("disable_notification") is True
    assert "LOW PRIO · 15m" in eth_payload["text"]
    assert "[PAPER | Track 2" in eth_payload["text"]
    assert "Macro:" in eth_payload["text"]
    kb = eth_payload["reply_markup"]["inline_keyboard"]
    assert len(kb) == 1 and len(kb[0]) == 2
    btn_taken, btn_skipped = kb[0]
    assert btn_taken["callback_data"].startswith("t2:TAKEN:")
    assert btn_skipped["callback_data"].startswith("t2:SKIPPED:")
    assert len(btn_taken["callback_data"].encode("utf-8")) <= 64
    assert len(btn_skipped["callback_data"].encode("utf-8")) <= 64

    with StateDB(db_path) as db:
        btc_sig = next(
            s for s in db.list_signals("mwhalekiller_scanner_v1") if s.symbol == "BTC/USDT:USDT"
        )
        assert btc_sig.outcome == OUTCOME_SKIPPED_HTF_MISALIGNED
        eth_pos = db.get_open_position("mwhalekiller_scanner_v1", "ETH/USDT:USDT")
        assert eth_pos is not None
        assert eth_pos.effective_risk_pct == pytest.approx(0.005)
        assert eth_pos.telegram_message_id == 102

    # Verify min_sl_pct floor skips too-tight 15m SL (< 0.35%)
    tight_db = tmp_path / "tight.db"
    res_tight = await run_track2_cycle(
        settings,
        as_of_utc=as_of,
        dry_run=True,
        offline=True,
        db_path=tight_db,
        notifier=TelegramNotifier(config=TelegramConfig(enabled=False), output_stream=io.StringIO()),
        signal_overrides={
            ("ETH/USDT:USDT", "15m"): [
                _make_confirmed_signal(
                    symbol="ETH/USDT:USDT",
                    entry_tf="15m",
                    close_time_utc=as_of,
                    entry_price=100.0,
                    sl_price=99.80,  # 0.20% < 0.35% floor
                    tp1_price=102.0,
                    tp2_price=104.0,
                )
            ]
        },
    )
    assert res_tight.entries_opened == 0
    with StateDB(tight_db) as db:
        s = db.list_signals("mwhalekiller_scanner_v1")[0]
        assert s.outcome == OUTCOME_SKIPPED_MIN_SL_FLOOR


# ---------------------------------------------------------------------------
# 8. Chronological management: pessimistic SL, TP1 50% + BE, 4h funding, PnL identity
# ---------------------------------------------------------------------------


class _FakeReadOnlyOpenPriceClient(ExchangeClient):
    """Minimal read-only stub returning deterministic ``open[i+1]`` without network."""

    def __init__(self, open_prices: dict[tuple[str, str], float]) -> None:
        self._open_prices = open_prices

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        since: int | None = None,
        limit: int = 1_000,
        now_utc: datetime | None = None,
        before_ts_ms: int | None = None,
    ) -> pd.DataFrame:
        _ = (symbol, timeframe, since, limit, now_utc, before_ts_ms)
        return pd.DataFrame(
            columns=["timestamp", "close_time", "open", "high", "low", "close", "volume", "is_closed"]
        )

    async def fetch_funding_rates(
        self,
        symbol: str,
        since: int | None = None,
        limit: int = 1_000,
        now_utc: datetime | None = None,
        before_ts_ms: int | None = None,
    ) -> pd.DataFrame:
        _ = (symbol, since, limit, now_utc, before_ts_ms)
        return pd.DataFrame(columns=["timestamp", "symbol", "funding_rate"])

    async def fetch_open_candle_open_price(
        self,
        symbol: str,
        timeframe: str,
        expected_open_ts_ms: int,
    ) -> float | None:
        _ = expected_open_ts_ms
        return self._open_prices.get((symbol, timeframe))

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_position_management_pessimistic_sl_and_tp1_be_tp2_funding_parity(
    tmp_path: Path,
) -> None:
    t0 = datetime(2026, 11, 12, 0, 0, tzinfo=UTC)
    settings = _make_test_settings(
        tmp_path,
        symbols=["ZEC/USDT:USDT", "BTC/USDT:USDT"],
        send_daily_heartbeat=False,
    )
    _seed_aligned_parquet(settings, "ZEC/USDT:USDT", as_of_utc=t0, base_price=100.0)
    _seed_aligned_parquet(settings, "BTC/USDT:USDT", as_of_utc=t0, base_price=100.0)

    # Seed 4h ZEC funding events at 04:00 (+0.001, pre-TP1 100% notional) and 08:00 (+0.002, post-TP1 50%)
    upsert_funding_rates(
        _make_funding_df(
            [t0 + timedelta(hours=4), t0 + timedelta(hours=8)],
            rates=[0.001, 0.002],
            symbol="ZEC/USDT:USDT",
        ),
        settings.data_dir,
        settings.exchange_id,
        "ZEC/USDT:USDT",
    )

    db_path = tmp_path / "lifecycle.db"
    fake_client = _FakeReadOnlyOpenPriceClient(
        {("ZEC/USDT:USDT", "4h"): 100.0, ("BTC/USDT:USDT", "1h"): 100.0}
    )
    buf = io.StringIO()
    notifier = TelegramNotifier(config=settings.telegram, output_stream=buf)

    # Cycle 1 (00:00 UTC): open ZEC 4h LONG (SL=95, TP1=110, TP2=120) and BTC 1h LONG (SL=95, TP1=110)
    r1 = await run_track2_cycle(
        settings,
        as_of_utc=t0,
        dry_run=True,
        offline=False,
        db_path=db_path,
        exchange_client=fake_client,
        notifier=notifier,
        signal_overrides={
            ("ZEC/USDT:USDT", "4h"): [
                _make_confirmed_signal(
                    symbol="ZEC/USDT:USDT",
                    entry_tf="4h",
                    close_time_utc=t0,
                    entry_price=100.0,
                    sl_price=95.0,
                    tp1_price=110.0,
                    tp2_price=120.0,
                )
            ],
            ("BTC/USDT:USDT", "1h"): [
                _make_confirmed_signal(
                    symbol="BTC/USDT:USDT",
                    entry_tf="1h",
                    close_time_utc=t0,
                    entry_price=100.0,
                    sl_price=95.0,
                    tp1_price=110.0,
                    tp2_price=120.0,
                )
            ],
        },
    )
    assert r1.entries_opened == 2

    # BTC 15m bar at 00:00..00:15 hits BOTH SL (94) and TP1 (112) -> MUST close as SL (pessimistic)
    upsert_ohlcv(
        _make_ohlcv_from_closes(
            start_utc=t0, tf_minutes=15, opens=[100.0], highs=[112.0], lows=[94.0], closes=[111.0]
        ),
        settings.data_dir,
        settings.exchange_id,
        "BTC/USDT:USDT",
        "15m",
    )

    # ZEC 15m bar at 04:00..04:15 stays safe; 04:15..04:30 hits TP1 (111) AND also dips to 99 (< BE)
    # -> must take TP1 partial on 04:30 bar and NOT trigger BE on that same bar!
    zec_bars_1 = _make_ohlcv_from_closes(
        start_utc=t0,
        tf_minutes=15,
        opens=[100.0] * 18,
        highs=[102.0] * 17 + [111.0],
        lows=[99.0] * 17 + [99.0],
        closes=[101.0] * 17 + [109.0],
    )
    upsert_ohlcv(zec_bars_1, settings.data_dir, settings.exchange_id, "ZEC/USDT:USDT", "15m")

    t_mid = t0 + timedelta(hours=4, minutes=30)
    r2 = await run_track2_cycle(
        settings,
        as_of_utc=t_mid,
        dry_run=True,
        offline=True,
        db_path=db_path,
        notifier=notifier,
        signal_overrides={},
    )
    assert r2.positions_closed == 1  # BTC stopped out
    assert r2.tp1_partials == 1  # ZEC took 50% TP1 partial -> BE

    with StateDB(db_path) as db:
        btc_trade = db.list_trades("mwhalekiller_scanner_v1")[0]
        assert btc_trade.symbol == "BTC/USDT:USDT"
        assert btc_trade.exit_reason == "SL"
        zec_pos = db.get_open_position("mwhalekiller_scanner_v1", "ZEC/USDT:USDT")
        assert zec_pos is not None
        assert zec_pos.tp1_hit is True
        assert zec_pos.fill_source == "NEXT_BAR_OPEN"
        assert zec_pos.be_stop_price is not None and zec_pos.active_stop == pytest.approx(
            zec_pos.be_stop_price
        )
        zec_notional = zec_pos.notional_usd

    # Restart simulation: append ZEC 15m bars up to 08:15; final bar hits TP2 (121)
    n_more = 15  # 04:30..08:15
    zec_bars_2 = _make_ohlcv_from_closes(
        start_utc=t_mid,
        tf_minutes=15,
        opens=[108.0] * n_more,
        highs=[112.0] * (n_more - 1) + [121.0],
        lows=[105.0] * n_more,
        closes=[109.0] * (n_more - 1) + [120.5],
    )
    upsert_ohlcv(zec_bars_2, settings.data_dir, settings.exchange_id, "ZEC/USDT:USDT", "15m")

    t_end = t_mid + timedelta(minutes=15 * n_more)
    r3 = await run_track2_cycle(
        settings,
        as_of_utc=t_end,
        dry_run=True,
        offline=True,
        db_path=db_path,
        notifier=notifier,
        signal_overrides={},
    )
    assert r3.positions_closed == 1
    assert r3.open_positions_count == 0

    with StateDB(db_path) as db:
        trades = db.list_trades("mwhalekiller_scanner_v1")
        assert len(trades) == 2
        zec_trade = next(t for t in trades if t.symbol == "ZEC/USDT:USDT")
        assert zec_trade.exit_reason == "TP1_THEN_TP2"
        assert zec_trade.tp1_hit is True
        # Exact funding: 04:00 at 100% notional (-0.001) + 08:00 at 50% notional (-0.002)
        expected_funding = -zec_notional * 0.001 - (zec_notional * 0.5) * 0.002
        assert zec_trade.funding_pnl_usd == pytest.approx(expected_funding, abs=1e-9)
        assert zec_trade.funding_events_matched == 2
        # Exact portfolio realized equity identity <= 1e-9
        total_net = sum(t.net_pnl_usd for t in trades)
        assert r3.realized_equity_usd == pytest.approx(10_000.0 + total_net, abs=1e-9)


# ---------------------------------------------------------------------------
# 9. SQLite schema migration v1 -> v2 & strategy_id isolation
# ---------------------------------------------------------------------------


def test_sqlite_v1_to_v2_migration_and_strategy_id_isolation(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v1.db"
    # Build genuine Phase 5A user_version=1 schema without v2 columns
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy_id TEXT NOT NULL,
            signal_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            signal_bar_close_time_utc TEXT NOT NULL,
            direction TEXT NOT NULL,
            close_price REAL NOT NULL,
            donchian_level REAL,
            atr_14 REAL,
            initial_sl REAL NOT NULL,
            macro_regime INTEGER,
            outcome TEXT NOT NULL,
            fill_source TEXT,
            metadata_json TEXT,
            created_at_utc TEXT NOT NULL,
            UNIQUE(strategy_id, symbol, timeframe, signal_bar_close_time_utc)
        );
        CREATE TABLE paper_positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy_id TEXT NOT NULL,
            signal_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            direction TEXT NOT NULL,
            exit_mode TEXT NOT NULL,
            entry_lookback INTEGER NOT NULL,
            atr_sl_mult REAL NOT NULL,
            macro_ema_period INTEGER NOT NULL,
            signal_bar_close_time_utc TEXT NOT NULL,
            entry_time_utc TEXT NOT NULL,
            signal_close_price REAL NOT NULL,
            entry_price REAL NOT NULL,
            fill_price REAL NOT NULL,
            fill_source TEXT NOT NULL,
            initial_sl REAL NOT NULL,
            active_stop REAL NOT NULL,
            trailing_activated INTEGER NOT NULL DEFAULT 0,
            highest_high REAL,
            lowest_low REAL,
            equity_at_entry_usd REAL NOT NULL,
            effective_risk_pct REAL NOT NULL,
            initial_risk_usd REAL NOT NULL,
            notional_usd REAL NOT NULL,
            qty REAL NOT NULL,
            effective_leverage REAL NOT NULL,
            leverage_capped INTEGER NOT NULL DEFAULT 0,
            entry_fee_usd REAL NOT NULL,
            entry_slippage_usd REAL NOT NULL,
            accrued_funding_usd REAL NOT NULL DEFAULT 0.0,
            funding_events_expected INTEGER NOT NULL DEFAULT 0,
            funding_events_matched INTEGER NOT NULL DEFAULT 0,
            funding_events_missing INTEGER NOT NULL DEFAULT 0,
            last_managed_bar_close_utc TEXT NOT NULL,
            opened_at_utc TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL,
            UNIQUE(strategy_id, symbol),
            UNIQUE(strategy_id, signal_id)
        );
        CREATE TABLE paper_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy_id TEXT NOT NULL,
            signal_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            direction TEXT NOT NULL,
            exit_mode TEXT NOT NULL,
            entry_lookback INTEGER NOT NULL,
            atr_sl_mult REAL NOT NULL,
            macro_ema_period INTEGER NOT NULL,
            signal_bar_close_time_utc TEXT NOT NULL,
            entry_time_utc TEXT NOT NULL,
            exit_time_utc TEXT NOT NULL,
            hold_hours REAL NOT NULL,
            signal_close_price REAL NOT NULL,
            entry_price REAL NOT NULL,
            fill_price REAL NOT NULL,
            fill_source TEXT NOT NULL,
            initial_sl REAL NOT NULL,
            final_stop REAL NOT NULL,
            raw_exit_price REAL NOT NULL,
            exit_fill_price REAL NOT NULL,
            equity_at_entry_usd REAL NOT NULL,
            effective_risk_pct REAL NOT NULL,
            initial_risk_usd REAL NOT NULL,
            notional_usd REAL NOT NULL,
            qty REAL NOT NULL,
            effective_leverage REAL NOT NULL,
            leverage_capped INTEGER NOT NULL DEFAULT 0,
            exit_reason TEXT NOT NULL,
            gross_pnl_usd REAL NOT NULL,
            slippage_usd REAL NOT NULL,
            fees_usd REAL NOT NULL,
            funding_pnl_usd REAL NOT NULL,
            net_pnl_usd REAL NOT NULL,
            r_multiple REAL NOT NULL,
            equity_after_exit_usd REAL NOT NULL,
            funding_events_expected INTEGER NOT NULL DEFAULT 0,
            funding_events_matched INTEGER NOT NULL DEFAULT 0,
            funding_events_missing INTEGER NOT NULL DEFAULT 0,
            closed_at_utc TEXT NOT NULL,
            UNIQUE(strategy_id, signal_id)
        );
        CREATE TABLE equity_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy_id TEXT NOT NULL,
            timestamp_utc TEXT NOT NULL,
            event_type TEXT NOT NULL CHECK (event_type IN ('INIT', 'EXIT', 'CYCLE')),
            realized_equity_usd REAL NOT NULL,
            unrealized_pnl_usd REAL NOT NULL DEFAULT 0.0,
            total_equity_usd REAL NOT NULL,
            peak_realized_equity_usd REAL NOT NULL,
            drawdown_pct REAL NOT NULL DEFAULT 0.0,
            cumulative_r REAL NOT NULL DEFAULT 0.0,
            open_positions_count INTEGER NOT NULL DEFAULT 0,
            open_risk_usd REAL NOT NULL DEFAULT 0.0,
            open_risk_pct REAL NOT NULL DEFAULT 0.0,
            symbol TEXT,
            signal_id TEXT,
            created_at_utc TEXT NOT NULL
        );
        CREATE TABLE runner_state (
            strategy_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            last_processed_close_time_utc TEXT,
            realized_equity_usd REAL,
            peak_realized_equity_usd REAL,
            cumulative_r REAL,
            last_run_at_utc TEXT NOT NULL,
            PRIMARY KEY (strategy_id, symbol, timeframe)
        );
        INSERT INTO paper_positions (
            strategy_id, signal_id, symbol, timeframe, direction, exit_mode,
            entry_lookback, atr_sl_mult, macro_ema_period,
            signal_bar_close_time_utc, entry_time_utc,
            signal_close_price, entry_price, fill_price, fill_source,
            initial_sl, active_stop, equity_at_entry_usd, effective_risk_pct,
            initial_risk_usd, notional_usd, qty, effective_leverage,
            entry_fee_usd, entry_slippage_usd, last_managed_bar_close_utc,
            opened_at_utc, updated_at_utc
        ) VALUES (
            'trend_breakout_v1', 'BTCUSDT_1D_LONG_20261201T0000', 'BTC/USDT:USDT', '1d', 'LONG',
            'donchian_half', 40, 3.0, 200,
            '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z',
            90000.0, 90100.0, 90118.0, 'NEXT_BAR_OPEN',
            84000.0, 84000.0, 10000.0, 0.01,
            100.0, 1500.0, 0.0166, 0.15,
            0.75, 0.30, '2026-12-01T00:00:00Z',
            '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z'
        );
        PRAGMA user_version = 1;
        """
    )
    conn.commit()
    conn.close()

    ts = datetime(2026, 12, 2, 4, 0, tzinfo=UTC)
    with StateDB(db_path) as db:
        assert db.schema_version() == SCHEMA_VERSION == 2
        t1_pos = db.get_open_position("trend_breakout_v1", "BTC/USDT:USDT")
        assert t1_pos is not None
        assert t1_pos.entry_price == pytest.approx(90_100.0)
        assert t1_pos.user_decision == USER_DECISION_UNREVIEWED

        # Full strategy_id isolation: Track 2 opens BTC/USDT:USDT simultaneously without conflict
        t2_pos = PaperPositionRecord(
            strategy_id="mwhalekiller_scanner_v1",
            signal_id="BTCUSDT_4H_SHORT_20261202T0400",
            symbol="BTC/USDT:USDT",
            timeframe="4h",
            direction="SHORT",
            exit_mode="mwhalekiller_tp1_be_runner",
            entry_lookback=0,
            atr_sl_mult=0.0,
            macro_ema_period=200,
            signal_bar_close_time_utc=ts,
            entry_time_utc=ts,
            signal_close_price=91_000.0,
            entry_price=91_000.0,
            fill_price=90_981.8,
            fill_source="NEXT_BAR_OPEN",
            initial_sl=93_000.0,
            active_stop=93_000.0,
            trailing_activated=False,
            highest_high=None,
            lowest_low=None,
            equity_at_entry_usd=10_000.0,
            effective_risk_pct=0.01,
            initial_risk_usd=100.0,
            notional_usd=4_500.0,
            qty=0.0494,
            effective_leverage=0.45,
            leverage_capped=False,
            entry_fee_usd=2.25,
            entry_slippage_usd=0.90,
            last_managed_bar_close_utc=ts,
            setup_type="B_BREAK_RETEST",
            priority_rank=1,
            tp1_price=87_000.0,
            tp2_price=84_000.0,
        )
        db.insert_open_position(t2_pos)
        assert len(db.list_open_positions("trend_breakout_v1")) == 1
        assert len(db.list_open_positions("mwhalekiller_scanner_v1")) == 1

        # Second Track 2 position on SAME symbol (different TF) blocked by UNIQUE(strategy_id, symbol)
        t2_dup = PaperPositionRecord(**{**t2_pos.__dict__, "timeframe": "15m", "signal_id": "BTCUSDT_15M_SHORT_20261202T0400"})
        with pytest.raises(sqlite3.IntegrityError):
            db.insert_open_position(t2_dup)

        # Updating Track 2 review decision never touches Track 1A
        db.set_signal_user_decision("mwhalekiller_scanner_v1", t2_pos.signal_id, "TAKEN")
        assert db.get_open_position("mwhalekiller_scanner_v1", "BTC/USDT:USDT").user_decision == "TAKEN"  # type: ignore[union-attr]
        assert db.get_open_position("trend_breakout_v1", "BTC/USDT:USDT").user_decision == "UNREVIEWED"  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# 10. TAKEN / SKIPPED callback tagging, isolation, breakdown & token redaction
# ---------------------------------------------------------------------------


def test_telegram_callback_tagging_and_review_breakdown_and_redaction(tmp_path: Path) -> None:
    assert parse_review_callback_data("t2:TAKEN:ZECUSDT_4H_LONG_20261201T0400") == (
        "TAKEN",
        "ZECUSDT_4H_LONG_20261201T0400",
    )
    assert parse_review_callback_data("t2:S:BTCUSDT_15M_SHORT_20261201T0415") == (
        "SKIPPED",
        "BTCUSDT_15M_SHORT_20261201T0415",
    )
    assert parse_review_callback_data("other:TAKEN:abc") is None
    assert parse_review_callback_data("t2:MAYBE:abc") is None

    # Compact fallback when signal_id makes full prefix > 64 bytes
    long_id = "A" * 56  # len("t2:SKIPPED:" + long_id) == 67 -> falls back to "t2:S:" (61 <= 64)
    mk = build_review_reply_markup(long_id)
    assert mk["inline_keyboard"][0][1]["callback_data"] == f"t2:S:{long_id}"

    ts1 = datetime(2026, 12, 1, 4, 0, tzinfo=UTC)
    ts2 = datetime(2026, 12, 2, 4, 0, tzinfo=UTC)
    ts3 = datetime(2026, 12, 3, 4, 0, tzinfo=UTC)
    db_path = tmp_path / "tags.db"
    sig_taken = "ZECUSDT_4H_LONG_20261201T0400"
    sig_skipped = "BTCUSDT_1H_SHORT_20261202T0400"
    sig_unrev = "SOLUSDT_15M_LONG_20261203T0400"

    def _trade(sig_id: str, sym: str, tf: str, t: datetime, net_pnl: float, r_mult: float) -> PaperTradeRecord:
        return PaperTradeRecord(
            strategy_id="mwhalekiller_scanner_v1",
            signal_id=sig_id,
            symbol=sym,
            timeframe=tf,
            direction="LONG",
            exit_mode="mwhalekiller_tp1_be_runner",
            entry_lookback=0,
            atr_sl_mult=0.0,
            macro_ema_period=200,
            signal_bar_close_time_utc=t,
            entry_time_utc=t,
            exit_time_utc=t + timedelta(hours=4),
            hold_hours=4.0,
            signal_close_price=100.0,
            entry_price=100.0,
            fill_price=100.02,
            fill_source="NEXT_BAR_OPEN",
            initial_sl=95.0,
            final_stop=95.0,
            raw_exit_price=110.0 if net_pnl > 0 else 95.0,
            exit_fill_price=110.0 if net_pnl > 0 else 94.98,
            equity_at_entry_usd=10_000.0,
            effective_risk_pct=0.01,
            initial_risk_usd=100.0,
            notional_usd=1_950.0,
            qty=19.5,
            effective_leverage=0.195,
            leverage_capped=False,
            exit_reason="TP1_THEN_TP2" if net_pnl > 0 else "SL",
            gross_pnl_usd=net_pnl + 2.0,
            slippage_usd=0.5,
            fees_usd=1.5,
            funding_pnl_usd=0.0,
            net_pnl_usd=net_pnl,
            r_multiple=r_mult,
            equity_after_exit_usd=10_000.0 + net_pnl,
            setup_type="B_BREAK_RETEST",
            priority_rank=1,
        )

    with StateDB(db_path) as db:
        for sid, sym, tf, t in (
            (sig_taken, "ZEC/USDT:USDT", "4h", ts1),
            (sig_skipped, "BTC/USDT:USDT", "1h", ts2),
            (sig_unrev, "SOL/USDT:USDT", "15m", ts3),
        ):
            db.insert_signal(
                SignalRecord(
                    strategy_id="mwhalekiller_scanner_v1",
                    signal_id=sid,
                    symbol=sym,
                    timeframe=tf,
                    signal_bar_close_time_utc=t,
                    direction="LONG",
                    close_price=100.0,
                    initial_sl=95.0,
                    outcome=OUTCOME_FILLED,
                    setup_type="B_BREAK_RETEST",
                )
            )
        # Seed Track 1A signal with unrelated strategy_id
        db.insert_signal(
            SignalRecord(
                strategy_id="trend_breakout_v1",
                signal_id=sig_taken,  # even identical ID stays isolated!
                symbol="ZEC/USDT:USDT",
                timeframe="1d",
                signal_bar_close_time_utc=ts1,
                direction="LONG",
                close_price=100.0,
                initial_sl=90.0,
                outcome=OUTCOME_FILLED,
            )
        )
        db.insert_trade(_trade(sig_taken, "ZEC/USDT:USDT", "4h", ts1, net_pnl=250.0, r_mult=2.5))
        db.insert_trade(_trade(sig_skipped, "BTC/USDT:USDT", "1h", ts2, net_pnl=-100.0, r_mult=-1.0))
        db.insert_trade(_trade(sig_unrev, "SOL/USDT:USDT", "15m", ts3, net_pnl=50.0, r_mult=0.5))

        answered_ids: list[str] = []
        seen_offsets: list[int | None] = []

        def mock_transport(url: str, payload: dict[str, Any], timeout: float) -> tuple[int, str]:
            _ = timeout
            if url.endswith("/getUpdates"):
                off = payload.get("offset")
                seen_offsets.append(off)
                if off is not None and int(off) >= 505:
                    return 200, json.dumps({"ok": True, "result": []})
                return 200, json.dumps(
                    {
                        "ok": True,
                        "result": [
                            {
                                "update_id": 501,
                                "callback_query": {
                                    "id": "cb1",
                                    "data": f"t2:TAKEN:{sig_taken}",
                                    "message": {"message_id": 11, "chat": {"id": 424242}},
                                },
                            },
                            {
                                "update_id": 502,
                                "callback_query": {
                                    "id": "cb_bad_chat",
                                    "data": f"t2:SKIPPED:{sig_taken}",
                                    "message": {"message_id": 11, "chat": {"id": 999999}},
                                },
                            },
                            {
                                "update_id": 503,
                                "callback_query": {
                                    "id": "cb2",
                                    "data": f"t2:SKIPPED:{sig_skipped}",
                                    "message": {"message_id": 12, "chat": {"id": 424242}},
                                },
                            },
                            {
                                "update_id": 504,
                                "callback_query": {
                                    "id": "cb_unmatched",
                                    "data": "t2:TAKEN:DOES_NOT_EXIST",
                                    "message": {"message_id": 13, "chat": {"id": 424242}},
                                },
                            },
                        ],
                    }
                )
            if url.endswith("/answerCallbackQuery"):
                answered_ids.append(str(payload["callback_query_id"]))
                return 200, json.dumps({"ok": True, "result": True})
            raise AssertionError(f"Unexpected URL: {url}")

        notifier = TelegramNotifier(
            config=TelegramConfig(enabled=True),
            token="999:SUPER_SECRET_TOKEN",
            chat_id="424242",
            transport=mock_transport,
        )
        sync1 = sync_telegram_review_tags(db, notifier, strategy_id="mwhalekiller_scanner_v1")
        assert sync1.updates_fetched == 4
        assert sync1.callbacks_applied == 2
        assert sync1.callbacks_ignored == 1  # unauthorized chat rejected
        assert sync1.callbacks_unmatched == 1
        assert sync1.next_offset == 505
        assert db.get_telegram_update_offset() == 505
        assert "cb_bad_chat" not in answered_ids
        assert "cb1" in answered_ids and "cb2" in answered_ids

        # Second poll passes offset=505 -> idempotent 0 updates
        sync2 = sync_telegram_review_tags(db, notifier, strategy_id="mwhalekiller_scanner_v1")
        assert sync2.updates_fetched == 0
        assert seen_offsets == [None, 505]

        # Track 1A signal remained UNREVIEWED despite identical signal_id
        t1_sig = db.list_signals("trend_breakout_v1")[0]
        assert t1_sig.user_decision == USER_DECISION_UNREVIEWED

        # Split performance breakdown
        bd = db.get_review_breakdown("mwhalekiller_scanner_v1")
        assert bd["ALL"]["closed_count"] == 3
        assert bd["ALL"]["net_pnl_usd"] == pytest.approx(200.0)
        assert bd["TAKEN"]["closed_count"] == 1
        assert bd["TAKEN"]["net_pnl_usd"] == pytest.approx(250.0)
        assert bd["SKIPPED"]["closed_count"] == 1
        assert bd["SKIPPED"]["net_pnl_usd"] == pytest.approx(-100.0)
        assert bd["UNREVIEWED"]["closed_count"] == 1
        assert bd["UNREVIEWED"]["net_pnl_usd"] == pytest.approx(50.0)

        status_text = format_track2_status(db, Track2Config())
        assert "All Auto-Paper" in status_text
        assert "TAKEN-only" in status_text
        assert "SKIPPED-only" in status_text
        assert USER_DECISION_TAKEN in status_text
        assert USER_DECISION_SKIPPED in status_text

        # Token redaction on mocked getUpdates HTTP error
        secret = "777:LEAK_ME_NOT_XYZ"
        err_notifier = TelegramNotifier(
            config=TelegramConfig(enabled=True),
            token=secret,
            chat_id="424242",
            transport=lambda u, p, t: (500, f"failed calling {secret}"),
        )
        err_res = sync_telegram_review_tags(db, err_notifier, strategy_id="mwhalekiller_scanner_v1")
        assert err_res.error is not None
        assert secret not in err_res.error
        assert "[REDACTED]" in err_res.error

    # Verify Track 1A alert format stays untouched when Track 2 optional fields are None
    t1_ev = AlertEvent(
        strategy_id="trend_breakout_v1",
        event_type=AlertEventType.ENTRY_CONFIRMED,
        timestamp_utc=ts1,
        timeframe="1d",
        symbol="BTC/USDT:USDT",
        direction="LONG",
        entry_price=50_000.0,
        fill_price=50_010.0,
        fill_source="NEXT_BAR_OPEN",
        initial_sl=45_000.0,
        risk_usd=100.0,
        risk_pct=0.01,
        notional_usd=1_000.0,
        effective_leverage=0.10,
        open_positions_count=1,
        open_risk_pct=1.0,
    )
    t1_msg = format_alert_message(t1_ev, html_mode=False)
    assert "Setup:" not in t1_msg
    assert "TP1:" not in t1_msg
    assert "Macro:" not in t1_msg
    assert "LOW PRIO" not in t1_msg


# ---------------------------------------------------------------------------
# 11. Heartbeat throttling (max 1x/UTC day) & CLI smoke tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_daily_heartbeat_throttled_once_per_day_and_cli_smoke(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    t0 = datetime(2026, 11, 15, 0, 15, tzinfo=UTC)
    settings = _make_test_settings(tmp_path, symbols=["BTC/USDT:USDT"], send_daily_heartbeat=True)
    _seed_aligned_parquet(settings, "BTC/USDT:USDT", as_of_utc=t0)
    db_path = tmp_path / "hb.db"
    notifier = TelegramNotifier(config=settings.telegram, output_stream=io.StringIO())

    r1 = await run_track2_cycle(
        settings,
        as_of_utc=t0,
        dry_run=True,
        offline=True,
        db_path=db_path,
        notifier=notifier,
        signal_overrides={},
    )
    assert sum(1 for a in r1.alerts_emitted if a.event_type is AlertEventType.DAILY_HEARTBEAT) == 1

    # Same UTC day 15 minutes later -> NO second heartbeat!
    t1 = t0 + timedelta(minutes=15)
    upsert_ohlcv(
        _make_ohlcv_from_closes(start_utc=t0, tf_minutes=15, highs=[101.0], lows=[99.0], closes=[100.5]),
        settings.data_dir,
        settings.exchange_id,
        "BTC/USDT:USDT",
        "15m",
    )
    r2 = await run_track2_cycle(
        settings,
        as_of_utc=t1,
        dry_run=True,
        offline=True,
        db_path=db_path,
        notifier=notifier,
        signal_overrides={},
    )
    assert sum(1 for a in r2.alerts_emitted if a.event_type is AlertEventType.DAILY_HEARTBEAT) == 0

    # Next UTC day -> emits exactly 1 new heartbeat
    t2 = datetime(2026, 11, 16, 0, 0, tzinfo=UTC)
    upsert_ohlcv(
        _make_ohlcv_from_closes(
            start_utc=t2 - timedelta(minutes=15),
            tf_minutes=15,
            highs=[102.0],
            lows=[100.0],
            closes=[101.0],
        ),
        settings.data_dir,
        settings.exchange_id,
        "BTC/USDT:USDT",
        "15m",
    )
    r3 = await run_track2_cycle(
        settings,
        as_of_utc=t2,
        dry_run=True,
        offline=True,
        db_path=db_path,
        notifier=notifier,
        signal_overrides={},
    )
    assert sum(1 for a in r3.alerts_emitted if a.event_type is AlertEventType.DAILY_HEARTBEAT) == 1

    # CLI smoke test (--status & --offline --poll-tags)
    rc_poll = track2_cli_main(["--offline", "--poll-tags", "--db", str(db_path)])
    assert rc_poll == 0
    rc_status = track2_cli_main(["--status", "--db", str(db_path)])
    assert rc_status == 0
    out = capsys.readouterr().out
    assert "tag poll skipped" in out
    assert "Track 2 Paper Portfolio (mwhalekiller_scanner_v1)" in out
    assert "All Auto-Paper" in out


@pytest.mark.asyncio
async def test_post_tp1_pessimistic_be_before_tp2_and_entry_tf_only_band_exit(
    tmp_path: Path,
) -> None:
    """Post-TP1 runner checks BE_STOP before TP2 and evaluates band invalidation ONLY on entry_tf."""
    t0 = datetime(2026, 11, 20, 0, 0, tzinfo=UTC)
    settings = _make_test_settings(
        tmp_path,
        symbols=["BTC/USDT:USDT", "ETH/USDT:USDT"],
        send_daily_heartbeat=False,
    )
    _seed_aligned_parquet(settings, "BTC/USDT:USDT", as_of_utc=t0, base_price=100.0)
    _seed_aligned_parquet(settings, "ETH/USDT:USDT", as_of_utc=t0, base_price=100.0)
    db_path = tmp_path / "runner_exits.db"
    notifier = TelegramNotifier(config=settings.telegram, output_stream=io.StringIO())

    # Open both as 4h LONG at t0 (SL=80, TP1=110, TP2=130)
    await run_track2_cycle(
        settings,
        as_of_utc=t0,
        dry_run=True,
        offline=True,
        db_path=db_path,
        notifier=notifier,
        signal_overrides={
            ("BTC/USDT:USDT", "4h"): [
                _make_confirmed_signal(
                    symbol="BTC/USDT:USDT",
                    entry_tf="4h",
                    close_time_utc=t0,
                    entry_price=100.0,
                    sl_price=80.0,
                    tp1_price=110.0,
                    tp2_price=130.0,
                )
            ],
            ("ETH/USDT:USDT", "4h"): [
                _make_confirmed_signal(
                    symbol="ETH/USDT:USDT",
                    entry_tf="4h",
                    close_time_utc=t0,
                    entry_price=100.0,
                    sl_price=80.0,
                    tp1_price=110.0,
                    tp2_price=130.0,
                )
            ],
        },
    )

    # Bar 1 (00:15): both hit TP1 (112) -> BE stop around 100.14
    for sym in ("BTC/USDT:USDT", "ETH/USDT:USDT"):
        upsert_ohlcv(
            _make_ohlcv_from_closes(
                start_utc=t0, tf_minutes=15, opens=[100.0], highs=[112.0], lows=[99.0], closes=[111.0]
            ),
            settings.data_dir,
            settings.exchange_id,
            sym,
            "15m",
        )
    # Bar 2 (00:30): BTC hits BOTH BE (99) and TP2 (132) -> MUST close as TP1_THEN_BE (pessimistic)
    upsert_ohlcv(
        _make_ohlcv_from_closes(
            start_utc=t0 + timedelta(minutes=15),
            tf_minutes=15,
            opens=[111.0],
            highs=[132.0],
            lows=[99.0],
            closes=[131.0],
        ),
        settings.data_dir,
        settings.exchange_id,
        "BTC/USDT:USDT",
        "15m",
    )
    # ETH: drop 15m close to 101.0 (above BE ~100.14, but below ETH 15m band? irrelevant for 4h runner!)
    upsert_ohlcv(
        _make_ohlcv_from_closes(
            start_utc=t0 + timedelta(minutes=15),
            tf_minutes=15,
            opens=[111.0],
            highs=[111.5],
            lows=[101.0],
            closes=[101.0],
        ),
        settings.data_dir,
        settings.exchange_id,
        "ETH/USDT:USDT",
        "15m",
    )
    await run_track2_cycle(
        settings,
        as_of_utc=t0 + timedelta(minutes=30),
        dry_run=True,
        offline=True,
        db_path=db_path,
        notifier=notifier,
        signal_overrides={},
    )
    with StateDB(db_path) as db:
        btc_trades = [t for t in db.list_trades("mwhalekiller_scanner_v1") if t.symbol == "BTC/USDT:USDT"]
        assert len(btc_trades) == 1
        assert btc_trades[0].exit_reason == "TP1_THEN_BE"
        # ETH 4h runner MUST still be open (no 4h bar closed yet!)
        assert db.get_open_position("mwhalekiller_scanner_v1", "ETH/USDT:USDT") is not None

    # Force a closed 4h bar at 04:00 whose close sits strictly below 4h band_lower while > BE stop
    eth_4h = pd.read_parquet(
        settings.data_dir / "okx" / "ETH_USDT_USDT" / "4h.parquet", engine="pyarrow"
    )
    # Raise a temporary rally then close at 105 (while setting low > 100.2 so BE isn't hit)
    # Use a fresh DB for a clean 4h band-invalidation close check:
    with StateDB(db_path) as db:
        eth_pos = db.get_open_position("mwhalekiller_scanner_v1", "ETH/USDT:USDT")
        assert eth_pos is not None
        eth_pos.be_stop_price = 50.0  # keep BE far away so band invalidation is isolated
        eth_pos.active_stop = 50.0
        db.update_open_position(eth_pos)

    last_4h_close = pd.to_datetime(eth_4h["close_time"], utc=True).iloc[-1]
    assert last_4h_close == pd.Timestamp(t0)
    # Fill 15m bars from 00:30 to 04:00 staying above BE (50) and below TP2 (130)
    n_fill = 14
    upsert_ohlcv(
        _make_ohlcv_from_closes(
            start_utc=t0 + timedelta(minutes=30),
            tf_minutes=15,
            opens=[70.0] * n_fill,
            highs=[72.0] * n_fill,
            lows=[68.0] * n_fill,
            closes=[69.0] * n_fill,
        ),
        settings.data_dir,
        settings.exchange_id,
        "ETH/USDT:USDT",
        "15m",
    )
    upsert_ohlcv(
        _make_ohlcv_from_closes(
            start_utc=t0,
            tf_minutes=240,
            opens=[100.0],
            highs=[112.0],
            lows=[68.0],
            closes=[69.0],  # strictly below 4h band_lower (~85+) while above BE (50)
        ),
        settings.data_dir,
        settings.exchange_id,
        "ETH/USDT:USDT",
        "4h",
    )
    r_band = await run_track2_cycle(
        settings,
        as_of_utc=t0 + timedelta(hours=4),
        dry_run=True,
        offline=True,
        db_path=db_path,
        notifier=notifier,
        signal_overrides={},
    )
    assert r_band.positions_closed == 1
    with StateDB(db_path) as db:
        eth_trade = next(
            t for t in db.list_trades("mwhalekiller_scanner_v1") if t.symbol == "ETH/USDT:USDT"
        )
        assert eth_trade.exit_reason == "TP1_THEN_BAND_EXIT"
        assert eth_trade.exit_time_utc == t0 + timedelta(hours=4)


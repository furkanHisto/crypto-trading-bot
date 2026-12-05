"""Track 1A (``trend_breakout_v1``) — Parameter-lean causal multi-asset trend breakout engine.

Strictly isolated from the Phase 2 MWhalekiller ``StrategyEngine`` (``src/strategy/engine.py``).
Reuses shared infrastructure for ATR, Pine-seeded EMA, close-time MTF alignment,
fixed-fractional sizing, adverse slippage, 8-hour perpetual funding accrual, and
all-calendar-day annualized Sharpe/Sortino computation.

Core causality & accounting invariants:
  1. Closed-candle invariant: rejects any DataFrame containing ``is_closed == False``.
  2. Donchian channel uses strictly prior closed bars ``[i - N .. i - 1]`` (excludes bar ``i``).
  3. Zero warmup leak: zero signals while ``i < N``, ``atr_14`` is ``NaN``/``<= 0``, or
     causal macro ``1d`` EMA is ``NaN``.
  4. Signal on closed bar ``i`` enters strictly at ``open[i + 1]`` (never bar ``i``).
  5. Pessimistic intrabar stop resolution:
       - On fill bar ``j = i + 1``: only ``initial_sl`` is active; favorable spikes on ``j``
         cannot tighten the stop until bar ``j + 1``.
       - On bars ``b >= j + 1``: stop hit is checked against ``active_stop`` frozen at
         ``close[b - 1]`` BEFORE updating ``highest_high`` / ``lowest_low`` with bar ``b``.
       - Gap-aware exits: ``min(open[b], active_stop)`` (LONG) / ``max(open[b], active_stop)``
         (SHORT).
       - Monotonic ratchet: trailing stop NEVER widens.
  6. Exact PnL identity verified at runtime to ``1e-9``:
       ``net_pnl_usd == gross_pnl_usd - slippage_usd - fees_usd + funding_pnl_usd``
     with ``gross_pnl_usd`` computed strictly on un-slipped ``raw_entry`` / ``raw_exit``.
  7. Funding honesty: missing 8h funding events outside exchange retention are booked at
     ``0.0`` (never fabricated). Separate stress-test helper reports a conservative carry
     deduction without mutating trade records.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from src.backtest.metrics import compute_daily_returns_all_calendar_days
from src.backtest.schemas import EquityPoint
from src.backtest.simulator import (
    FundingSchedule,
    apply_adverse_slippage,
    compute_position_sizing,
)
from src.config import BacktestConfig, RiskConfig, timeframe_to_ms, timeframe_to_timedelta
from src.indicators.mwhalekiller import ta_ema_pine
from src.strategy.schemas import Direction, format_signal_id
from src.structure.features import compute_atr
from src.structure.mtf import align_htf_to_ltf, ensure_close_time_utc

STRATEGY_ID = "trend_breakout_v1"
FIXED_ATR_PERIOD = 14
DEFAULT_MACRO_TF = "1d"
LONG_MISSING_FUNDING_STRESS_RATE = 0.0001  # 0.01% per missing 8h event on LONGs
SHORT_MISSING_FUNDING_STRESS_RATE = 0.0  # 0.00% on SHORTs (conservative)
_PNL_IDENTITY_TOL = 1e-9

ExitMode = Literal["chandelier", "donchian_half"]

DEFAULT_GRID_LOOKBACKS: dict[str, tuple[int, ...]] = {
    "4h": (30, 60, 120),
    "1d": (20, 40, 60),
}
DEFAULT_GRID_ATR_MULTS: tuple[float, ...] = (2.0, 3.0, 4.0)

MEDIAN_PARAMS_BY_TF: dict[str, tuple[int, float]] = {
    "4h": (60, 3.0),
    "1d": (40, 3.0),
}

MIN_TRAIN_TRADES_BY_TF: dict[str, int] = {
    "4h": 15,
    "1d": 7,
}


class TrendBreakoutExitReason(StrEnum):
    """Deterministic exit classification for ``trend_breakout_v1``."""

    INITIAL_SL = "INITIAL_SL"
    TRAILING_SL = "TRAILING_SL"
    DONCHIAN_EXIT = "DONCHIAN_EXIT"
    END_OF_DATA = "END_OF_DATA"


class TrendBreakoutOrderOutcome(StrEnum):
    """Lifecycle outcome of every closed-bar breakout signal."""

    FILLED = "FILLED"
    SKIPPED_CONCURRENT = "SKIPPED_CONCURRENT"
    SKIPPED_GAP_PAST_SL = "SKIPPED_GAP_PAST_SL"
    SKIPPED_NO_NEXT_BAR = "SKIPPED_NO_NEXT_BAR"
    SKIPPED_INVALID_GEOMETRY = "SKIPPED_INVALID_GEOMETRY"
    SKIPPED_ZERO_EQUITY = "SKIPPED_ZERO_EQUITY"


class TrendBreakoutParams(BaseModel):
    """Parameter-lean configuration with at most 3 free parameters (``N``, ``k``, ``M``)."""

    model_config = {"frozen": True}

    entry_lookback: int = Field(..., ge=2, description="Donchian entry window N (bars i-N..i-1).")
    atr_sl_mult: float = Field(..., gt=0.0, description="Initial SL & Chandelier ATR multiple k.")
    macro_ema_period: int = Field(
        default=200,
        ge=2,
        description="Fixed causal 1d macro EMA regime period M.",
    )
    exit_mode: ExitMode = Field(
        default="chandelier",
        description="Structural trailing exit mode ('chandelier' or 'donchian_half').",
    )

    @property
    def exit_lookback(self) -> int:
        """Donchian exit-channel length ``max(5, N // 2)`` (zero extra free parameters)."""
        return max(5, self.entry_lookback // 2)

    @property
    def label(self) -> str:
        return f"N={self.entry_lookback},k={self.atr_sl_mult:g}"


class TrendBreakoutSignal(BaseModel):
    """Causal closed-candle breakout signal emitted at ``close_time_utc`` of bar ``i``."""

    strategy_id: str = STRATEGY_ID
    signal_id: str = Field(..., min_length=1)
    symbol: str = Field(..., min_length=1)
    entry_tf: str = Field(..., min_length=1)
    bar_idx: int = Field(..., ge=0)
    timestamp_utc: datetime
    direction: Direction
    close_price: float = Field(..., gt=0.0)
    donchian_level: float = Field(..., gt=0.0)
    atr_14: float = Field(..., gt=0.0)
    initial_sl_price: float = Field(..., gt=0.0)
    macro_regime: int = Field(..., ge=-1, le=1)
    params: TrendBreakoutParams


class TrendBreakoutOrderRecord(BaseModel):
    """Audit record capturing the outcome of every evaluated breakout signal."""

    strategy_id: str = STRATEGY_ID
    signal_id: str
    symbol: str
    entry_tf: str
    signal_time_utc: datetime
    direction: Direction
    outcome: TrendBreakoutOrderOutcome
    fold_idx: int | None = None


class TrendBreakoutTrade(BaseModel):
    """Complete audit record of a single closed ``trend_breakout_v1`` trade.

    Guarantees to float precision (``1e-9``):
        ``net_pnl_usd == gross_pnl_usd - slippage_usd - fees_usd + funding_pnl_usd``
    """

    strategy_id: str = STRATEGY_ID
    signal_id: str = Field(..., min_length=1)
    symbol: str = Field(..., min_length=1)
    entry_tf: str = Field(..., min_length=1)
    direction: Direction
    exit_mode: ExitMode
    entry_lookback: int = Field(..., ge=2)
    atr_sl_mult: float = Field(..., gt=0.0)
    macro_ema_period: int = Field(..., ge=2)
    fold_idx: int | None = None

    signal_bar_idx: int = Field(..., ge=0)
    signal_time_utc: datetime
    entry_bar_idx: int = Field(..., ge=0)
    entry_time_utc: datetime
    exit_bar_idx: int = Field(..., ge=0)
    exit_time_utc: datetime
    hold_hours: float = Field(..., ge=0.0)

    signal_close_price: float = Field(..., gt=0.0)
    raw_entry_price: float = Field(..., gt=0.0)
    entry_fill_price: float = Field(..., gt=0.0)
    initial_sl_price: float = Field(..., gt=0.0)
    final_stop_price: float = Field(..., gt=0.0)
    raw_exit_price: float = Field(..., gt=0.0)
    exit_fill_price: float = Field(..., gt=0.0)

    equity_at_entry_usd: float = Field(..., gt=0.0)
    effective_risk_pct: float = Field(..., gt=0.0, le=1.0)
    initial_risk_usd: float = Field(..., gt=0.0)
    entry_notional_usd: float = Field(..., ge=0.0)
    entry_qty: float = Field(..., ge=0.0)
    effective_leverage: float = Field(..., ge=0.0)
    leverage_capped: bool = False

    exit_reason: TrendBreakoutExitReason
    gross_pnl_usd: float
    slippage_usd: float = Field(..., ge=0.0)
    fees_usd: float = Field(..., ge=0.0)
    funding_pnl_usd: float
    net_pnl_usd: float
    r_multiple: float
    equity_after_exit_usd: float

    funding_events_expected: int = Field(default=0, ge=0)
    funding_events_matched: int = Field(default=0, ge=0)
    funding_events_missing: int = Field(default=0, ge=0)


class TrendBreakoutMetrics(BaseModel):
    """Portfolio or slice performance metrics for ``trend_breakout_v1``."""

    label: str
    strategy_id: str = STRATEGY_ID
    start_utc: datetime | None = None
    end_utc: datetime | None = None
    initial_equity_usd: float = Field(..., gt=0.0)
    final_equity_usd: float
    trades: int = Field(..., ge=0)
    win_rate: float = Field(..., ge=0.0, le=1.0)
    avg_win_r: float
    avg_loss_r: float
    expectancy_r: float
    total_r: float
    gross_profit_factor: float | None = None
    profit_factor: float | None = None
    net_pnl_usd: float
    net_pnl_pct: float
    total_gross_pnl_usd: float
    total_fees_usd: float = Field(..., ge=0.0)
    total_slippage_usd: float = Field(..., ge=0.0)
    total_funding_usd: float
    extra_stress_funding_usd: float = 0.0
    max_drawdown_pct: float = Field(..., ge=0.0)
    sharpe_ratio: float
    sortino_ratio: float
    max_losing_streak: int = Field(..., ge=0)
    avg_hold_hours: float = Field(..., ge=0.0)
    calendar_days: int = Field(default=0, ge=0)

    max_concurrent_open_positions: int = Field(default=0, ge=0)
    max_open_risk_pct: float = Field(default=0.0, ge=0.0)

    funding_events_expected: int = Field(default=0, ge=0)
    funding_events_matched: int = Field(default=0, ge=0)
    funding_events_missing: int = Field(default=0, ge=0)
    funding_coverage_pct: float | None = None

    eod_trades: int = Field(default=0, ge=0)
    exit_reason_counts: dict[str, int] = Field(default_factory=dict)
    order_outcome_counts: dict[str, int] = Field(default_factory=dict)


class TrendBreakoutResult(BaseModel):
    """Raw simulation output of ``simulate_trend_breakout_portfolio()``."""

    strategy_id: str = STRATEGY_ID
    entry_tf: str
    initial_equity_usd: float = Field(..., gt=0.0)
    final_equity_usd: float
    start_utc: datetime | None = None
    end_utc: datetime | None = None
    trades: list[TrendBreakoutTrade] = Field(default_factory=list)
    equity_curve: list[EquityPoint] = Field(default_factory=list)
    order_records: list[TrendBreakoutOrderRecord] = Field(default_factory=list)
    max_concurrent_open_positions: int = Field(default=0, ge=0)
    max_open_risk_pct: float = Field(default=0.0, ge=0.0)


@dataclass(frozen=True)
class WalkForwardFold:
    """Single chronological train / blind-test fold."""

    fold_idx: int
    train_start_utc: datetime
    train_end_utc: datetime
    test_start_utc: datetime
    test_end_utc: datetime

    @property
    def train_start_ns(self) -> int:
        return _dt_to_utc_ns(self.train_start_utc)

    @property
    def train_end_ns(self) -> int:
        return _dt_to_utc_ns(self.train_end_utc)

    @property
    def test_start_ns(self) -> int:
        return _dt_to_utc_ns(self.test_start_utc)

    @property
    def test_end_ns(self) -> int:
        return _dt_to_utc_ns(self.test_end_utc)


@dataclass(frozen=True)
class WalkForwardFoldDecision:
    """Selected frozen parameters and train diagnostics for one rolling fold."""

    fold: WalkForwardFold
    selected_params: TrendBreakoutParams
    train_metrics: TrendBreakoutMetrics
    fallback_used: bool
    grid_results: list[tuple[TrendBreakoutParams, TrendBreakoutMetrics]]


@dataclass
class WalkForwardReport:
    """Complete Rolling Walk-Forward output for a single timeframe."""

    entry_tf: str
    exit_mode: ExitMode
    macro_ema_period: int
    folds: list[WalkForwardFoldDecision]
    wf_result: TrendBreakoutResult
    wf_metrics: TrendBreakoutMetrics
    wf_stress_metrics: TrendBreakoutMetrics
    baseline_params: TrendBreakoutParams
    baseline_result: TrendBreakoutResult
    baseline_metrics: TrendBreakoutMetrics
    baseline_stress_metrics: TrendBreakoutMetrics


def _series_to_utc_ns(series: pd.Series) -> np.ndarray:
    if isinstance(series.dtype, pd.DatetimeTZDtype):
        utc_s = series.dt.tz_convert("UTC") if str(series.dt.tz) != "UTC" else series
    else:
        utc_s = pd.to_datetime(series, utc=True)
    return utc_s.dt.as_unit("ns").to_numpy(dtype=np.int64, copy=False)


def _dt_to_utc_ns(dt: datetime) -> int:
    ts = pd.Timestamp(dt)
    if ts.tzinfo is None:
        raise ValueError("Timestamp must be timezone-aware (UTC).")
    return int(ts.tz_convert("UTC").as_unit("ns").value)


def _ns_to_utc_dt(ns: int) -> datetime:
    return pd.Timestamp(ns, unit="ns", tz="UTC").to_pydatetime()


def _validate_closed_ohlcv(df: pd.DataFrame, label: str) -> None:
    required = {"timestamp", "open", "high", "low", "close", "volume"}
    missing = required.difference(df.columns)
    if missing:
        raise ValueError(f"{label} DataFrame missing required OHLCV columns: {sorted(missing)}")
    if "is_closed" in df.columns and len(df) > 0 and (~df["is_closed"].astype(bool)).any():
        raise ValueError(
            f"Closed-candle invariant violated in {label}: cannot process unclosed candles."
        )


def default_param_grid(
    entry_tf: str,
    *,
    exit_mode: ExitMode = "chandelier",
    macro_ema_period: int = 200,
) -> list[TrendBreakoutParams]:
    """Return the coarse 3x3 (9-combo) parameter grid for ``entry_tf``."""
    tf_norm = entry_tf.strip().lower()
    if tf_norm not in DEFAULT_GRID_LOOKBACKS:
        raise ValueError(
            f"No default Track 1A grid defined for timeframe '{entry_tf}'. "
            f"Expected one of {sorted(DEFAULT_GRID_LOOKBACKS)}."
        )
    return [
        TrendBreakoutParams(
            entry_lookback=n,
            atr_sl_mult=k,
            macro_ema_period=macro_ema_period,
            exit_mode=exit_mode,
        )
        for n in DEFAULT_GRID_LOOKBACKS[tf_norm]
        for k in DEFAULT_GRID_ATR_MULTS
    ]


def default_median_params(
    entry_tf: str,
    *,
    exit_mode: ExitMode = "chandelier",
    macro_ema_period: int = 200,
) -> TrendBreakoutParams:
    """Return the fixed unoptimized median control baseline for ``entry_tf``."""
    tf_norm = entry_tf.strip().lower()
    if tf_norm not in MEDIAN_PARAMS_BY_TF:
        raise ValueError(
            f"No default median baseline defined for timeframe '{entry_tf}'. "
            f"Expected one of {sorted(MEDIAN_PARAMS_BY_TF)}."
        )
    n, k = MEDIAN_PARAMS_BY_TF[tf_norm]
    return TrendBreakoutParams(
        entry_lookback=n,
        atr_sl_mult=k,
        macro_ema_period=macro_ema_period,
        exit_mode=exit_mode,
    )


def _compute_donchian_channel_arrays(
    highs: np.ndarray,
    lows: np.ndarray,
    entry_lookback: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Compute strictly causal Donchian entry and exit channel arrays.

    Returns:
      - ``donchian_high[i] = max(high[i - N .. i - 1])`` (excludes bar ``i``, ``NaN`` for ``i < N``)
      - ``donchian_low[i]  = min(low[i - N .. i - 1])``  (excludes bar ``i``, ``NaN`` for ``i < N``)
      - ``exit_low[b]      = min(low[b - M + 1 .. b])``  (known at ``close[b]``, active bar ``b+1``)
      - ``exit_high[b]     = max(high[b - M + 1 .. b])`` (known at ``close[b]``, active bar ``b+1``)
      where ``M = max(5, N // 2)``.
    """
    n_len = int(entry_lookback)
    m_len = max(5, n_len // 2)
    h_s = pd.Series(highs, dtype="float64")
    l_s = pd.Series(lows, dtype="float64")

    donchian_high = h_s.rolling(window=n_len, min_periods=n_len).max().shift(1).to_numpy(
        dtype=np.float64, copy=True
    )
    donchian_low = l_s.rolling(window=n_len, min_periods=n_len).min().shift(1).to_numpy(
        dtype=np.float64, copy=True
    )
    exit_low = l_s.rolling(window=m_len, min_periods=m_len).min().to_numpy(
        dtype=np.float64, copy=True
    )
    exit_high = h_s.rolling(window=m_len, min_periods=m_len).max().to_numpy(
        dtype=np.float64, copy=True
    )
    return donchian_high, donchian_low, exit_low, exit_high


def _align_macro_regime(
    entry_ready: pd.DataFrame,
    *,
    entry_tf: str,
    macro_df: pd.DataFrame | None,
    macro_tf: str,
    macro_ema_period: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, pd.Series]:
    """Compute causal macro ``close``, ``ema``, ``regime`` (``-1/0/+1``), and ``close_time_utc``."""
    tf_norm = entry_tf.strip().lower()
    macro_norm = macro_tf.strip().lower()
    entry_ms = timeframe_to_ms(tf_norm)
    macro_ms = timeframe_to_ms(macro_norm)
    n = len(entry_ready)

    if macro_ms < entry_ms:
        raise ValueError(
            f"macro_tf '{macro_norm}' must be >= entry_tf '{tf_norm}' to avoid look-ahead."
        )

    if n == 0:
        empty_f = np.empty(0, dtype=np.float64)
        empty_i = np.empty(0, dtype=np.int8)
        empty_t = pd.Series(dtype="datetime64[ns, UTC]")
        return empty_f, empty_f, empty_i, empty_t

    if macro_ms == entry_ms and macro_df is None:
        m_close = entry_ready["close"].to_numpy(dtype=np.float64, copy=True)
        m_ema = ta_ema_pine(entry_ready["close"].astype("float64"), macro_ema_period).to_numpy(
            dtype=np.float64, copy=True
        )
        m_close_time = entry_ready["close_time_utc"].copy()
    else:
        if macro_df is None:
            raise ValueError(
                f"macro_df ({macro_norm}) is required when entry_tf ('{tf_norm}') < macro_tf."
            )
        _validate_closed_ohlcv(macro_df, f"macro({macro_norm})")
        if macro_df.empty:
            nan_f = np.full(n, np.nan, dtype=np.float64)
            zeros = np.zeros(n, dtype=np.int8)
            nat_t = pd.Series(pd.NaT, index=entry_ready.index, dtype="datetime64[ns, UTC]")
            return nan_f, nan_f, zeros, nat_t

        m_ready = ensure_close_time_utc(macro_df, macro_norm)
        m_ready["macro_ema"] = ta_ema_pine(m_ready["close"].astype("float64"), macro_ema_period)

        if macro_ms > entry_ms:
            aligned = align_htf_to_ltf(
                entry_ready,
                m_ready,
                ltf_timeframe=tf_norm,
                htf_timeframe=macro_norm,
                columns=("close", "macro_ema"),
            )
            prefix = f"htf_{macro_norm}_"
            m_close = aligned[f"{prefix}close"].to_numpy(dtype=np.float64, copy=True)
            m_ema = aligned[f"{prefix}macro_ema"].to_numpy(dtype=np.float64, copy=True)
            m_close_time = aligned[f"{prefix}close_time_utc"].copy()
        else:
            subset = m_ready[["close_time_utc", "close", "macro_ema"]].rename(
                columns={
                    "close_time_utc": "macro_close_time_utc",
                    "close": "macro_close",
                }
            )
            aligned = pd.merge_asof(
                entry_ready,
                subset,
                left_on="close_time_utc",
                right_on="macro_close_time_utc",
                direction="backward",
                allow_exact_matches=True,
            )
            matched = aligned["macro_close_time_utc"].notna()
            if matched.any() and (
                aligned.loc[matched, "macro_close_time_utc"]
                > aligned.loc[matched, "close_time_utc"]
            ).any():
                raise AssertionError("Macro alignment causality violation detected.")
            m_close = aligned["macro_close"].to_numpy(dtype=np.float64, copy=True)
            m_ema = aligned["macro_ema"].to_numpy(dtype=np.float64, copy=True)
            m_close_time = aligned["macro_close_time_utc"].copy()

    regime = np.zeros(n, dtype=np.int8)
    valid = np.isfinite(m_close) & np.isfinite(m_ema)
    regime[valid & (m_close > m_ema)] = 1
    regime[valid & (m_close < m_ema)] = -1
    return m_close, m_ema, regime, m_close_time


def compute_trend_breakout_features(
    entry_df: pd.DataFrame,
    *,
    entry_tf: str,
    params: TrendBreakoutParams,
    macro_df: pd.DataFrame | None = None,
    macro_tf: str = DEFAULT_MACRO_TF,
) -> pd.DataFrame:
    """Compute strictly causal Donchian, Wilder ATR-14, and aligned macro EMA features."""
    _validate_closed_ohlcv(entry_df, f"entry({entry_tf})")
    tf_norm = entry_tf.strip().lower()
    out = ensure_close_time_utc(entry_df, tf_norm)
    if out.empty:
        for col in (
            "atr_14",
            "donchian_high",
            "donchian_low",
            "exit_donchian_low",
            "exit_donchian_high",
            "macro_close",
            "macro_ema",
        ):
            out[col] = pd.Series(dtype="float64")
        out["macro_regime"] = pd.Series(dtype="int8")
        out["macro_close_time_utc"] = pd.Series(dtype="datetime64[ns, UTC]")
        return out

    atr_14 = compute_atr(out, period=FIXED_ATR_PERIOD)
    highs = out["high"].to_numpy(dtype=np.float64, copy=False)
    lows = out["low"].to_numpy(dtype=np.float64, copy=False)
    dh, dl, ex_l, ex_h = _compute_donchian_channel_arrays(highs, lows, params.entry_lookback)
    m_close, m_ema, m_regime, m_close_time = _align_macro_regime(
        out,
        entry_tf=tf_norm,
        macro_df=macro_df,
        macro_tf=macro_tf,
        macro_ema_period=params.macro_ema_period,
    )

    out["atr_14"] = atr_14.to_numpy(dtype=np.float64, copy=True)
    out["donchian_high"] = dh
    out["donchian_low"] = dl
    out["exit_donchian_low"] = ex_l
    out["exit_donchian_high"] = ex_h
    out["macro_close"] = m_close
    out["macro_ema"] = m_ema
    out["macro_regime"] = m_regime
    out["macro_close_time_utc"] = m_close_time.to_numpy()
    return out


def generate_trend_breakout_signals(
    *,
    symbol: str,
    entry_tf: str,
    entry_df: pd.DataFrame,
    params: TrendBreakoutParams,
    macro_df: pd.DataFrame | None = None,
    macro_tf: str = DEFAULT_MACRO_TF,
) -> list[TrendBreakoutSignal]:
    """Evaluate all closed bars and emit causal ``TrendBreakoutSignal`` records."""
    tf_norm = entry_tf.strip().lower()
    feat = compute_trend_breakout_features(
        entry_df,
        entry_tf=tf_norm,
        params=params,
        macro_df=macro_df,
        macro_tf=macro_tf,
    )
    if feat.empty:
        return []

    close_ns = _series_to_utc_ns(feat["close_time_utc"])
    closes = feat["close"].to_numpy(dtype=np.float64, copy=False)
    dh = feat["donchian_high"].to_numpy(dtype=np.float64, copy=False)
    dl = feat["donchian_low"].to_numpy(dtype=np.float64, copy=False)
    atrs = feat["atr_14"].to_numpy(dtype=np.float64, copy=False)
    regimes = feat["macro_regime"].to_numpy(dtype=np.int8, copy=False)

    signals: list[TrendBreakoutSignal] = []
    k = float(params.atr_sl_mult)

    for i in range(len(feat)):
        atr = float(atrs[i])
        reg = int(regimes[i])
        hi_lvl = float(dh[i])
        lo_lvl = float(dl[i])
        c = float(closes[i])
        if (
            reg == 0
            or not (math.isfinite(atr) and atr > 0.0)
            or not (math.isfinite(hi_lvl) and math.isfinite(lo_lvl) and math.isfinite(c) and c > 0.0)
        ):
            continue

        if reg == 1 and c > hi_lvl:
            sl = c - k * atr
            if sl <= 0.0:
                continue
            dt_utc = _ns_to_utc_dt(int(close_ns[i]))
            signals.append(
                TrendBreakoutSignal(
                    signal_id=format_signal_id(symbol, tf_norm, Direction.LONG, dt_utc),
                    symbol=symbol,
                    entry_tf=tf_norm,
                    bar_idx=i,
                    timestamp_utc=dt_utc,
                    direction=Direction.LONG,
                    close_price=c,
                    donchian_level=hi_lvl,
                    atr_14=atr,
                    initial_sl_price=sl,
                    macro_regime=reg,
                    params=params,
                )
            )
        elif reg == -1 and c < lo_lvl:
            sl = c + k * atr
            dt_utc = _ns_to_utc_dt(int(close_ns[i]))
            signals.append(
                TrendBreakoutSignal(
                    signal_id=format_signal_id(symbol, tf_norm, Direction.SHORT, dt_utc),
                    symbol=symbol,
                    entry_tf=tf_norm,
                    bar_idx=i,
                    timestamp_utc=dt_utc,
                    direction=Direction.SHORT,
                    close_price=c,
                    donchian_level=lo_lvl,
                    atr_14=atr,
                    initial_sl_price=sl,
                    macro_regime=reg,
                    params=params,
                )
            )

    return signals


@dataclass
class TrendBreakoutStream:
    """Prepared closed-candle arrays and cached Donchian channels for one symbol."""

    symbol: str
    entry_tf: str
    macro_ema_period: int
    open_ns: np.ndarray
    close_ns: np.ndarray
    opens: np.ndarray
    highs: np.ndarray
    lows: np.ndarray
    closes: np.ndarray
    atr_14: np.ndarray
    macro_regime: np.ndarray
    funding: FundingSchedule
    _donchian_cache: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = field(
        default_factory=dict, repr=False
    )

    @property
    def n_bars(self) -> int:
        return len(self.open_ns)

    def get_donchian(
        self, entry_lookback: int
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Return cached ``(donchian_high, donchian_low, exit_low, exit_high)`` for ``N``."""
        cached = self._donchian_cache.get(entry_lookback)
        if cached is None:
            cached = _compute_donchian_channel_arrays(self.highs, self.lows, entry_lookback)
            self._donchian_cache[entry_lookback] = cached
        return cached

    def first_valid_close_ns(self, entry_lookback: int) -> int | None:
        """Earliest closed-bar timestamp where Donchian(N), ATR-14, and macro EMA are all valid."""
        if self.n_bars == 0:
            return None
        dh, dl, _, _ = self.get_donchian(entry_lookback)
        valid = (
            np.isfinite(dh)
            & np.isfinite(dl)
            & np.isfinite(self.atr_14)
            & (self.atr_14 > 0.0)
            & (self.macro_regime != 0)
        )
        idxs = np.flatnonzero(valid)
        if len(idxs) == 0:
            return None
        return int(self.close_ns[int(idxs[0])])


def prepare_trend_breakout_stream(
    *,
    symbol: str,
    entry_tf: str,
    entry_df: pd.DataFrame,
    macro_df: pd.DataFrame | None = None,
    funding_df: pd.DataFrame | None = None,
    macro_tf: str = DEFAULT_MACRO_TF,
    macro_ema_period: int = 200,
) -> TrendBreakoutStream:
    """Prepare a strictly validated, causal ``TrendBreakoutStream`` for fast portfolio/WF runs."""
    _validate_closed_ohlcv(entry_df, f"{symbol} {entry_tf}")
    tf_norm = entry_tf.strip().lower()
    funding = FundingSchedule.from_dataframe(funding_df)

    if entry_df.empty:
        empty_i64 = np.empty(0, dtype=np.int64)
        empty_f64 = np.empty(0, dtype=np.float64)
        return TrendBreakoutStream(
            symbol=symbol,
            entry_tf=tf_norm,
            macro_ema_period=macro_ema_period,
            open_ns=empty_i64,
            close_ns=empty_i64,
            opens=empty_f64,
            highs=empty_f64,
            lows=empty_f64,
            closes=empty_f64,
            atr_14=empty_f64,
            macro_regime=np.empty(0, dtype=np.int8),
            funding=funding,
        )

    ready = ensure_close_time_utc(entry_df, tf_norm)
    open_ns = _series_to_utc_ns(ready["timestamp"])
    expected_delta_ns = int(timeframe_to_timedelta(tf_norm).total_seconds() * 1_000_000_000)
    close_ns = _series_to_utc_ns(ready["close_time_utc"])
    if len(open_ns) > 0 and not np.array_equal(close_ns, open_ns + expected_delta_ns):
        close_ns = open_ns + expected_delta_ns

    atr_14 = compute_atr(ready, period=FIXED_ATR_PERIOD).to_numpy(dtype=np.float64, copy=True)
    _, _, macro_regime, _ = _align_macro_regime(
        ready,
        entry_tf=tf_norm,
        macro_df=macro_df,
        macro_tf=macro_tf,
        macro_ema_period=macro_ema_period,
    )

    return TrendBreakoutStream(
        symbol=symbol,
        entry_tf=tf_norm,
        macro_ema_period=macro_ema_period,
        open_ns=open_ns,
        close_ns=close_ns,
        opens=ready["open"].to_numpy(dtype=np.float64, copy=True),
        highs=ready["high"].to_numpy(dtype=np.float64, copy=True),
        lows=ready["low"].to_numpy(dtype=np.float64, copy=True),
        closes=ready["close"].to_numpy(dtype=np.float64, copy=True),
        atr_14=atr_14,
        macro_regime=macro_regime,
        funding=funding,
    )


@dataclass
class _PendingTrendOrder:
    symbol: str
    signal_id: str
    direction: Direction
    params: TrendBreakoutParams
    fold_idx: int | None
    signal_bar_idx: int
    signal_time_ns: int
    target_bar_idx: int
    signal_close_price: float
    initial_sl_price: float


@dataclass
class _OpenTrendPosition:
    symbol: str
    signal_id: str
    direction: Direction
    params: TrendBreakoutParams
    fold_idx: int | None
    signal_bar_idx: int
    signal_time_ns: int
    entry_bar_idx: int
    entry_time_ns: int
    signal_close_price: float
    raw_entry_price: float
    entry_fill_price: float
    initial_sl_price: float
    active_stop_price: float
    equity_at_entry_usd: float
    effective_risk_pct: float
    initial_risk_usd: float
    entry_notional_usd: float
    entry_qty: float
    effective_leverage: float
    leverage_capped: bool
    entry_fee_usd: float
    entry_slippage_usd: float
    highest_high: float | None = None
    lowest_low: float | None = None
    trailing_activated: bool = False


@dataclass
class _SymbolSimState:
    stream: TrendBreakoutStream
    last_allowed_bar_idx: int
    pending: _PendingTrendOrder | None = None
    open_pos: _OpenTrendPosition | None = None

    @property
    def has_active_slot(self) -> bool:
        return self.open_pos is not None or self.pending is not None


def _lookup_fold_params(
    entry_open_ns: int,
    schedule: Sequence[tuple[int | None, int, int, TrendBreakoutParams]],
) -> tuple[int | None, TrendBreakoutParams] | None:
    """Return ``(fold_idx, params)`` if ``entry_open_ns`` falls in ``[start_ns, end_ns)``."""
    for fold_idx, start_ns, end_ns, p in schedule:
        if start_ns <= entry_open_ns < end_ns:
            return fold_idx, p
    return None


def simulate_trend_breakout_portfolio(
    streams: Sequence[TrendBreakoutStream],
    *,
    params: TrendBreakoutParams | None = None,
    fold_schedule: Sequence[tuple[int | None, int, int, TrendBreakoutParams]] | None = None,
    backtest_config: BacktestConfig | None = None,
    risk_config: RiskConfig | None = None,
    entry_start_ns: int | None = None,
    entry_end_ns: int | None = None,
    hard_close_at_ns: int | None = None,
    start_utc_override: datetime | None = None,
    end_utc_override: datetime | None = None,
) -> TrendBreakoutResult:
    """Simulate a deterministic, multi-asset ``trend_breakout_v1`` portfolio.

    Enforces ``max_concurrent_positions_per_symbol = 1`` across all provided streams.
    Exactly one of ``params`` or ``fold_schedule`` must be supplied:
      - ``params``: fixed parameters across ``[entry_start_ns, entry_end_ns)``.
      - ``fold_schedule``: sequence of ``(fold_idx, start_ns, end_ns, frozen_params)`` for
        continuous stitched Rolling Walk-Forward execution (positions opened inside fold ``f``
        ride past ``end_ns`` under their own frozen ``params`` until their causal stop hits).
      - ``hard_close_at_ns``: strictly ignores all bars with ``close_ns > hard_close_at_ns``
        (used in Train folds to guarantee zero future-bar leakage).
    """
    if (params is None) == (fold_schedule is None):
        raise ValueError("Specify exactly one of 'params' or 'fold_schedule'.")

    bt_cfg = backtest_config or BacktestConfig()
    rsk_cfg = risk_config or RiskConfig()
    init_eq = float(bt_cfg.initial_equity_usd)

    non_empty = [s for s in streams if s.n_bars > 0]
    if not non_empty:
        return TrendBreakoutResult(
            entry_tf=streams[0].entry_tf if streams else "4h",
            initial_equity_usd=init_eq,
            final_equity_usd=init_eq,
            start_utc=start_utc_override,
            end_utc=end_utc_override,
        )

    tfs = {s.entry_tf for s in non_empty}
    if len(tfs) > 1:
        raise ValueError(
            f"All streams in simulate_trend_breakout_portfolio must share one TF; got {sorted(tfs)}."
        )
    entry_tf = non_empty[0].entry_tf

    symbols = [s.symbol for s in non_empty]
    if len(symbols) != len(set(symbols)):
        raise ValueError("Duplicate symbols provided; max 1 stream per symbol per simulation.")

    # Verify macro EMA period parity between streams and requested parameters.
    all_params: list[TrendBreakoutParams] = (
        [params] if params is not None else [item[3] for item in fold_schedule or ()]
    )
    for p in all_params:
        for s in non_empty:
            if s.macro_ema_period != p.macro_ema_period:
                raise ValueError(
                    f"Stream {s.symbol} prepared with macro_ema_period={s.macro_ema_period}, "
                    f"but params requested macro_ema_period={p.macro_ema_period}."
                )

    # Determine strictly visible bar bounds per symbol (zero peek past hard_close_at_ns).
    states: dict[str, _SymbolSimState] = {}
    for s in non_empty:
        if hard_close_at_ns is not None:
            last_idx = int(np.searchsorted(s.close_ns, hard_close_at_ns, side="right")) - 1
        else:
            last_idx = s.n_bars - 1
        if last_idx >= 0:
            states[s.symbol] = _SymbolSimState(stream=s, last_allowed_bar_idx=last_idx)

    if not states:
        return TrendBreakoutResult(
            entry_tf=entry_tf,
            initial_equity_usd=init_eq,
            final_equity_usd=init_eq,
            start_utc=start_utc_override,
            end_utc=end_utc_override,
        )

    global_first_open_ns = min(int(st.stream.open_ns[0]) for st in states.values())
    global_last_close_ns = max(
        int(st.stream.close_ns[st.last_allowed_bar_idx]) for st in states.values()
    )

    active_schedule: list[tuple[int | None, int, int, TrendBreakoutParams]]
    if params is not None:
        s_ns = global_first_open_ns if entry_start_ns is None else int(entry_start_ns)
        e_ns = (global_last_close_ns + 1) if entry_end_ns is None else int(entry_end_ns)
        active_schedule = [(None, s_ns, e_ns, params)]
    else:
        active_schedule = list(fold_schedule or ())
        if not active_schedule:
            return TrendBreakoutResult(
                entry_tf=entry_tf,
                initial_equity_usd=init_eq,
                final_equity_usd=init_eq,
                start_utc=start_utc_override,
                end_utc=end_utc_override,
            )

    # Pre-warm Donchian caches for every lookback appearing in the schedule.
    unique_lookbacks = sorted({item[3].entry_lookback for item in active_schedule})
    for st in states.values():
        for lb in unique_lookbacks:
            st.stream.get_donchian(lb)

    min_entry_ns = min(item[1] for item in active_schedule)
    window_start_ns = (
        _dt_to_utc_ns(start_utc_override) if start_utc_override is not None else min_entry_ns
    )
    window_end_ns = (
        _dt_to_utc_ns(end_utc_override)
        if end_utc_override is not None
        else global_last_close_ns
    )

    # Build chronological event stream, skipping bars strictly before the first signal bar
    # that could fill at or after `min_entry_ns` (saves work without changing any indicator).
    events: list[tuple[int, int, str, int]] = []
    for sym, st in states.items():
        s = st.stream
        last_idx = st.last_allowed_bar_idx
        first_fill_idx = int(np.searchsorted(s.open_ns[: last_idx + 1], min_entry_ns, side="left"))
        first_bar = max(0, first_fill_idx - 1)
        o_ns = s.open_ns
        c_ns = s.close_ns
        for b in range(first_bar, last_idx + 1):
            events.append((int(o_ns[b]), 1, sym, b))
            events.append((int(c_ns[b]), 0, sym, b))
    events.sort()

    min_sl_pct = rsk_cfg.min_sl_pct_for_timeframe(entry_tf)
    risk_pct = float(rsk_cfg.risk_per_trade_pct)
    taker_fee = float(bt_cfg.taker_fee_pct)
    slip_pct = float(bt_cfg.slippage_pct)

    current_equity = init_eq
    peak_equity = init_eq
    cumulative_r = 0.0
    max_concurrent_open = 0
    max_open_risk_pct = 0.0

    trades: list[TrendBreakoutTrade] = []
    order_records: list[TrendBreakoutOrderRecord] = []
    equity_curve: list[EquityPoint] = [
        EquityPoint(
            timestamp_utc=_ns_to_utc_dt(window_start_ns),
            equity_usd=init_eq,
            drawdown_pct=0.0,
            cumulative_r=0.0,
            event_type="INIT",
        )
    ]

    def _update_concurrency() -> None:
        nonlocal max_concurrent_open, max_open_risk_pct
        n_open = 0
        risk_usd = 0.0
        for sst in states.values():
            if sst.open_pos is not None:
                n_open += 1
                risk_usd += sst.open_pos.initial_risk_usd
        max_concurrent_open = max(max_concurrent_open, n_open)
        if n_open > 0 and current_equity > 0.0:
            max_open_risk_pct = max(max_open_risk_pct, (risk_usd / current_equity) * 100.0)

    def _close_position(
        st: _SymbolSimState,
        pos: _OpenTrendPosition,
        exit_bar_idx: int,
        raw_exit: float,
        exit_reason: TrendBreakoutExitReason,
    ) -> None:
        nonlocal current_equity, peak_equity, cumulative_r
        direction = pos.direction
        qty = pos.entry_qty

        exit_time_ns = int(st.stream.close_ns[exit_bar_idx])
        funding_pnl, f_exp, f_match, f_miss = st.stream.funding.accrue(
            direction=direction,
            entry_ns=pos.entry_time_ns,
            exit_ns=exit_time_ns,
            entry_notional_usd=pos.entry_notional_usd,
            runner_notional_usd=pos.entry_notional_usd,
            tp1_hit=False,
            tp1_ns=None,
        )

        acct = compute_closed_trade_pnl(
            signal_id=pos.signal_id,
            direction=direction,
            qty=qty,
            raw_entry_price=pos.raw_entry_price,
            entry_fill_price=pos.entry_fill_price,
            entry_slippage_usd=pos.entry_slippage_usd,
            entry_fee_usd=pos.entry_fee_usd,
            entry_notional_usd=pos.entry_notional_usd,
            initial_risk_usd=pos.initial_risk_usd,
            raw_exit_price=raw_exit,
            taker_fee_pct=taker_fee,
            slippage_pct=slip_pct,
            funding_pnl_usd=funding_pnl,
        )
        exit_fill = acct.exit_fill_price
        gross_pnl = acct.gross_pnl_usd
        slippage_usd = acct.slippage_usd
        fees_usd = acct.fees_usd
        net_pnl = acct.net_pnl_usd
        r_mult = acct.r_multiple

        current_equity += net_pnl
        peak_equity = max(peak_equity, current_equity)
        dd_pct = ((peak_equity - current_equity) / peak_equity * 100.0) if peak_equity > 0.0 else 0.0
        cumulative_r += r_mult
        hold_hours = max(0.0, (exit_time_ns - pos.entry_time_ns) / 3_600_000_000_000.0)

        trades.append(
            TrendBreakoutTrade(
                signal_id=pos.signal_id,
                symbol=pos.symbol,
                entry_tf=entry_tf,
                direction=direction,
                exit_mode=pos.params.exit_mode,
                entry_lookback=pos.params.entry_lookback,
                atr_sl_mult=pos.params.atr_sl_mult,
                macro_ema_period=pos.params.macro_ema_period,
                fold_idx=pos.fold_idx,
                signal_bar_idx=pos.signal_bar_idx,
                signal_time_utc=_ns_to_utc_dt(pos.signal_time_ns),
                entry_bar_idx=pos.entry_bar_idx,
                entry_time_utc=_ns_to_utc_dt(pos.entry_time_ns),
                exit_bar_idx=exit_bar_idx,
                exit_time_utc=_ns_to_utc_dt(exit_time_ns),
                hold_hours=hold_hours,
                signal_close_price=pos.signal_close_price,
                raw_entry_price=pos.raw_entry_price,
                entry_fill_price=pos.entry_fill_price,
                initial_sl_price=pos.initial_sl_price,
                final_stop_price=pos.active_stop_price,
                raw_exit_price=raw_exit,
                exit_fill_price=exit_fill,
                equity_at_entry_usd=pos.equity_at_entry_usd,
                effective_risk_pct=pos.effective_risk_pct,
                initial_risk_usd=pos.initial_risk_usd,
                entry_notional_usd=pos.entry_notional_usd,
                entry_qty=pos.entry_qty,
                effective_leverage=pos.effective_leverage,
                leverage_capped=pos.leverage_capped,
                exit_reason=exit_reason,
                gross_pnl_usd=gross_pnl,
                slippage_usd=slippage_usd,
                fees_usd=fees_usd,
                funding_pnl_usd=funding_pnl,
                net_pnl_usd=net_pnl,
                r_multiple=r_mult,
                equity_after_exit_usd=current_equity,
                funding_events_expected=f_exp,
                funding_events_matched=f_match,
                funding_events_missing=f_miss,
            )
        )
        equity_curve.append(
            EquityPoint(
                timestamp_utc=_ns_to_utc_dt(exit_time_ns),
                equity_usd=current_equity,
                drawdown_pct=max(0.0, dd_pct),
                cumulative_r=cumulative_r,
                event_type="EXIT",
                signal_id=pos.signal_id,
                symbol=pos.symbol,
                entry_tf=entry_tf,
            )
        )
        st.open_pos = None

    for _ts_ns, priority, sym, b in events:
        st = states[sym]
        s = st.stream

        if priority == 1:
            # BAR_OPEN: execute pending next-bar market entry at open[b].
            order = st.pending
            if order is None or order.target_bar_idx != b:
                continue
            st.pending = None

            sig_dt = _ns_to_utc_dt(order.signal_time_ns)
            if st.open_pos is not None:
                order_records.append(
                    TrendBreakoutOrderRecord(
                        signal_id=order.signal_id,
                        symbol=sym,
                        entry_tf=entry_tf,
                        signal_time_utc=sig_dt,
                        direction=order.direction,
                        outcome=TrendBreakoutOrderOutcome.SKIPPED_CONCURRENT,
                        fold_idx=order.fold_idx,
                    )
                )
                continue

            if current_equity <= 0.0:
                order_records.append(
                    TrendBreakoutOrderRecord(
                        signal_id=order.signal_id,
                        symbol=sym,
                        entry_tf=entry_tf,
                        signal_time_utc=sig_dt,
                        direction=order.direction,
                        outcome=TrendBreakoutOrderOutcome.SKIPPED_ZERO_EQUITY,
                        fold_idx=order.fold_idx,
                    )
                )
                continue

            raw_entry = float(s.opens[b])
            sl_price = order.initial_sl_price
            if not (math.isfinite(raw_entry) and raw_entry > 0.0):
                order_records.append(
                    TrendBreakoutOrderRecord(
                        signal_id=order.signal_id,
                        symbol=sym,
                        entry_tf=entry_tf,
                        signal_time_utc=sig_dt,
                        direction=order.direction,
                        outcome=TrendBreakoutOrderOutcome.SKIPPED_INVALID_GEOMETRY,
                        fold_idx=order.fold_idx,
                    )
                )
                continue

            gapped_past_sl = (
                raw_entry <= sl_price if order.direction is Direction.LONG else raw_entry >= sl_price
            )
            if gapped_past_sl:
                order_records.append(
                    TrendBreakoutOrderRecord(
                        signal_id=order.signal_id,
                        symbol=sym,
                        entry_tf=entry_tf,
                        signal_time_utc=sig_dt,
                        direction=order.direction,
                        outcome=TrendBreakoutOrderOutcome.SKIPPED_GAP_PAST_SL,
                        fold_idx=order.fold_idx,
                    )
                )
                continue

            sl_dist_pct = abs(raw_entry - sl_price) / raw_entry
            if sl_dist_pct < min_sl_pct:
                order_records.append(
                    TrendBreakoutOrderRecord(
                        signal_id=order.signal_id,
                        symbol=sym,
                        entry_tf=entry_tf,
                        signal_time_utc=sig_dt,
                        direction=order.direction,
                        outcome=TrendBreakoutOrderOutcome.SKIPPED_INVALID_GEOMETRY,
                        fold_idx=order.fold_idx,
                    )
                )
                continue

            init_risk_usd, notional_usd, qty, eff_lev, lev_capped = compute_position_sizing(
                current_equity=current_equity,
                raw_entry=raw_entry,
                sl_price=sl_price,
                effective_risk_pct=risk_pct,
                risk_config=rsk_cfg,
            )
            if qty <= 0.0 or notional_usd <= 0.0 or init_risk_usd <= 0.0:
                order_records.append(
                    TrendBreakoutOrderRecord(
                        signal_id=order.signal_id,
                        symbol=sym,
                        entry_tf=entry_tf,
                        signal_time_utc=sig_dt,
                        direction=order.direction,
                        outcome=TrendBreakoutOrderOutcome.SKIPPED_INVALID_GEOMETRY,
                        fold_idx=order.fold_idx,
                    )
                )
                continue

            entry_fill = apply_adverse_slippage(raw_entry, order.direction, True, slip_pct)
            entry_slip = qty * abs(entry_fill - raw_entry)
            entry_fee = qty * entry_fill * taker_fee

            st.open_pos = _OpenTrendPosition(
                symbol=sym,
                signal_id=order.signal_id,
                direction=order.direction,
                params=order.params,
                fold_idx=order.fold_idx,
                signal_bar_idx=order.signal_bar_idx,
                signal_time_ns=order.signal_time_ns,
                entry_bar_idx=b,
                entry_time_ns=int(s.open_ns[b]),
                signal_close_price=order.signal_close_price,
                raw_entry_price=raw_entry,
                entry_fill_price=entry_fill,
                initial_sl_price=sl_price,
                active_stop_price=sl_price,
                equity_at_entry_usd=current_equity,
                effective_risk_pct=risk_pct,
                initial_risk_usd=init_risk_usd,
                entry_notional_usd=notional_usd,
                entry_qty=qty,
                effective_leverage=eff_lev,
                leverage_capped=lev_capped,
                entry_fee_usd=entry_fee,
                entry_slippage_usd=entry_slip,
            )
            order_records.append(
                TrendBreakoutOrderRecord(
                    signal_id=order.signal_id,
                    symbol=sym,
                    entry_tf=entry_tf,
                    signal_time_utc=sig_dt,
                    direction=order.direction,
                    outcome=TrendBreakoutOrderOutcome.FILLED,
                    fold_idx=order.fold_idx,
                )
            )
            _update_concurrency()
            continue

        # priority == 0 -> BAR_CLOSE
        # 1. Evaluate open position exit FIRST against frozen `active_stop_price` from close[b - 1]
        #    (or `initial_sl_price` on fill bar `b == entry_bar_idx`).
        pos = st.open_pos
        if pos is not None and b >= pos.entry_bar_idx:
            bar_open = float(s.opens[b])
            bar_high = float(s.highs[b])
            bar_low = float(s.lows[b])
            bar_close = float(s.closes[b])
            hit, raw_exit, reason = evaluate_position_bar_exit(
                direction=pos.direction,
                active_stop_price=pos.active_stop_price,
                trailing_activated=pos.trailing_activated,
                exit_mode=pos.params.exit_mode,
                bar_open=bar_open,
                bar_high=bar_high,
                bar_low=bar_low,
            )
            if hit and raw_exit is not None and reason is not None:
                _close_position(st, pos, b, raw_exit, reason)
            elif b == st.last_allowed_bar_idx:
                _close_position(st, pos, b, bar_close, TrendBreakoutExitReason.END_OF_DATA)
            else:
                # Position survived bar `b` -> update extreme & monotonically ratchet stop for b + 1.
                ex_low_val: float | None = None
                ex_high_val: float | None = None
                if pos.params.exit_mode == "donchian_half":
                    _, _, ex_l, ex_h = s.get_donchian(pos.params.entry_lookback)
                    ex_low_val = float(ex_l[b])
                    ex_high_val = float(ex_h[b])
                new_stop, new_trailing, new_hh, new_ll = compute_next_trailing_stop(
                    direction=pos.direction,
                    exit_mode=pos.params.exit_mode,
                    initial_sl_price=pos.initial_sl_price,
                    active_stop_price=pos.active_stop_price,
                    trailing_activated=pos.trailing_activated,
                    bar_high=bar_high,
                    bar_low=bar_low,
                    highest_high=pos.highest_high,
                    lowest_low=pos.lowest_low,
                    atr_14=float(s.atr_14[b]),
                    exit_donchian_low=ex_low_val,
                    exit_donchian_high=ex_high_val,
                    atr_sl_mult=pos.params.atr_sl_mult,
                )
                pos.active_stop_price = new_stop
                pos.trailing_activated = new_trailing
                pos.highest_high = new_hh
                pos.lowest_low = new_ll

        # 2. Evaluate fresh closed-candle breakout signal on bar `b` for entry at `open[b + 1]`.
        next_b = b + 1
        if next_b > st.last_allowed_bar_idx:
            # Only log SKIPPED_NO_NEXT_BAR when the hypothetical next bar would be in schedule
            # and we are genuinely at the dataset end (not at a train hard-cutoff boundary).
            if hard_close_at_ns is None:
                close_b_ns = int(s.close_ns[b])
                matched = _lookup_fold_params(close_b_ns, active_schedule)
                if matched is not None:
                    f_idx, active_p = matched
                    sig_info = _check_bar_signal(s, b, active_p)
                    if sig_info is not None:
                        sig_dir, _sl = sig_info
                        sig_dt = _ns_to_utc_dt(close_b_ns)
                        order_records.append(
                            TrendBreakoutOrderRecord(
                                signal_id=format_signal_id(sym, entry_tf, sig_dir, sig_dt),
                                symbol=sym,
                                entry_tf=entry_tf,
                                signal_time_utc=sig_dt,
                                direction=sig_dir,
                                outcome=TrendBreakoutOrderOutcome.SKIPPED_NO_NEXT_BAR,
                                fold_idx=f_idx,
                            )
                        )
            continue

        next_open_ns = int(s.open_ns[next_b])
        matched = _lookup_fold_params(next_open_ns, active_schedule)
        if matched is None:
            continue

        f_idx, active_p = matched
        sig_info = _check_bar_signal(s, b, active_p)
        if sig_info is None:
            continue

        sig_dir, initial_sl = sig_info
        sig_time_ns = int(s.close_ns[b])
        sig_dt = _ns_to_utc_dt(sig_time_ns)
        sig_id = format_signal_id(sym, entry_tf, sig_dir, sig_dt)

        if st.has_active_slot:
            order_records.append(
                TrendBreakoutOrderRecord(
                    signal_id=sig_id,
                    symbol=sym,
                    entry_tf=entry_tf,
                    signal_time_utc=sig_dt,
                    direction=sig_dir,
                    outcome=TrendBreakoutOrderOutcome.SKIPPED_CONCURRENT,
                    fold_idx=f_idx,
                )
            )
            continue

        st.pending = _PendingTrendOrder(
            symbol=sym,
            signal_id=sig_id,
            direction=sig_dir,
            params=active_p,
            fold_idx=f_idx,
            signal_bar_idx=b,
            signal_time_ns=sig_time_ns,
            target_bar_idx=next_b,
            signal_close_price=float(s.closes[b]),
            initial_sl_price=initial_sl,
        )

    return TrendBreakoutResult(
        entry_tf=entry_tf,
        initial_equity_usd=init_eq,
        final_equity_usd=current_equity,
        start_utc=_ns_to_utc_dt(window_start_ns),
        end_utc=_ns_to_utc_dt(window_end_ns),
        trades=trades,
        equity_curve=equity_curve,
        order_records=order_records,
        max_concurrent_open_positions=max_concurrent_open,
        max_open_risk_pct=max_open_risk_pct,
    )


@dataclass(frozen=True)
class ClosedTradeAccounting:
    """Exact PnL and cost decomposition for a closed ``trend_breakout_v1`` position."""

    raw_exit_price: float
    exit_fill_price: float
    exit_slippage_usd: float
    exit_fee_usd: float
    gross_pnl_usd: float
    slippage_usd: float
    fees_usd: float
    funding_pnl_usd: float
    net_pnl_usd: float
    r_multiple: float


def evaluate_bar_signal(
    stream: TrendBreakoutStream,
    bar_idx: int,
    params: TrendBreakoutParams,
) -> tuple[Direction, float, float, float] | None:
    """Canonical causal breakout check on closed bar ``bar_idx``.

    Returns ``(direction, initial_sl_price, donchian_level, atr_14)`` or ``None``.
    Shared identically by the backtester and the live paper-trading runner.
    """
    reg = int(stream.macro_regime[bar_idx])
    if reg == 0:
        return None
    atr = float(stream.atr_14[bar_idx])
    if not (math.isfinite(atr) and atr > 0.0):
        return None
    dh, dl, _, _ = stream.get_donchian(params.entry_lookback)
    hi_lvl = float(dh[bar_idx])
    lo_lvl = float(dl[bar_idx])
    c = float(stream.closes[bar_idx])
    if not (math.isfinite(hi_lvl) and math.isfinite(lo_lvl) and math.isfinite(c) and c > 0.0):
        return None

    if reg == 1 and c > hi_lvl:
        sl = c - params.atr_sl_mult * atr
        return (Direction.LONG, sl, hi_lvl, atr) if sl > 0.0 else None
    if reg == -1 and c < lo_lvl:
        sl = c + params.atr_sl_mult * atr
        return (Direction.SHORT, sl, lo_lvl, atr)
    return None


def evaluate_position_bar_exit(
    *,
    direction: Direction,
    active_stop_price: float,
    trailing_activated: bool,
    exit_mode: ExitMode,
    bar_open: float,
    bar_high: float,
    bar_low: float,
) -> tuple[bool, float | None, TrendBreakoutExitReason | None]:
    """Pessimistic gap-aware stop check against the frozen ``active_stop_price`` from ``b - 1``."""
    hit = (
        bar_low <= active_stop_price
        if direction is Direction.LONG
        else bar_high >= active_stop_price
    )
    if not hit:
        return False, None, None

    raw_exit = (
        min(bar_open, active_stop_price)
        if direction is Direction.LONG
        else max(bar_open, active_stop_price)
    )
    if trailing_activated:
        reason = (
            TrendBreakoutExitReason.DONCHIAN_EXIT
            if exit_mode == "donchian_half"
            else TrendBreakoutExitReason.TRAILING_SL
        )
    else:
        reason = TrendBreakoutExitReason.INITIAL_SL
    return True, raw_exit, reason


def compute_next_trailing_stop(
    *,
    direction: Direction,
    exit_mode: ExitMode,
    initial_sl_price: float,
    active_stop_price: float,
    trailing_activated: bool,
    bar_high: float,
    bar_low: float,
    highest_high: float | None,
    lowest_low: float | None,
    atr_14: float,
    exit_donchian_low: float | None,
    exit_donchian_high: float | None,
    atr_sl_mult: float,
) -> tuple[float, bool, float | None, float | None]:
    """Strictly monotonic trailing-stop ratchet computed at ``close[b]`` for bar ``b + 1``."""
    new_stop = active_stop_price
    new_trailing = trailing_activated
    new_hh = highest_high
    new_ll = lowest_low

    if direction is Direction.LONG:
        new_hh = bar_high if new_hh is None else max(new_hh, bar_high)
        cand: float | None = None
        if exit_mode == "chandelier":
            if math.isfinite(atr_14) and atr_14 > 0.0:
                cand = new_hh - atr_sl_mult * atr_14
        elif (
            exit_donchian_low is not None
            and math.isfinite(exit_donchian_low)
            and exit_donchian_low > 0.0
        ):
            cand = exit_donchian_low
        if cand is not None and cand > new_stop:
            new_stop = cand
            if new_stop > initial_sl_price:
                new_trailing = True
    else:
        new_ll = bar_low if new_ll is None else min(new_ll, bar_low)
        cand = None
        if exit_mode == "chandelier":
            if math.isfinite(atr_14) and atr_14 > 0.0:
                cand = new_ll + atr_sl_mult * atr_14
        elif (
            exit_donchian_high is not None
            and math.isfinite(exit_donchian_high)
            and exit_donchian_high > 0.0
        ):
            cand = exit_donchian_high
        if cand is not None and cand < new_stop:
            new_stop = cand
            if new_stop < initial_sl_price:
                new_trailing = True

    return new_stop, new_trailing, new_hh, new_ll


def compute_closed_trade_pnl(
    *,
    signal_id: str,
    direction: Direction,
    qty: float,
    raw_entry_price: float,
    entry_fill_price: float,
    entry_slippage_usd: float,
    entry_fee_usd: float,
    entry_notional_usd: float,
    initial_risk_usd: float,
    raw_exit_price: float,
    taker_fee_pct: float,
    slippage_pct: float,
    funding_pnl_usd: float,
) -> ClosedTradeAccounting:
    """Compute closed trade accounting with runtime ``1e-9`` PnL identity verification."""
    exit_fill = apply_adverse_slippage(raw_exit_price, direction, False, slippage_pct)
    exit_slip = qty * abs(exit_fill - raw_exit_price)
    exit_fee = qty * exit_fill * taker_fee_pct

    # Exact un-slipped gross PnL (zero slippage double-counting).
    gross_pnl = direction.sign * qty * (raw_exit_price - raw_entry_price)
    slippage_usd = entry_slippage_usd + exit_slip
    fees_usd = entry_fee_usd + exit_fee
    net_pnl = gross_pnl - slippage_usd - fees_usd + funding_pnl_usd

    # Runtime accounting identity check (both decomposition and filled-price cross-check).
    reconstructed = gross_pnl - slippage_usd - fees_usd + funding_pnl_usd
    filled_pnl = direction.sign * qty * (exit_fill - entry_fill_price)
    alt_net = filled_pnl - fees_usd + funding_pnl_usd
    tol = max(_PNL_IDENTITY_TOL, 1e-11 * entry_notional_usd)
    if abs(net_pnl - reconstructed) > _PNL_IDENTITY_TOL or abs(net_pnl - alt_net) > tol:
        raise RuntimeError(
            f"PnL accounting identity violation on {signal_id}: "
            f"net={net_pnl:.12f} vs alt={alt_net:.12f}"
        )

    r_mult = net_pnl / initial_risk_usd if initial_risk_usd > 0.0 else 0.0
    return ClosedTradeAccounting(
        raw_exit_price=raw_exit_price,
        exit_fill_price=exit_fill,
        exit_slippage_usd=exit_slip,
        exit_fee_usd=exit_fee,
        gross_pnl_usd=gross_pnl,
        slippage_usd=slippage_usd,
        fees_usd=fees_usd,
        funding_pnl_usd=funding_pnl_usd,
        net_pnl_usd=net_pnl,
        r_multiple=r_mult,
    )


def _check_bar_signal(
    stream: TrendBreakoutStream,
    bar_idx: int,
    params: TrendBreakoutParams,
) -> tuple[Direction, float] | None:
    """Fast inline causal breakout check on closed bar ``bar_idx``."""
    res = evaluate_bar_signal(stream, bar_idx, params)
    if res is None:
        return None
    return res[0], res[1]


def _profit_factor_from_values(values: Sequence[float]) -> float | None:
    wins = sum(v for v in values if v > 0.0)
    losses = abs(sum(v for v in values if v < 0.0))
    if losses == 0.0:
        return None if wins > 0.0 else 0.0
    return wins / losses


def _max_losing_streak(trades: Sequence[TrendBreakoutTrade]) -> int:
    ordered = sorted(trades, key=lambda t: (t.exit_time_utc, t.entry_time_utc, t.signal_id))
    best = 0
    curr = 0
    for t in ordered:
        if t.net_pnl_usd < 0.0:
            curr += 1
            best = max(best, curr)
        else:
            curr = 0
    return best


def compute_trend_breakout_metrics(
    *,
    label: str,
    trades: Sequence[TrendBreakoutTrade],
    equity_curve: Sequence[EquityPoint],
    initial_equity_usd: float,
    start_utc: datetime | None,
    end_utc: datetime | None,
    order_records: Sequence[TrendBreakoutOrderRecord] | None = None,
    max_concurrent_open_positions: int = 0,
    max_open_risk_pct: float = 0.0,
    extra_stress_funding_usd: float = 0.0,
) -> TrendBreakoutMetrics:
    """Compute honest portfolio/slice metrics reusing all-calendar-day Sharpe/Sortino."""
    n = len(trades)
    wins = [t for t in trades if t.net_pnl_usd > 0.0]
    losses = [t for t in trades if t.net_pnl_usd < 0.0]

    win_rate = (len(wins) / n) if n > 0 else 0.0
    avg_win_r = float(np.mean([t.r_multiple for t in wins])) if wins else 0.0
    avg_loss_r = float(np.mean([t.r_multiple for t in losses])) if losses else 0.0
    expectancy_r = float(np.mean([t.r_multiple for t in trades])) if n > 0 else 0.0
    total_r = float(sum(t.r_multiple for t in trades))

    gross_pf = _profit_factor_from_values([t.gross_pnl_usd for t in trades])
    net_pf = _profit_factor_from_values([t.net_pnl_usd for t in trades])

    total_gross = float(sum(t.gross_pnl_usd for t in trades))
    total_fees = float(sum(t.fees_usd for t in trades))
    total_slip = float(sum(t.slippage_usd for t in trades))
    total_funding = float(sum(t.funding_pnl_usd for t in trades))
    net_pnl_usd = float(sum(t.net_pnl_usd for t in trades))
    final_equity = initial_equity_usd + net_pnl_usd
    net_pnl_pct = (net_pnl_usd / initial_equity_usd * 100.0) if initial_equity_usd > 0.0 else 0.0

    peak = initial_equity_usd
    max_dd_pct = 0.0
    for pt in equity_curve:
        peak = max(peak, pt.equity_usd)
        if peak > 0.0:
            max_dd_pct = max(max_dd_pct, (peak - pt.equity_usd) / peak * 100.0)

    daily_returns, n_cal_days = compute_daily_returns_all_calendar_days(
        equity_curve=list(equity_curve),
        initial_equity_usd=initial_equity_usd,
        start_utc=start_utc,
        end_utc=end_utc,
    )
    sharpe = 0.0
    sortino = 0.0
    if len(daily_returns) >= 2:
        mean_r = float(np.mean(daily_returns))
        std_r = float(np.std(daily_returns, ddof=1))
        ann = math.sqrt(365.0)
        if std_r > 1e-15:
            sharpe = mean_r / std_r * ann
        downside = np.minimum(daily_returns, 0.0)
        downside_dev = math.sqrt(float(np.sum(downside * downside)) / (len(daily_returns) - 1))
        if downside_dev > 1e-15:
            sortino = mean_r / downside_dev * ann

    f_exp = sum(t.funding_events_expected for t in trades)
    f_match = sum(t.funding_events_matched for t in trades)
    f_miss = sum(t.funding_events_missing for t in trades)
    f_cov = (f_match / f_exp * 100.0) if f_exp > 0 else None

    exit_counts = dict(sorted(Counter(t.exit_reason.value for t in trades).items()))
    order_counts = dict(
        sorted(Counter(r.outcome.value for r in (order_records or ())).items())
    )
    eod_trades = exit_counts.get(TrendBreakoutExitReason.END_OF_DATA.value, 0)

    return TrendBreakoutMetrics(
        label=label,
        start_utc=start_utc,
        end_utc=end_utc,
        initial_equity_usd=initial_equity_usd,
        final_equity_usd=final_equity,
        trades=n,
        win_rate=win_rate,
        avg_win_r=avg_win_r,
        avg_loss_r=avg_loss_r,
        expectancy_r=expectancy_r,
        total_r=total_r,
        gross_profit_factor=gross_pf,
        profit_factor=net_pf,
        net_pnl_usd=net_pnl_usd,
        net_pnl_pct=net_pnl_pct,
        total_gross_pnl_usd=total_gross,
        total_fees_usd=total_fees,
        total_slippage_usd=total_slip,
        total_funding_usd=total_funding,
        extra_stress_funding_usd=extra_stress_funding_usd,
        max_drawdown_pct=max_dd_pct,
        sharpe_ratio=sharpe,
        sortino_ratio=sortino,
        max_losing_streak=_max_losing_streak(trades),
        avg_hold_hours=float(np.mean([t.hold_hours for t in trades])) if n > 0 else 0.0,
        calendar_days=n_cal_days,
        max_concurrent_open_positions=max_concurrent_open_positions,
        max_open_risk_pct=max_open_risk_pct,
        funding_events_expected=f_exp,
        funding_events_matched=f_match,
        funding_events_missing=f_miss,
        funding_coverage_pct=f_cov,
        eod_trades=eod_trades,
        exit_reason_counts=exit_counts,
        order_outcome_counts=order_counts,
    )


def _replay_trades_concurrent(
    *,
    label: str,
    trades: Sequence[TrendBreakoutTrade],
    initial_equity_usd: float,
    start_utc: datetime | None,
    end_utc: datetime | None,
    long_missing_rate: float = 0.0,
    short_missing_rate: float = 0.0,
    max_concurrent_open_positions: int = 0,
    max_open_risk_pct: float = 0.0,
) -> TrendBreakoutMetrics:
    """Replay trades chronologically with exact concurrent entry-time equity snapshots.

    Event ordering matches ``simulate_trend_breakout_portfolio()``:
      - ``priority 0 = EXIT`` (settle PnL at ``exit_time_utc``)
      - ``priority 1 = ENTRY`` (snapshot realized equity strictly at ``entry_time_utc``)

    When ``long_missing_rate == short_missing_rate == 0.0`` over a complete simulation's
    trade list, reproduces the exact portfolio compounding curve with zero phantom
    intra-concurrent compounding.
    """
    trade_list = list(trades)
    eq = float(initial_equity_usd)
    peak = eq
    cum_r = 0.0
    total_extra_stress = 0.0

    anchor_start = start_utc or (
        min(t.entry_time_utc for t in trade_list) if trade_list else None
    )
    anchor_end = end_utc or (max(t.exit_time_utc for t in trade_list) if trade_list else None)

    replayed: list[TrendBreakoutTrade] = []
    curve: list[EquityPoint] = []
    if anchor_start is not None:
        curve.append(
            EquityPoint(
                timestamp_utc=anchor_start,
                equity_usd=eq,
                drawdown_pct=0.0,
                cumulative_r=0.0,
                event_type="INIT",
            )
        )

    events: list[tuple[int, int, str, int]] = []
    for idx, t in enumerate(trade_list):
        e_ns = _dt_to_utc_ns(t.entry_time_utc)
        x_ns = _dt_to_utc_ns(t.exit_time_utc)
        if x_ns <= e_ns:
            events.append((e_ns, 0, t.symbol, idx))
            events.append((x_ns, 1, t.symbol, idx))
        else:
            events.append((e_ns, 1, t.symbol, idx))
            events.append((x_ns, 0, t.symbol, idx))
    events.sort()

    entry_eq_by_idx: dict[int, float] = {}
    opened_flags: set[int] = set()

    for _ts_ns, priority, _sym, idx in events:
        t = trade_list[idx]
        is_same_ts = _dt_to_utc_ns(t.exit_time_utc) <= _dt_to_utc_ns(t.entry_time_utc)
        is_entry = (priority == 0) if is_same_ts else (priority == 1)

        if is_entry and idx not in opened_flags:
            opened_flags.add(idx)
            entry_eq_by_idx[idx] = eq
            continue

        eq_at_entry = entry_eq_by_idx.get(idx, eq)
        scale = (
            (eq_at_entry / t.equity_at_entry_usd)
            if (t.equity_at_entry_usd > 0.0 and eq_at_entry > 0.0)
            else 0.0
        )
        scaled_notional = t.entry_notional_usd * scale
        missing_rate = long_missing_rate if t.direction is Direction.LONG else short_missing_rate
        extra_funding = -scaled_notional * float(t.funding_events_missing) * missing_rate
        total_extra_stress += extra_funding

        gross = t.gross_pnl_usd * scale
        slip = t.slippage_usd * scale
        fees = t.fees_usd * scale
        funding = t.funding_pnl_usd * scale + extra_funding
        net = gross - slip - fees + funding

        init_risk = max(eq_at_entry * t.effective_risk_pct, 1e-12)
        r_mult = (net / init_risk) if (eq_at_entry > 0.0 and t.effective_risk_pct > 0.0) else 0.0
        eq += net
        peak = max(peak, eq)
        dd_pct = ((peak - eq) / peak * 100.0) if peak > 0.0 else 0.0
        cum_r += r_mult

        replayed.append(
            t.model_copy(
                update={
                    "equity_at_entry_usd": max(eq_at_entry, 1e-12),
                    "initial_risk_usd": init_risk,
                    "entry_notional_usd": scaled_notional,
                    "entry_qty": t.entry_qty * scale,
                    "gross_pnl_usd": gross,
                    "slippage_usd": slip,
                    "fees_usd": fees,
                    "funding_pnl_usd": funding,
                    "net_pnl_usd": net,
                    "r_multiple": r_mult,
                    "equity_after_exit_usd": eq,
                }
            )
        )
        curve.append(
            EquityPoint(
                timestamp_utc=t.exit_time_utc,
                equity_usd=eq,
                drawdown_pct=max(0.0, dd_pct),
                cumulative_r=cum_r,
                event_type="EXIT",
                signal_id=t.signal_id,
                symbol=t.symbol,
                entry_tf=t.entry_tf,
            )
        )

    return compute_trend_breakout_metrics(
        label=label,
        trades=replayed,
        equity_curve=curve,
        initial_equity_usd=initial_equity_usd,
        start_utc=anchor_start,
        end_utc=anchor_end,
        max_concurrent_open_positions=max_concurrent_open_positions,
        max_open_risk_pct=max_open_risk_pct,
        extra_stress_funding_usd=total_extra_stress,
    )


def rebase_trades_metrics(
    *,
    label: str,
    trades: Sequence[TrendBreakoutTrade],
    initial_equity_usd: float,
    start_utc: datetime | None,
    end_utc: datetime | None,
) -> TrendBreakoutMetrics:
    """Compute isolated compounding metrics for a trade subset rebased from ``initial_equity_usd``."""
    return _replay_trades_concurrent(
        label=label,
        trades=trades,
        initial_equity_usd=initial_equity_usd,
        start_utc=start_utc,
        end_utc=end_utc,
    )


def compute_funding_stress_metrics(
    *,
    label: str,
    trades: Sequence[TrendBreakoutTrade],
    initial_equity_usd: float,
    start_utc: datetime | None,
    end_utc: datetime | None,
    long_missing_rate: float = LONG_MISSING_FUNDING_STRESS_RATE,
    short_missing_rate: float = SHORT_MISSING_FUNDING_STRESS_RATE,
    max_concurrent_open_positions: int = 0,
    max_open_risk_pct: float = 0.0,
) -> TrendBreakoutMetrics:
    """Reporting-only conservative carry stress test for missing 8h funding events.

    Does NOT mutate caller trades or exported CSV/JSON records. Keeps matched real exchange
    funding events untouched, and deducts ``long_missing_rate`` (default ``0.0001`` = 0.01%/8h)
    on every missing 8h event for LONG trades and ``short_missing_rate`` (default ``0.0``)
    for SHORT trades, replaying the exact chronological concurrent entry/exit equity curve.
    """
    return _replay_trades_concurrent(
        label=label,
        trades=trades,
        initial_equity_usd=initial_equity_usd,
        start_utc=start_utc,
        end_utc=end_utc,
        long_missing_rate=long_missing_rate,
        short_missing_rate=short_missing_rate,
        max_concurrent_open_positions=max_concurrent_open_positions,
        max_open_risk_pct=max_open_risk_pct,
    )


def _ceil_to_month_start(ts: pd.Timestamp) -> pd.Timestamp:
    ts_utc = ts.tz_convert("UTC")
    month_start = ts_utc.replace(day=1, hour=0, minute=0, second=0, microsecond=0, nanosecond=0)
    if ts_utc <= month_start:
        return month_start
    return month_start + pd.DateOffset(months=1)


def build_walkforward_folds(
    streams: Sequence[TrendBreakoutStream],
    *,
    max_entry_lookback: int,
    train_months: int = 12,
    test_months: int = 3,
    step_months: int = 3,
    align_to_month_start: bool = True,
    min_last_test_days: int = 14,
) -> list[WalkForwardFold]:
    """Construct strictly chronological rolling ``train_months`` / ``test_months`` folds."""
    valid_starts = [
        ns
        for s in streams
        if (ns := s.first_valid_close_ns(max_entry_lookback)) is not None
    ]
    if not valid_starts:
        return []

    earliest_valid = pd.Timestamp(min(valid_starts), unit="ns", tz="UTC")
    data_end_ns = max(int(s.close_ns[-1]) for s in streams if s.n_bars > 0)
    data_end = pd.Timestamp(data_end_ns, unit="ns", tz="UTC")

    def _generate(anchor: pd.Timestamp) -> list[WalkForwardFold]:
        out: list[WalkForwardFold] = []
        cursor = anchor
        idx = 1
        while True:
            tr_start = cursor
            tr_end = tr_start + pd.DateOffset(months=train_months)
            te_start = tr_end
            te_end_nominal = te_start + pd.DateOffset(months=test_months)
            if te_start >= data_end:
                break
            te_end = min(te_end_nominal, data_end)
            span_days = (te_end - te_start).total_seconds() / 86_400.0
            if span_days < min_last_test_days:
                break
            out.append(
                WalkForwardFold(
                    fold_idx=idx,
                    train_start_utc=tr_start.to_pydatetime(),
                    train_end_utc=tr_end.to_pydatetime(),
                    test_start_utc=te_start.to_pydatetime(),
                    test_end_utc=te_end.to_pydatetime(),
                )
            )
            if te_end >= data_end:
                break
            cursor = cursor + pd.DateOffset(months=step_months)
            idx += 1
        return out

    if align_to_month_start:
        aligned_anchor = _ceil_to_month_start(earliest_valid)
        aligned_folds = _generate(aligned_anchor)
        if aligned_folds:
            return aligned_folds

    return _generate(earliest_valid)


def _train_selection_sort_key(
    item: tuple[TrendBreakoutParams, TrendBreakoutMetrics],
) -> tuple[float, float, float, int, float]:
    """Deterministic risk-adjusted selection key (higher is better)."""
    p, m = item
    if m.profit_factor is None:
        pf_val = 1e9 if m.net_pnl_usd > 0.0 else 0.0
    else:
        pf_val = min(float(m.profit_factor), 1e9)
    return (
        round(float(m.sharpe_ratio), 12),
        round(pf_val, 12),
        round(float(m.expectancy_r), 12),
        p.entry_lookback,
        float(p.atr_sl_mult),
    )


def select_best_train_params(
    streams: Sequence[TrendBreakoutStream],
    *,
    fold: WalkForwardFold,
    param_grid: Sequence[TrendBreakoutParams],
    backtest_config: BacktestConfig | None = None,
    risk_config: RiskConfig | None = None,
    min_train_trades: int = 1,
) -> WalkForwardFoldDecision:
    """Evaluate every grid combination strictly inside ``[train_start, train_end)`` (0% leakage).

    Sets ``hard_close_at_ns = fold.train_end_ns`` so NO bar closing after ``train_end_utc``
    is ever inspected during parameter selection.
    """
    if not param_grid:
        raise ValueError("param_grid must contain at least one TrendBreakoutParams candidate.")

    bt_cfg = backtest_config or BacktestConfig()
    rsk_cfg = risk_config or RiskConfig()
    tr_start_ns = fold.train_start_ns
    tr_end_ns = fold.train_end_ns

    grid_results: list[tuple[TrendBreakoutParams, TrendBreakoutMetrics]] = []
    for candidate in param_grid:
        res = simulate_trend_breakout_portfolio(
            streams,
            params=candidate,
            backtest_config=bt_cfg,
            risk_config=rsk_cfg,
            entry_start_ns=tr_start_ns,
            entry_end_ns=tr_end_ns,
            hard_close_at_ns=tr_end_ns,
            start_utc_override=fold.train_start_utc,
            end_utc_override=fold.train_end_utc,
        )
        met = compute_trend_breakout_metrics(
            label=f"F{fold.fold_idx:02d}_TRAIN_{candidate.label}",
            trades=res.trades,
            equity_curve=res.equity_curve,
            initial_equity_usd=bt_cfg.initial_equity_usd,
            start_utc=fold.train_start_utc,
            end_utc=fold.train_end_utc,
            order_records=res.order_records,
            max_concurrent_open_positions=res.max_concurrent_open_positions,
            max_open_risk_pct=res.max_open_risk_pct,
        )
        grid_results.append((candidate, met))

    eligible = [pair for pair in grid_results if pair[1].trades >= min_train_trades]
    fallback_used = False
    if not eligible:
        fallback_used = True
        eligible = [pair for pair in grid_results if pair[1].trades > 0]
    if not eligible:
        eligible = list(grid_results)

    best_params, best_metrics = max(eligible, key=_train_selection_sort_key)
    return WalkForwardFoldDecision(
        fold=fold,
        selected_params=best_params,
        train_metrics=best_metrics,
        fallback_used=fallback_used,
        grid_results=grid_results,
    )


def run_rolling_walkforward(
    streams: Sequence[TrendBreakoutStream],
    *,
    entry_tf: str,
    exit_mode: ExitMode = "chandelier",
    macro_ema_period: int = 200,
    param_grid: Sequence[TrendBreakoutParams] | None = None,
    baseline_params: TrendBreakoutParams | None = None,
    backtest_config: BacktestConfig | None = None,
    risk_config: RiskConfig | None = None,
    train_months: int = 12,
    test_months: int = 3,
    step_months: int = 3,
    min_train_trades: int | None = None,
    align_to_month_start: bool = True,
) -> WalkForwardReport:
    """Execute strict chronological Rolling Walk-Forward plus unoptimized median baseline."""
    tf_norm = entry_tf.strip().lower()
    bt_cfg = backtest_config or BacktestConfig()
    rsk_cfg = risk_config or RiskConfig()
    grid = (
        list(param_grid)
        if param_grid is not None
        else default_param_grid(tf_norm, exit_mode=exit_mode, macro_ema_period=macro_ema_period)
    )
    median_p = (
        baseline_params
        if baseline_params is not None
        else default_median_params(tf_norm, exit_mode=exit_mode, macro_ema_period=macro_ema_period)
    )
    min_trades = (
        MIN_TRAIN_TRADES_BY_TF.get(tf_norm, 10)
        if min_train_trades is None
        else int(min_train_trades)
    )

    max_lb = max(max(p.entry_lookback for p in grid), median_p.entry_lookback)
    folds = build_walkforward_folds(
        streams,
        max_entry_lookback=max_lb,
        train_months=train_months,
        test_months=test_months,
        step_months=step_months,
        align_to_month_start=align_to_month_start,
    )
    if not folds:
        raise ValueError(f"Insufficient history on '{tf_norm}' to construct any walk-forward fold.")

    decisions = [
        select_best_train_params(
            streams,
            fold=fold,
            param_grid=grid,
            backtest_config=bt_cfg,
            risk_config=rsk_cfg,
            min_train_trades=min_trades,
        )
        for fold in folds
    ]

    oos_start_utc = folds[0].test_start_utc
    oos_end_utc = folds[-1].test_end_utc
    oos_start_ns = folds[0].test_start_ns
    oos_end_ns = folds[-1].test_end_ns

    # For continuous stitched execution, open trades ride across fold boundaries under
    # the frozen (N*, k*) locked when they were entered (no artificial quarterly truncation).
    schedule: list[tuple[int | None, int, int, TrendBreakoutParams]] = []
    for idx, dec in enumerate(decisions):
        f = dec.fold
        end_ns = f.test_end_ns + (1 if idx == len(decisions) - 1 else 0)
        schedule.append((f.fold_idx, f.test_start_ns, end_ns, dec.selected_params))

    wf_result = simulate_trend_breakout_portfolio(
        streams,
        fold_schedule=schedule,
        backtest_config=bt_cfg,
        risk_config=rsk_cfg,
        start_utc_override=oos_start_utc,
        end_utc_override=oos_end_utc,
    )
    wf_end_utc = max([oos_end_utc, *(t.exit_time_utc for t in wf_result.trades)])
    wf_metrics = compute_trend_breakout_metrics(
        label=f"{tf_norm} Adaptive WF ({exit_mode})",
        trades=wf_result.trades,
        equity_curve=wf_result.equity_curve,
        initial_equity_usd=bt_cfg.initial_equity_usd,
        start_utc=oos_start_utc,
        end_utc=wf_end_utc,
        order_records=wf_result.order_records,
        max_concurrent_open_positions=wf_result.max_concurrent_open_positions,
        max_open_risk_pct=wf_result.max_open_risk_pct,
    )
    wf_stress = compute_funding_stress_metrics(
        label=f"{tf_norm} Adaptive WF [Stress -0.01%/8h L]",
        trades=wf_result.trades,
        initial_equity_usd=bt_cfg.initial_equity_usd,
        start_utc=oos_start_utc,
        end_utc=wf_end_utc,
        max_concurrent_open_positions=wf_result.max_concurrent_open_positions,
        max_open_risk_pct=wf_result.max_open_risk_pct,
    )

    base_result = simulate_trend_breakout_portfolio(
        streams,
        params=median_p,
        backtest_config=bt_cfg,
        risk_config=rsk_cfg,
        entry_start_ns=oos_start_ns,
        entry_end_ns=oos_end_ns + 1,
        start_utc_override=oos_start_utc,
        end_utc_override=oos_end_utc,
    )
    base_end_utc = max([oos_end_utc, *(t.exit_time_utc for t in base_result.trades)])
    base_metrics = compute_trend_breakout_metrics(
        label=f"{tf_norm} Median Fixed ({median_p.label})",
        trades=base_result.trades,
        equity_curve=base_result.equity_curve,
        initial_equity_usd=bt_cfg.initial_equity_usd,
        start_utc=oos_start_utc,
        end_utc=base_end_utc,
        order_records=base_result.order_records,
        max_concurrent_open_positions=base_result.max_concurrent_open_positions,
        max_open_risk_pct=base_result.max_open_risk_pct,
    )
    base_stress = compute_funding_stress_metrics(
        label=f"{tf_norm} Median Fixed [Stress -0.01%/8h L]",
        trades=base_result.trades,
        initial_equity_usd=bt_cfg.initial_equity_usd,
        start_utc=oos_start_utc,
        end_utc=base_end_utc,
        max_concurrent_open_positions=base_result.max_concurrent_open_positions,
        max_open_risk_pct=base_result.max_open_risk_pct,
    )

    return WalkForwardReport(
        entry_tf=tf_norm,
        exit_mode=exit_mode,
        macro_ema_period=macro_ema_period,
        folds=decisions,
        wf_result=wf_result,
        wf_metrics=wf_metrics,
        wf_stress_metrics=wf_stress,
        baseline_params=median_p,
        baseline_result=base_result,
        baseline_metrics=base_metrics,
        baseline_stress_metrics=base_stress,
    )

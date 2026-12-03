"""Pydantic v2 schemas for the Phase 3 deterministic event-driven backtester."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

from src.strategy.schemas import Direction, SetupTier, SetupType


class ExecutionVariant(StrEnum):
    """A/B execution entry variants (SPEC.md Section 9.1)."""

    CLOSED_CANDLE = "closed_candle"
    CAUSAL_LIMIT = "causal_limit"


class ExitReason(StrEnum):
    """Final exit classification of a simulated trade."""

    SL = "SL"
    TP1_THEN_TP2 = "TP1_THEN_TP2"
    TP1_THEN_BE = "TP1_THEN_BE"
    TP1_THEN_BAND_EXIT = "TP1_THEN_BAND_EXIT"
    END_OF_DATA = "END_OF_DATA"
    TP1_THEN_EOD = "TP1_THEN_EOD"


class OrderOutcome(StrEnum):
    """Deterministic lifecycle outcome of each CONFIRMED candidate signal."""

    FILLED = "FILLED"
    EXPIRED_TTL = "EXPIRED_TTL"
    EXPIRED_POST_ONLY = "EXPIRED_POST_ONLY"
    SKIPPED_CONCURRENT = "SKIPPED_CONCURRENT"
    SKIPPED_GAP_PAST_SL = "SKIPPED_GAP_PAST_SL"
    SKIPPED_GAP_PAST_TP1 = "SKIPPED_GAP_PAST_TP1"
    SKIPPED_NO_NEXT_BAR = "SKIPPED_NO_NEXT_BAR"
    SKIPPED_INVALID_GEOMETRY = "SKIPPED_INVALID_GEOMETRY"
    SKIPPED_ZERO_EQUITY = "SKIPPED_ZERO_EQUITY"


class SimulatedTrade(BaseModel):
    """Complete audit record of a single closed simulated trade.

    Accounting identity guaranteed to float precision (``1e-9``):
        ``net_pnl_usd == gross_pnl_usd - slippage_usd - fees_usd + funding_pnl_usd``
    where ``gross_pnl_usd`` is computed strictly from un-slipped raw entry/exit prices,
    ``slippage_usd >= 0``, ``fees_usd >= 0``, and ``funding_pnl_usd`` is signed
    (``+`` received, ``-`` paid).
    """

    signal_id: str = Field(..., min_length=1)
    symbol: str = Field(..., min_length=1)
    entry_tf: str = Field(..., min_length=1)
    variant: ExecutionVariant
    setup_type: SetupType
    direction: Direction
    tier: SetupTier
    wide_band_caution: bool
    htf_confluence_score: float = Field(..., ge=0.0, le=100.0)
    sample_split: Literal["FULL", "IS", "OOS"] = "FULL"
    crosses_split: bool = False

    signal_bar_idx: int = Field(..., ge=0)
    signal_time_utc: datetime
    entry_bar_idx: int = Field(..., ge=0)
    entry_time_utc: datetime
    tp1_bar_idx: int | None = None
    tp1_time_utc: datetime | None = None
    exit_bar_idx: int = Field(..., ge=0)
    exit_time_utc: datetime
    hold_hours: float = Field(..., ge=0.0)

    signal_close_price: float = Field(..., gt=0.0)
    raw_entry_price: float = Field(..., gt=0.0)
    entry_fill_price: float = Field(..., gt=0.0)
    sl_price: float = Field(..., gt=0.0)
    be_stop_price: float | None = None
    tp1_price: float = Field(..., gt=0.0)
    tp2_price: float = Field(..., gt=0.0)
    runner_raw_exit_price: float = Field(..., gt=0.0)
    runner_exit_fill_price: float = Field(..., gt=0.0)

    equity_at_entry_usd: float = Field(..., gt=0.0)
    effective_risk_pct: float = Field(..., gt=0.0, le=1.0)
    initial_risk_usd: float = Field(..., gt=0.0)
    entry_notional_usd: float = Field(..., ge=0.0)
    entry_qty: float = Field(..., ge=0.0)
    effective_leverage: float = Field(..., ge=0.0)
    leverage_capped: bool = False

    tp1_hit: bool
    exit_reason: ExitReason
    gross_pnl_usd: float
    slippage_usd: float = Field(..., ge=0.0)
    fees_usd: float = Field(..., ge=0.0)
    funding_pnl_usd: float
    net_pnl_usd: float
    r_multiple: float
    base_r_multiple: float
    equity_after_exit_usd: float

    funding_events_expected: int = Field(default=0, ge=0)
    funding_events_matched: int = Field(default=0, ge=0)
    funding_events_missing: int = Field(default=0, ge=0)


class EquityPoint(BaseModel):
    """Single point on a realized equity and cumulative-R curve."""

    timestamp_utc: datetime
    equity_usd: float
    drawdown_pct: float = Field(..., ge=0.0)
    cumulative_r: float
    event_type: Literal["INIT", "TP1_PARTIAL", "EXIT"]
    signal_id: str | None = None
    symbol: str | None = None
    entry_tf: str | None = None


class BacktestMetrics(BaseModel):
    """Comprehensive performance, cost, execution, and funding coverage metrics."""

    label: str
    start_utc: datetime | None = None
    end_utc: datetime | None = None
    initial_equity_usd: float = Field(..., gt=0.0)
    final_equity_usd: float
    trades: int = Field(..., ge=0)
    win_rate: float = Field(..., ge=0.0, le=1.0)
    avg_win_r: float
    avg_loss_r: float
    expectancy_r: float
    profit_factor: float | None = None
    net_pnl_usd: float
    net_pnl_pct: float
    total_gross_pnl_usd: float
    total_fees_usd: float = Field(..., ge=0.0)
    total_slippage_usd: float = Field(..., ge=0.0)
    total_funding_usd: float
    max_drawdown_pct: float = Field(..., ge=0.0)
    sharpe_ratio: float
    sortino_ratio: float
    max_losing_streak: int = Field(..., ge=0)
    avg_hold_hours: float = Field(..., ge=0.0)
    tp1_hit_rate_pct: float = Field(..., ge=0.0, le=100.0)
    total_r: float = 0.0
    calendar_days: int = Field(default=0, ge=0)

    # Order execution & fill-rate telemetry
    signals_total: int = Field(default=0, ge=0)
    orders_placed: int = Field(default=0, ge=0)
    orders_filled: int = Field(default=0, ge=0)
    orders_expired_ttl: int = Field(default=0, ge=0)
    orders_expired_post_only: int = Field(default=0, ge=0)
    skipped_concurrent: int = Field(default=0, ge=0)
    skipped_gap: int = Field(default=0, ge=0)
    limit_fill_rate_pct: float | None = None

    # Portfolio concurrency & open risk telemetry
    max_concurrent_open_positions: int = Field(default=0, ge=0)
    max_open_risk_pct: float = Field(default=0.0, ge=0.0)

    # Funding rate coverage telemetry (SPEC.md Section 9.1 #5)
    funding_events_expected: int = Field(default=0, ge=0)
    funding_events_matched: int = Field(default=0, ge=0)
    funding_events_missing: int = Field(default=0, ge=0)
    funding_coverage_pct: float | None = None

    exit_reason_counts: dict[str, int] = Field(default_factory=dict)


class BreakdownRow(BaseModel):
    """Summary metrics for a single slice (symbol, timeframe, setup, tier, or score bucket)."""

    group: str
    bucket: str
    trades: int = Field(..., ge=0)
    win_rate: float = Field(..., ge=0.0, le=1.0)
    avg_win_r: float
    avg_loss_r: float
    expectancy_r: float
    total_r: float
    profit_factor: float | None = None
    net_pnl_usd: float
    total_fees_usd: float = Field(..., ge=0.0)
    total_slippage_usd: float = Field(..., ge=0.0)
    total_funding_usd: float
    tp1_hit_rate_pct: float = Field(..., ge=0.0, le=100.0)
    avg_hold_hours: float = Field(..., ge=0.0)


class SignalOrderRecord(BaseModel):
    """Audit record capturing the outcome of every evaluated CONFIRMED signal."""

    signal_id: str
    symbol: str
    entry_tf: str
    signal_time_utc: datetime
    variant: ExecutionVariant
    outcome: OrderOutcome
    limit_price: float | None = None


class SimulationResult(BaseModel):
    """Raw output of ``simulate_stream()`` or ``simulate_portfolio()``."""

    variant: ExecutionVariant
    initial_equity_usd: float = Field(..., gt=0.0)
    final_equity_usd: float
    start_utc: datetime | None = None
    end_utc: datetime | None = None
    trades: list[SimulatedTrade] = Field(default_factory=list)
    equity_curve: list[EquityPoint] = Field(default_factory=list)
    order_records: list[SignalOrderRecord] = Field(default_factory=list)
    max_concurrent_open_positions: int = Field(default=0, ge=0)
    max_open_risk_pct: float = Field(default=0.0, ge=0.0)
    stream_bar_ranges: dict[str, tuple[datetime, datetime, int]] = Field(default_factory=dict)


class TimeframeISOOSReport(BaseModel):
    """Isolated per-timeframe chronological Full / In-Sample (70%) / Out-of-Sample (30%) report."""

    timeframe: str
    variant: ExecutionVariant
    split_time_utc: datetime
    start_utc: datetime
    end_utc: datetime
    full_metrics: BacktestMetrics
    is_metrics: BacktestMetrics
    oos_metrics: BacktestMetrics
    trades_crossing_split: int = Field(default=0, ge=0)
    full_equity_curve: list[EquityPoint] = Field(default_factory=list)
    is_equity_curve: list[EquityPoint] = Field(default_factory=list)
    oos_equity_curve: list[EquityPoint] = Field(default_factory=list)

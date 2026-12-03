"""Deterministic Phase 3 backtest metrics, breakdowns, and strict chronological IS/OOS splits."""

from __future__ import annotations

import math
from collections import Counter
from datetime import datetime

import numpy as np
import pandas as pd

from src.backtest.schemas import (
    BacktestMetrics,
    BreakdownRow,
    EquityPoint,
    ExecutionVariant,
    OrderOutcome,
    SignalOrderRecord,
    SimulatedTrade,
    SimulationResult,
    TimeframeISOOSReport,
)
from src.backtest.simulator import StreamInput, simulate_portfolio
from src.config import BacktestConfig, RiskConfig

CONFLUENCE_BUCKET_ORDER = ("<50", "50-75", ">=75")


def confluence_score_bucket(score: float) -> str:
    """Map an HTF confluence score (0..100) into mutually exclusive diagnostic buckets."""
    if score < 50.0:
        return "<50"
    if score < 75.0:
        return "50-75"
    return ">=75"


def compute_chronological_split_time(
    streams: list[StreamInput],
    oos_split_ratio: float = 0.30,
) -> tuple[datetime, datetime, datetime]:
    """Compute a strict chronological ``(start_utc, split_time_utc, end_utc)`` for same-TF streams.

    Never shuffles bars. ``split_time_utc`` is the bar ``close_time_utc`` at index
    ``floor((1 - oos_split_ratio) * n_unique_bars) - 1`` (clamped into ``[0, n - 2]`` when
    ``n >= 2``) so the first ~70% of bars form In-Sample (``entry_time_utc <= split_time_utc``)
    and the trailing ~30% form Out-of-Sample (``entry_time_utc > split_time_utc``).
    """
    if not (0.0 < oos_split_ratio < 1.0):
        raise ValueError(f"oos_split_ratio must be in (0, 1), got {oos_split_ratio}")

    non_empty = [s for s in streams if s.n_bars > 0]
    if not non_empty:
        raise ValueError("Cannot compute chronological split on empty streams.")

    tfs = {s.entry_tf for s in non_empty}
    if len(tfs) > 1:
        raise ValueError(
            f"Chronological IS/OOS split must be computed per single timeframe to avoid "
            f"calendar-period mixing; received timeframes={sorted(tfs)}."
        )

    all_close_ns = np.unique(np.concatenate([s.close_ns for s in non_empty]))
    all_open_ns = min(int(s.open_ns[0]) for s in non_empty)
    n = len(all_close_ns)
    if n == 1:
        ts = pd.Timestamp(int(all_close_ns[0]), unit="ns", tz="UTC").to_pydatetime()
        return pd.Timestamp(all_open_ns, unit="ns", tz="UTC").to_pydatetime(), ts, ts

    is_count = math.floor((1.0 - oos_split_ratio) * n)
    split_idx = max(0, min(n - 2, is_count - 1))
    start_utc = pd.Timestamp(all_open_ns, unit="ns", tz="UTC").to_pydatetime()
    split_utc = pd.Timestamp(int(all_close_ns[split_idx]), unit="ns", tz="UTC").to_pydatetime()
    end_utc = pd.Timestamp(int(all_close_ns[-1]), unit="ns", tz="UTC").to_pydatetime()
    return start_utc, split_utc, end_utc


def compute_daily_returns_all_calendar_days(
    *,
    equity_curve: list[EquityPoint],
    initial_equity_usd: float,
    start_utc: datetime | None,
    end_utc: datetime | None,
) -> tuple[np.ndarray, int]:
    """Compute daily realized percentage returns across ALL calendar days in ``[start, end]``.

    Calendar days with no closed trade / equity event are explicitly padded with ``0.0``
    daily return so Sharpe and Sortino ratios honestly reflect flat holding periods.
    """
    if start_utc is None or end_utc is None or initial_equity_usd <= 0.0:
        return np.empty(0, dtype=np.float64), 0

    start_day = pd.Timestamp(start_utc).tz_convert("UTC").floor("D")
    end_day = pd.Timestamp(end_utc).tz_convert("UTC").floor("D")
    if end_day < start_day:
        return np.empty(0, dtype=np.float64), 0

    all_days = pd.date_range(start=start_day, end=end_day, freq="D", tz="UTC")
    n_days = len(all_days)
    if n_days == 0:
        return np.empty(0, dtype=np.float64), 0

    # Record last realized equity observed on each UTC calendar day.
    eod_by_day: dict[pd.Timestamp, float] = {}
    for pt in equity_curve:
        day = pd.Timestamp(pt.timestamp_utc).tz_convert("UTC").floor("D")
        eod_by_day[day] = float(pt.equity_usd)

    # Prepend anchor equity prior to `start_day` so returns on `start_day` itself are captured.
    eq_series = np.empty(n_days + 1, dtype=np.float64)
    running_eq = float(initial_equity_usd)
    eq_series[0] = running_eq
    for idx, day in enumerate(all_days):
        if day in eod_by_day:
            running_eq = eod_by_day[day]
        eq_series[idx + 1] = running_eq

    prev = eq_series[:-1]
    curr = eq_series[1:]
    daily_returns = np.where(prev > 0.0, (curr - prev) / prev, 0.0)
    return daily_returns, n_days


def _rebase_trades_and_equity(
    trades: list[SimulatedTrade],
    *,
    initial_equity_usd: float,
    start_utc: datetime,
    split_label: str,
) -> tuple[list[SimulatedTrade], list[EquityPoint], float]:
    """Deterministically rebase a chronological subset of trades to start from ``initial_equity_usd``.

    Preserves exact uncompounded ``r_multiple``, ``effective_risk_pct``, win/loss flags,
    cost ratios, and exit ordering while scaling dollar PnL/costs proportionally to the
    isolated compounding equity curve.
    """
    ordered = sorted(trades, key=lambda t: (t.exit_time_utc, t.entry_time_utc, t.signal_id))
    eq = float(initial_equity_usd)
    peak = eq
    cum_r = 0.0
    rebased: list[SimulatedTrade] = []
    curve: list[EquityPoint] = [
        EquityPoint(
            timestamp_utc=start_utc,
            equity_usd=eq,
            drawdown_pct=0.0,
            cumulative_r=0.0,
            event_type="INIT",
        )
    ]

    for t in ordered:
        scale = (eq / t.equity_at_entry_usd) if (t.equity_at_entry_usd > 0.0 and eq > 0.0) else 0.0
        gross = t.gross_pnl_usd * scale
        slip = t.slippage_usd * scale
        fees = t.fees_usd * scale
        funding = t.funding_pnl_usd * scale
        net = gross - slip - fees + funding
        eq_before = eq
        eq = eq + net
        cum_r += t.r_multiple
        peak = max(peak, eq)
        dd_pct = ((peak - eq) / peak * 100.0) if peak > 0.0 else 0.0

        rebased.append(
            t.model_copy(
                update={
                    "sample_split": split_label,
                    "equity_at_entry_usd": max(eq_before, 1e-12),
                    "initial_risk_usd": max(eq_before * t.effective_risk_pct, 1e-12),
                    "entry_notional_usd": t.entry_notional_usd * scale,
                    "entry_qty": t.entry_qty * scale,
                    "gross_pnl_usd": gross,
                    "slippage_usd": slip,
                    "fees_usd": fees,
                    "funding_pnl_usd": funding,
                    "net_pnl_usd": net,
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

    return rebased, curve, eq


def _compute_max_losing_streak(trades: list[SimulatedTrade]) -> int:
    ordered = sorted(trades, key=lambda t: (t.exit_time_utc, t.entry_time_utc, t.signal_id))
    best = 0
    current = 0
    for t in ordered:
        if t.net_pnl_usd < 0.0:
            current += 1
            best = max(best, current)
        else:
            current = 0
    return best


def _compute_profit_factor(trades: list[SimulatedTrade]) -> float | None:
    wins_usd = sum(t.net_pnl_usd for t in trades if t.net_pnl_usd > 0.0)
    losses_usd = abs(sum(t.net_pnl_usd for t in trades if t.net_pnl_usd < 0.0))
    if losses_usd == 0.0:
        return None if wins_usd > 0.0 else 0.0
    return wins_usd / losses_usd


def compute_metrics(
    *,
    label: str,
    trades: list[SimulatedTrade],
    equity_curve: list[EquityPoint],
    initial_equity_usd: float,
    start_utc: datetime | None,
    end_utc: datetime | None,
    order_records: list[SignalOrderRecord] | None = None,
    max_concurrent_open_positions: int = 0,
    max_open_risk_pct: float = 0.0,
) -> BacktestMetrics:
    """Compute all 15 mandatory Phase 3 metrics plus Sortino, fill-rate, and funding telemetry."""
    n = len(trades)
    wins = [t for t in trades if t.net_pnl_usd > 0.0]
    losses = [t for t in trades if t.net_pnl_usd < 0.0]

    win_rate = (len(wins) / n) if n > 0 else 0.0
    avg_win_r = float(np.mean([t.r_multiple for t in wins])) if wins else 0.0
    avg_loss_r = float(np.mean([t.r_multiple for t in losses])) if losses else 0.0
    expectancy_r = float(np.mean([t.r_multiple for t in trades])) if n > 0 else 0.0
    total_r = float(sum(t.r_multiple for t in trades))
    profit_factor = _compute_profit_factor(trades)

    total_gross = float(sum(t.gross_pnl_usd for t in trades))
    total_fees = float(sum(t.fees_usd for t in trades))
    total_slip = float(sum(t.slippage_usd for t in trades))
    total_funding = float(sum(t.funding_pnl_usd for t in trades))
    net_pnl_usd = float(sum(t.net_pnl_usd for t in trades))
    final_equity = initial_equity_usd + net_pnl_usd
    net_pnl_pct = (net_pnl_usd / initial_equity_usd * 100.0) if initial_equity_usd > 0.0 else 0.0

    # Peak-to-trough max drawdown % across the realized equity curve.
    peak = initial_equity_usd
    max_dd_pct = 0.0
    for pt in equity_curve:
        peak = max(peak, pt.equity_usd)
        if peak > 0.0:
            dd = (peak - pt.equity_usd) / peak * 100.0
            max_dd_pct = max(max_dd_pct, dd)

    # Honest Sharpe & Sortino across ALL calendar days (flat days padded with 0.0).
    daily_returns, n_cal_days = compute_daily_returns_all_calendar_days(
        equity_curve=equity_curve,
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

    max_losing_streak = _compute_max_losing_streak(trades)
    avg_hold_hours = float(np.mean([t.hold_hours for t in trades])) if n > 0 else 0.0
    tp1_hit_rate_pct = (sum(1 for t in trades if t.tp1_hit) / n * 100.0) if n > 0 else 0.0

    # Order lifecycle / fill-rate telemetry.
    recs = order_records or []
    outcome_counts = Counter(r.outcome for r in recs)
    filled = outcome_counts[OrderOutcome.FILLED]
    exp_ttl = outcome_counts[OrderOutcome.EXPIRED_TTL]
    exp_po = outcome_counts[OrderOutcome.EXPIRED_POST_ONLY]
    skip_conc = outcome_counts[OrderOutcome.SKIPPED_CONCURRENT]
    skip_gap = (
        outcome_counts[OrderOutcome.SKIPPED_GAP_PAST_SL]
        + outcome_counts[OrderOutcome.SKIPPED_GAP_PAST_TP1]
    )
    orders_placed = filled + exp_ttl + exp_po
    fill_rate_pct = (filled / orders_placed * 100.0) if orders_placed > 0 else None

    # Funding coverage telemetry.
    f_exp = sum(t.funding_events_expected for t in trades)
    f_match = sum(t.funding_events_matched for t in trades)
    f_miss = sum(t.funding_events_missing for t in trades)
    f_cov_pct = (f_match / f_exp * 100.0) if f_exp > 0 else None

    exit_counts = dict(sorted(Counter(t.exit_reason.value for t in trades).items()))

    return BacktestMetrics(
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
        profit_factor=profit_factor,
        net_pnl_usd=net_pnl_usd,
        net_pnl_pct=net_pnl_pct,
        total_gross_pnl_usd=total_gross,
        total_fees_usd=total_fees,
        total_slippage_usd=total_slip,
        total_funding_usd=total_funding,
        max_drawdown_pct=max_dd_pct,
        sharpe_ratio=sharpe,
        sortino_ratio=sortino,
        max_losing_streak=max_losing_streak,
        avg_hold_hours=avg_hold_hours,
        tp1_hit_rate_pct=tp1_hit_rate_pct,
        total_r=total_r,
        calendar_days=n_cal_days,
        signals_total=len(recs),
        orders_placed=orders_placed,
        orders_filled=filled,
        orders_expired_ttl=exp_ttl,
        orders_expired_post_only=exp_po,
        skipped_concurrent=skip_conc,
        skipped_gap=skip_gap,
        limit_fill_rate_pct=fill_rate_pct,
        max_concurrent_open_positions=max_concurrent_open_positions,
        max_open_risk_pct=max_open_risk_pct,
        funding_events_expected=f_exp,
        funding_events_matched=f_match,
        funding_events_missing=f_miss,
        funding_coverage_pct=f_cov_pct,
        exit_reason_counts=exit_counts,
    )


def compute_metrics_from_simulation(
    sim: SimulationResult,
    *,
    label: str = "FULL",
) -> BacktestMetrics:
    """Compute ``BacktestMetrics`` directly from a ``SimulationResult``."""
    return compute_metrics(
        label=label,
        trades=sim.trades,
        equity_curve=sim.equity_curve,
        initial_equity_usd=sim.initial_equity_usd,
        start_utc=sim.start_utc,
        end_utc=sim.end_utc,
        order_records=sim.order_records,
        max_concurrent_open_positions=sim.max_concurrent_open_positions,
        max_open_risk_pct=sim.max_open_risk_pct,
    )


def evaluate_timeframe_is_oos(
    *,
    timeframe: str,
    tf_streams: list[StreamInput],
    variant: ExecutionVariant,
    backtest_config: BacktestConfig | None = None,
    risk_config: RiskConfig | None = None,
) -> TimeframeISOOSReport:
    """Evaluate a single isolated timeframe with strict chronological 70% IS / 30% OOS split.

    All streams in ``tf_streams`` must share the exact same ``timeframe`` so IS/OOS cutoffs
    never mix distinct calendar date ranges across timeframes. Both IS and OOS equity curves
    are independently rebased from ``backtest_config.initial_equity_usd``.
    """
    bt_cfg = backtest_config or BacktestConfig()
    rsk_cfg = risk_config or RiskConfig()
    tf_norm = timeframe.strip().lower()
    matching = [s for s in tf_streams if s.entry_tf == tf_norm and s.n_bars > 0]
    if not matching:
        raise ValueError(f"No non-empty streams provided for timeframe '{tf_norm}'.")

    start_utc, split_utc, end_utc = compute_chronological_split_time(
        matching, oos_split_ratio=bt_cfg.oos_split_ratio
    )
    full_sim = simulate_portfolio(
        matching,
        variant=variant,
        backtest_config=bt_cfg,
        risk_config=rsk_cfg,
    )

    is_raw: list[SimulatedTrade] = []
    oos_raw: list[SimulatedTrade] = []
    crossing = 0
    is_filled_ids: set[str] = set()
    oos_filled_ids: set[str] = set()

    for t in full_sim.trades:
        crosses = t.entry_time_utc <= split_utc < t.exit_time_utc
        if crosses:
            crossing += 1
        if t.entry_time_utc <= split_utc:
            is_raw.append(t.model_copy(update={"sample_split": "IS", "crosses_split": crosses}))
            is_filled_ids.add(t.signal_id)
        else:
            oos_raw.append(t.model_copy(update={"sample_split": "OOS", "crosses_split": False}))
            oos_filled_ids.add(t.signal_id)

    is_orders: list[SignalOrderRecord] = []
    oos_orders: list[SignalOrderRecord] = []
    for rec in full_sim.order_records:
        if rec.signal_id in is_filled_ids:
            is_orders.append(rec)
        elif rec.signal_id in oos_filled_ids:
            oos_orders.append(rec)
        elif rec.signal_time_utc <= split_utc:
            is_orders.append(rec)
        else:
            oos_orders.append(rec)

    is_trades, is_curve, _ = _rebase_trades_and_equity(
        is_raw,
        initial_equity_usd=bt_cfg.initial_equity_usd,
        start_utc=start_utc,
        split_label="IS",
    )
    oos_trades, oos_curve, _ = _rebase_trades_and_equity(
        oos_raw,
        initial_equity_usd=bt_cfg.initial_equity_usd,
        start_utc=split_utc,
        split_label="OOS",
    )

    full_metrics = compute_metrics_from_simulation(full_sim, label=f"{tf_norm} FULL")
    is_metrics = compute_metrics(
        label=f"{tf_norm} IS ({round((1.0 - bt_cfg.oos_split_ratio) * 100)}%)",
        trades=is_trades,
        equity_curve=is_curve,
        initial_equity_usd=bt_cfg.initial_equity_usd,
        start_utc=start_utc,
        end_utc=split_utc,
        order_records=is_orders,
    )
    oos_metrics = compute_metrics(
        label=f"{tf_norm} OOS ({round(bt_cfg.oos_split_ratio * 100)}%)",
        trades=oos_trades,
        equity_curve=oos_curve,
        initial_equity_usd=bt_cfg.initial_equity_usd,
        start_utc=split_utc,
        end_utc=end_utc,
        order_records=oos_orders,
    )

    return TimeframeISOOSReport(
        timeframe=tf_norm,
        variant=variant,
        split_time_utc=split_utc,
        start_utc=start_utc,
        end_utc=end_utc,
        full_metrics=full_metrics,
        is_metrics=is_metrics,
        oos_metrics=oos_metrics,
        trades_crossing_split=crossing,
        full_equity_curve=full_sim.equity_curve,
        is_equity_curve=is_curve,
        oos_equity_curve=oos_curve,
    )


def compute_breakdown(
    trades: list[SimulatedTrade],
    *,
    group_name: str,
    bucket_order: tuple[str, ...] | None = None,
) -> list[BreakdownRow]:
    """Compute grouped diagnostic metrics across a trade list."""
    grouped: dict[str, list[SimulatedTrade]] = {}
    for t in trades:
        if group_name == "symbol":
            key = t.symbol
        elif group_name == "timeframe":
            key = t.entry_tf
        elif group_name == "setup_type":
            key = t.setup_type.value
        elif group_name == "tier":
            key = t.tier.value
        elif group_name == "htf_confluence_score":
            key = confluence_score_bucket(t.htf_confluence_score)
        elif group_name == "exit_reason":
            key = t.exit_reason.value
        else:
            raise ValueError(f"Unsupported breakdown group_name: '{group_name}'")
        grouped.setdefault(key, []).append(t)

    if bucket_order is not None:
        ordered_keys = list(bucket_order) + [k for k in sorted(grouped) if k not in bucket_order]
    else:
        ordered_keys = sorted(grouped)

    rows: list[BreakdownRow] = []
    for key in ordered_keys:
        bucket_trades = grouped.get(key, [])
        n = len(bucket_trades)
        if n == 0 and bucket_order is None:
            continue
        wins = [t for t in bucket_trades if t.net_pnl_usd > 0.0]
        losses = [t for t in bucket_trades if t.net_pnl_usd < 0.0]
        rows.append(
            BreakdownRow(
                group=group_name,
                bucket=key,
                trades=n,
                win_rate=(len(wins) / n) if n > 0 else 0.0,
                avg_win_r=float(np.mean([t.r_multiple for t in wins])) if wins else 0.0,
                avg_loss_r=float(np.mean([t.r_multiple for t in losses])) if losses else 0.0,
                expectancy_r=float(np.mean([t.r_multiple for t in bucket_trades])) if n > 0 else 0.0,
                total_r=float(sum(t.r_multiple for t in bucket_trades)),
                profit_factor=_compute_profit_factor(bucket_trades) if n > 0 else 0.0,
                net_pnl_usd=float(sum(t.net_pnl_usd for t in bucket_trades)),
                total_fees_usd=float(sum(t.fees_usd for t in bucket_trades)),
                total_slippage_usd=float(sum(t.slippage_usd for t in bucket_trades)),
                total_funding_usd=float(sum(t.funding_pnl_usd for t in bucket_trades)),
                tp1_hit_rate_pct=(
                    (sum(1 for t in bucket_trades if t.tp1_hit) / n * 100.0) if n > 0 else 0.0
                ),
                avg_hold_hours=float(np.mean([t.hold_hours for t in bucket_trades])) if n > 0 else 0.0,
            )
        )
    return rows


def compute_all_breakdowns(trades: list[SimulatedTrade]) -> dict[str, list[BreakdownRow]]:
    """Compute all required Phase 3 diagnostic breakdowns for a trade list."""
    return {
        "symbol": compute_breakdown(trades, group_name="symbol"),
        "timeframe": compute_breakdown(
            trades, group_name="timeframe", bucket_order=("5m", "15m", "1h", "4h")
        ),
        "setup_type": compute_breakdown(
            trades,
            group_name="setup_type",
            bucket_order=("A_SINGLE", "A_DOUBLE", "B_BREAK_RETEST", "C_5M_FALLBACK"),
        ),
        "tier": compute_breakdown(
            trades, group_name="tier", bucket_order=("A_PLUS", "STANDARD", "SEMI_RISKY")
        ),
        "htf_confluence_score": compute_breakdown(
            trades, group_name="htf_confluence_score", bucket_order=CONFLUENCE_BUCKET_ORDER
        ),
        "exit_reason": compute_breakdown(trades, group_name="exit_reason"),
    }

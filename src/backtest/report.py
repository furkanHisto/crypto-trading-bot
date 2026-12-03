"""Terminal tables, CSV/JSON exports, and interactive Plotly HTML report for Phase 3."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots

from src.backtest.metrics import compute_all_breakdowns
from src.backtest.schemas import (
    BacktestMetrics,
    BreakdownRow,
    ExecutionVariant,
    SimulatedTrade,
    SimulationResult,
    TimeframeISOOSReport,
)


def _fmt_pf(pf: float | None) -> str:
    if pf is None:
        return "INF"
    return f"{pf:.2f}"


def _fmt_pct_opt(val: float | None) -> str:
    if val is None:
        return "N/A"
    return f"{val:.1f}%"


def _fmt_usd(val: float, signed: bool = False) -> str:
    if signed:
        return f"{val:+,.2f}"
    return f"{val:,.2f}"


def format_metrics_table(rows: list[BacktestMetrics], title: str) -> str:
    """Format a list of ``BacktestMetrics`` objects as an aligned plain-text terminal table."""
    lines = [f"\n=== {title} ==="]
    header = (
        f"{'Slice':<15} {'Trd':>4} {'Win%':>6} {'AvgW(R)':>7} {'AvgL(R)':>7} {'Exp(R)':>7} "
        f"{'PF':>6} {'NetUSD':>10} {'Net%':>7} {'Fees':>8} {'Slip':>8} {'Fund':>9} "
        f"{'MaxDD%':>7} {'Sharpe':>6} {'Sort':>6} {'LStrk':>5} {'HoldH':>6}"
    )
    lines.append(header)
    lines.append("-" * len(header))
    for m in rows:
        lines.append(
            f"{m.label:<15} {m.trades:>4} {m.win_rate * 100:>5.1f}% "
            f"{m.avg_win_r:>+7.2f} {m.avg_loss_r:>+7.2f} {m.expectancy_r:>+7.3f} "
            f"{_fmt_pf(m.profit_factor):>6} {_fmt_usd(m.net_pnl_usd, signed=True):>10} "
            f"{m.net_pnl_pct:>+6.2f}% {_fmt_usd(m.total_fees_usd):>8} "
            f"{_fmt_usd(m.total_slippage_usd):>8} {_fmt_usd(m.total_funding_usd, signed=True):>9} "
            f"{m.max_drawdown_pct:>6.2f}% {m.sharpe_ratio:>6.2f} {m.sortino_ratio:>6.2f} "
            f"{m.max_losing_streak:>5} {m.avg_hold_hours:>6.1f}"
        )
    return "\n".join(lines)


def format_ab_comparison_table(
    metrics_a: BacktestMetrics,
    metrics_b: BacktestMetrics,
    title: str = "A/B Execution Comparison: Variant A (closed_candle) vs. Variant B (causal_limit)",
) -> str:
    """Format a side-by-side comparison table with deltas (B - A)."""
    lines = [f"\n=== {title} ==="]
    header = f"{'Metric':<32} {'Variant A (closed)':>18} {'Variant B (limit)':>18} {'Delta (B - A)':>16}"
    lines.append(header)
    lines.append("-" * len(header))

    def _row(name: str, a_str: str, b_str: str, d_str: str = "-") -> None:
        lines.append(f"{name:<32} {a_str:>18} {b_str:>18} {d_str:>16}")

    _row("CONFIRMED signals", f"{metrics_a.signals_total}", f"{metrics_b.signals_total}", f"{metrics_b.signals_total - metrics_a.signals_total:+d}")
    _row("Orders placed", f"{metrics_a.orders_placed}", f"{metrics_b.orders_placed}", f"{metrics_b.orders_placed - metrics_a.orders_placed:+d}")
    _row("Orders filled (trades)", f"{metrics_a.trades}", f"{metrics_b.trades}", f"{metrics_b.trades - metrics_a.trades:+d}")
    _row("Limit expired (TTL)", f"{metrics_a.orders_expired_ttl}", f"{metrics_b.orders_expired_ttl}", f"{metrics_b.orders_expired_ttl - metrics_a.orders_expired_ttl:+d}")
    _row("Limit expired (Post-Only)", f"{metrics_a.orders_expired_post_only}", f"{metrics_b.orders_expired_post_only}", f"{metrics_b.orders_expired_post_only - metrics_a.orders_expired_post_only:+d}")
    _row("Skipped (max concurrent)", f"{metrics_a.skipped_concurrent}", f"{metrics_b.skipped_concurrent}", f"{metrics_b.skipped_concurrent - metrics_a.skipped_concurrent:+d}")
    _row("Skipped (open gap)", f"{metrics_a.skipped_gap}", f"{metrics_b.skipped_gap}", f"{metrics_b.skipped_gap - metrics_a.skipped_gap:+d}")
    fill_delta = (
        f"{metrics_b.limit_fill_rate_pct - metrics_a.limit_fill_rate_pct:+.1f}%"
        if (metrics_a.limit_fill_rate_pct is not None and metrics_b.limit_fill_rate_pct is not None)
        else "-"
    )
    _row("Order fill rate %", _fmt_pct_opt(metrics_a.limit_fill_rate_pct), _fmt_pct_opt(metrics_b.limit_fill_rate_pct), fill_delta)
    _row("Win rate %", f"{metrics_a.win_rate * 100:.2f}%", f"{metrics_b.win_rate * 100:.2f}%", f"{(metrics_b.win_rate - metrics_a.win_rate) * 100:+.2f}%")
    _row("TP1 hit rate %", f"{metrics_a.tp1_hit_rate_pct:.2f}%", f"{metrics_b.tp1_hit_rate_pct:.2f}%", f"{metrics_b.tp1_hit_rate_pct - metrics_a.tp1_hit_rate_pct:+.2f}%")
    _row("Avg win (R)", f"{metrics_a.avg_win_r:+.3f}", f"{metrics_b.avg_win_r:+.3f}", f"{metrics_b.avg_win_r - metrics_a.avg_win_r:+.3f}")
    _row("Avg loss (R)", f"{metrics_a.avg_loss_r:+.3f}", f"{metrics_b.avg_loss_r:+.3f}", f"{metrics_b.avg_loss_r - metrics_a.avg_loss_r:+.3f}")
    _row("Expectancy (R)", f"{metrics_a.expectancy_r:+.4f}", f"{metrics_b.expectancy_r:+.4f}", f"{metrics_b.expectancy_r - metrics_a.expectancy_r:+.4f}")
    _row("Total uncompounded (R)", f"{metrics_a.total_r:+.2f}", f"{metrics_b.total_r:+.2f}", f"{metrics_b.total_r - metrics_a.total_r:+.2f}")
    pf_delta = (
        f"{metrics_b.profit_factor - metrics_a.profit_factor:+.2f}"
        if (metrics_a.profit_factor is not None and metrics_b.profit_factor is not None)
        else "-"
    )
    _row("Profit factor", _fmt_pf(metrics_a.profit_factor), _fmt_pf(metrics_b.profit_factor), pf_delta)
    _row("Net PnL (USD)", _fmt_usd(metrics_a.net_pnl_usd, True), _fmt_usd(metrics_b.net_pnl_usd, True), _fmt_usd(metrics_b.net_pnl_usd - metrics_a.net_pnl_usd, True))
    _row("Net PnL (%)", f"{metrics_a.net_pnl_pct:+.2f}%", f"{metrics_b.net_pnl_pct:+.2f}%", f"{metrics_b.net_pnl_pct - metrics_a.net_pnl_pct:+.2f}%")
    _row("Final equity (USD)", _fmt_usd(metrics_a.final_equity_usd), _fmt_usd(metrics_b.final_equity_usd), _fmt_usd(metrics_b.final_equity_usd - metrics_a.final_equity_usd, True))
    _row("Total fees (USD)", _fmt_usd(metrics_a.total_fees_usd), _fmt_usd(metrics_b.total_fees_usd), _fmt_usd(metrics_b.total_fees_usd - metrics_a.total_fees_usd, True))
    _row("Total slippage (USD)", _fmt_usd(metrics_a.total_slippage_usd), _fmt_usd(metrics_b.total_slippage_usd), _fmt_usd(metrics_b.total_slippage_usd - metrics_a.total_slippage_usd, True))
    _row("Net funding PnL (USD, +rcvd)", _fmt_usd(metrics_a.total_funding_usd, True), _fmt_usd(metrics_b.total_funding_usd, True), _fmt_usd(metrics_b.total_funding_usd - metrics_a.total_funding_usd, True))
    _row("Max drawdown (%)", f"{metrics_a.max_drawdown_pct:.2f}%", f"{metrics_b.max_drawdown_pct:.2f}%", f"{metrics_b.max_drawdown_pct - metrics_a.max_drawdown_pct:+.2f}%")
    _row("Sharpe ratio (all cal. days)", f"{metrics_a.sharpe_ratio:.2f}", f"{metrics_b.sharpe_ratio:.2f}", f"{metrics_b.sharpe_ratio - metrics_a.sharpe_ratio:+.2f}")
    _row("Sortino ratio (all cal. days)", f"{metrics_a.sortino_ratio:.2f}", f"{metrics_b.sortino_ratio:.2f}", f"{metrics_b.sortino_ratio - metrics_a.sortino_ratio:+.2f}")
    _row("Calendar days in window", f"{metrics_a.calendar_days}", f"{metrics_b.calendar_days}", "-")
    _row("Max losing streak", f"{metrics_a.max_losing_streak}", f"{metrics_b.max_losing_streak}", f"{metrics_b.max_losing_streak - metrics_a.max_losing_streak:+d}")
    _row("Avg hold duration (hours)", f"{metrics_a.avg_hold_hours:.2f}", f"{metrics_b.avg_hold_hours:.2f}", f"{metrics_b.avg_hold_hours - metrics_a.avg_hold_hours:+.2f}")
    _row("Max concurrent open positions", f"{metrics_a.max_concurrent_open_positions}", f"{metrics_b.max_concurrent_open_positions}", f"{metrics_b.max_concurrent_open_positions - metrics_a.max_concurrent_open_positions:+d}")
    _row("Max open risk (% of equity)", f"{metrics_a.max_open_risk_pct:.2f}%", f"{metrics_b.max_open_risk_pct:.2f}%", f"{metrics_b.max_open_risk_pct - metrics_a.max_open_risk_pct:+.2f}%")
    _row("Funding events matched/expected", f"{metrics_a.funding_events_matched}/{metrics_a.funding_events_expected}", f"{metrics_b.funding_events_matched}/{metrics_b.funding_events_expected}", "-")
    _row("Funding events missing (0.0)", f"{metrics_a.funding_events_missing}", f"{metrics_b.funding_events_missing}", "-")
    _row("Funding coverage %", _fmt_pct_opt(metrics_a.funding_coverage_pct), _fmt_pct_opt(metrics_b.funding_coverage_pct), "-")
    return "\n".join(lines)


def format_breakdown_table(rows: list[BreakdownRow], title: str) -> str:
    """Format a breakdown group as a plain-text terminal table."""
    lines = [f"\n--- {title} ---"]
    header = (
        f"{'Bucket':<20} {'Trd':>4} {'Win%':>6} {'TP1%':>6} {'AvgW(R)':>7} {'AvgL(R)':>7} "
        f"{'Exp(R)':>7} {'Sum(R)':>7} {'PF':>6} {'NetUSD':>10} {'Fees':>8} {'Slip':>8} "
        f"{'Fund':>9} {'HoldH':>6}"
    )
    lines.append(header)
    lines.append("-" * len(header))
    for r in rows:
        lines.append(
            f"{r.bucket:<20} {r.trades:>4} {r.win_rate * 100:>5.1f}% {r.tp1_hit_rate_pct:>5.1f}% "
            f"{r.avg_win_r:>+7.2f} {r.avg_loss_r:>+7.2f} {r.expectancy_r:>+7.3f} "
            f"{r.total_r:>+7.2f} {_fmt_pf(r.profit_factor):>6} "
            f"{_fmt_usd(r.net_pnl_usd, True):>10} {_fmt_usd(r.total_fees_usd):>8} "
            f"{_fmt_usd(r.total_slippage_usd):>8} {_fmt_usd(r.total_funding_usd, True):>9} "
            f"{r.avg_hold_hours:>6.1f}"
        )
    return "\n".join(lines)


def export_trades_csv(trades: list[SimulatedTrade], path: Path) -> Path:
    """Write simulated trades to CSV in canonical column order."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if not trades:
        cols = list(SimulatedTrade.model_fields.keys())
        pd.DataFrame(columns=cols).to_csv(path, index=False)
        return path
    records = [t.model_dump(mode="json") for t in trades]
    pd.DataFrame(records).to_csv(path, index=False)
    return path


def export_summary_json(
    *,
    path: Path,
    exchange_id: str,
    portfolio_metrics: dict[str, BacktestMetrics],
    tf_reports: dict[str, list[TimeframeISOOSReport]],
    breakdowns: dict[str, dict[str, list[BreakdownRow]]],
    dataset_summary: list[dict[str, Any]],
) -> Path:
    """Write a complete machine-readable JSON snapshot of Phase 3 metrics."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "exchange_id": exchange_id,
        "dataset_summary": dataset_summary,
        "portfolio_full_metrics": {k: v.model_dump(mode="json") for k, v in portfolio_metrics.items()},
        "per_timeframe_is_oos": {
            var: [
                {
                    "timeframe": rep.timeframe,
                    "start_utc": rep.start_utc.isoformat(),
                    "split_time_utc": rep.split_time_utc.isoformat(),
                    "end_utc": rep.end_utc.isoformat(),
                    "trades_crossing_split": rep.trades_crossing_split,
                    "full_metrics": rep.full_metrics.model_dump(mode="json"),
                    "is_metrics": rep.is_metrics.model_dump(mode="json"),
                    "oos_metrics": rep.oos_metrics.model_dump(mode="json"),
                }
                for rep in reps
            ]
            for var, reps in tf_reports.items()
        },
        "breakdowns": {
            var: {
                grp: [row.model_dump(mode="json") for row in rows]
                for grp, rows in grp_map.items()
            }
            for var, grp_map in breakdowns.items()
        },
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _html_breakdown_table(rows: list[BreakdownRow], title: str) -> str:
    body_rows = []
    for r in rows:
        pnl_cls = "pos" if r.net_pnl_usd > 0 else ("neg" if r.net_pnl_usd < 0 else "flat")
        exp_cls = "pos" if r.expectancy_r > 0 else ("neg" if r.expectancy_r < 0 else "flat")
        body_rows.append(
            "<tr>"
            f"<td>{html.escape(r.bucket)}</td>"
            f"<td>{r.trades}</td>"
            f"<td>{r.win_rate * 100:.1f}%</td>"
            f"<td>{r.tp1_hit_rate_pct:.1f}%</td>"
            f"<td>{r.avg_win_r:+.2f}R</td>"
            f"<td>{r.avg_loss_r:+.2f}R</td>"
            f"<td class='{exp_cls}'>{r.expectancy_r:+.3f}R</td>"
            f"<td class='{exp_cls}'>{r.total_r:+.2f}R</td>"
            f"<td>{_fmt_pf(r.profit_factor)}</td>"
            f"<td class='{pnl_cls}'>${_fmt_usd(r.net_pnl_usd, True)}</td>"
            f"<td>${_fmt_usd(r.total_fees_usd)}</td>"
            f"<td>${_fmt_usd(r.total_slippage_usd)}</td>"
            f"<td>${_fmt_usd(r.total_funding_usd, True)}</td>"
            f"<td>{r.avg_hold_hours:.1f}h</td>"
            "</tr>"
        )
    return (
        f"<h3>{html.escape(title)}</h3>"
        "<table><thead><tr>"
        "<th>Bucket</th><th>Trades</th><th>Win%</th><th>TP1%</th><th>AvgW</th>"
        "<th>AvgL</th><th>Exp(R)</th><th>Sum(R)</th><th>PF</th><th>Net USD</th>"
        "<th>Fees</th><th>Slippage</th><th>Funding (+rcvd)</th><th>Avg Hold</th>"
        "</tr></thead><tbody>"
        + "".join(body_rows)
        + "</tbody></table>"
    )


def _html_tf_is_oos_table(reports: list[TimeframeISOOSReport], title: str) -> str:
    rows_html = []
    for rep in reports:
        split_str = rep.split_time_utc.strftime("%Y-%m-%d %H:%M UTC")
        for m in (rep.full_metrics, rep.is_metrics, rep.oos_metrics):
            pnl_cls = "pos" if m.net_pnl_usd > 0 else ("neg" if m.net_pnl_usd < 0 else "flat")
            exp_cls = "pos" if m.expectancy_r > 0 else ("neg" if m.expectancy_r < 0 else "flat")
            rows_html.append(
                "<tr>"
                f"<td>{html.escape(m.label)}</td>"
                f"<td>{html.escape(split_str)}</td>"
                f"<td>{m.trades}</td>"
                f"<td>{m.win_rate * 100:.1f}%</td>"
                f"<td class='{exp_cls}'>{m.expectancy_r:+.3f}R</td>"
                f"<td>{_fmt_pf(m.profit_factor)}</td>"
                f"<td class='{pnl_cls}'>${_fmt_usd(m.net_pnl_usd, True)}</td>"
                f"<td class='{pnl_cls}'>{m.net_pnl_pct:+.2f}%</td>"
                f"<td>{m.max_drawdown_pct:.2f}%</td>"
                f"<td>{m.sharpe_ratio:.2f}</td>"
                f"<td>{m.sortino_ratio:.2f}</td>"
                f"<td>{_fmt_pct_opt(m.limit_fill_rate_pct)}</td>"
                f"<td>{_fmt_pct_opt(m.funding_coverage_pct)}</td>"
                f"<td>{rep.trades_crossing_split if 'FULL' in m.label else '-'}</td>"
                "</tr>"
            )
    return (
        f"<h3>{html.escape(title)}</h3>"
        "<table><thead><tr>"
        "<th>Slice</th><th>IS/OOS Cutoff (UTC)</th><th>Trades</th><th>Win%</th>"
        "<th>Exp(R)</th><th>PF</th><th>Net USD</th><th>Net%</th><th>MaxDD%</th>"
        "<th>Sharpe</th><th>Sortino</th><th>Fill%</th><th>Fund Cov%</th><th>Cross</th>"
        "</tr></thead><tbody>"
        + "".join(rows_html)
        + "</tbody></table>"
    )


def generate_html_report(
    *,
    output_path: Path,
    exchange_id: str,
    sim_a: SimulationResult,
    sim_b: SimulationResult,
    metrics_a: BacktestMetrics,
    metrics_b: BacktestMetrics,
    tf_reports_a: list[TimeframeISOOSReport],
    tf_reports_b: list[TimeframeISOOSReport],
    funding_warning: str | None = None,
) -> Path:
    """Generate an interactive dark-themed Plotly HTML dashboard for Phase 3."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # 1. Combined Multi-Stream Portfolio Equity + Underwater Drawdown
    fig_port = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.08,
        row_heights=[0.68, 0.32],
        subplot_titles=(
            "Combined Multi-Stream Compounding Equity (USD) — Full Window",
            "Underwater Drawdown (%)",
        ),
    )
    for label, sim, color in (
        ("Variant A — closed_candle", sim_a, "#38bdf8"),
        ("Variant B — causal_limit", sim_b, "#34d399"),
    ):
        xs = [pt.timestamp_utc for pt in sim.equity_curve]
        ys = [pt.equity_usd for pt in sim.equity_curve]
        dds = [-pt.drawdown_pct for pt in sim.equity_curve]
        fig_port.add_trace(
            go.Scatter(x=xs, y=ys, mode="lines", name=label, line={"color": color, "width": 2.2}),
            row=1,
            col=1,
        )
        fig_port.add_trace(
            go.Scatter(
                x=xs,
                y=dds,
                mode="lines",
                name=f"{label} DD%",
                line={"color": color, "width": 1.4},
                fill="tozeroy",
                opacity=0.35,
                showlegend=False,
            ),
            row=2,
            col=1,
        )
    fig_port.add_hline(
        y=sim_a.initial_equity_usd,
        line_dash="dot",
        line_color="#64748b",
        row=1,
        col=1,
    )
    fig_port.update_layout(
        template="plotly_dark",
        paper_bgcolor="#0f172a",
        plot_bgcolor="#111827",
        height=560,
        margin={"l": 60, "r": 30, "t": 55, "b": 40},
        legend={"orientation": "h", "y": 1.08},
    )
    fig_port.update_yaxes(title_text="Equity ($)", row=1, col=1)
    fig_port.update_yaxes(title_text="DD (%)", row=2, col=1)

    # 2. Isolated Per-Timeframe Equity Curves with exact vertical IS/OOS separation line
    tfs = [r.timeframe for r in tf_reports_a]
    rep_b_map = {r.timeframe: r for r in tf_reports_b}
    tf_chart_html = ""
    if tfs:
        n_rows = len(tfs)
        fig_tf = make_subplots(
            rows=n_rows,
            cols=1,
            vertical_spacing=0.07,
            subplot_titles=[
                f"Timeframe {r.timeframe.upper()} (rebased $10k) — IS/OOS split: "
                f"{r.split_time_utc.strftime('%Y-%m-%d %H:%M UTC')}"
                for r in tf_reports_a
            ],
        )
        for row_idx, rep_a in enumerate(tf_reports_a, start=1):
            rep_b = rep_b_map.get(rep_a.timeframe)
            fig_tf.add_trace(
                go.Scatter(
                    x=[pt.timestamp_utc for pt in rep_a.full_equity_curve],
                    y=[pt.equity_usd for pt in rep_a.full_equity_curve],
                    mode="lines",
                    name="Variant A (closed)" if row_idx == 1 else f"A {rep_a.timeframe}",
                    line={"color": "#38bdf8", "width": 2.0},
                    showlegend=(row_idx == 1),
                ),
                row=row_idx,
                col=1,
            )
            if rep_b is not None:
                fig_tf.add_trace(
                    go.Scatter(
                        x=[pt.timestamp_utc for pt in rep_b.full_equity_curve],
                        y=[pt.equity_usd for pt in rep_b.full_equity_curve],
                        mode="lines",
                        name="Variant B (limit)" if row_idx == 1 else f"B {rep_a.timeframe}",
                        line={"color": "#34d399", "width": 2.0},
                        showlegend=(row_idx == 1),
                    ),
                    row=row_idx,
                    col=1,
                )
            fig_tf.add_vline(
                x=rep_a.split_time_utc.isoformat(),
                line_dash="dash",
                line_color="#f59e0b",
                line_width=1.8,
                row=row_idx,
                col=1,
            )
            fig_tf.add_hline(
                y=rep_a.full_metrics.initial_equity_usd,
                line_dash="dot",
                line_color="#475569",
                row=row_idx,
                col=1,
            )
            fig_tf.update_yaxes(title_text="Equity ($)", row=row_idx, col=1)

        fig_tf.update_layout(
            template="plotly_dark",
            paper_bgcolor="#0f172a",
            plot_bgcolor="#111827",
            height=max(320, 270 * n_rows),
            margin={"l": 60, "r": 30, "t": 55, "b": 40},
            legend={"orientation": "h", "y": 1.03},
        )
        tf_chart_html = fig_tf.to_html(full_html=False, include_plotlyjs=False)

    # 3. Uncompounded Cumulative R-Multiple Curve + R Distribution Histogram
    fig_r = make_subplots(
        rows=1,
        cols=2,
        column_widths=[0.62, 0.38],
        subplot_titles=("Uncompounded Cumulative R-Multiple", "Trade R-Multiple Distribution"),
    )
    for label, sim, color in (
        ("Variant A (closed_candle)", sim_a, "#38bdf8"),
        ("Variant B (causal_limit)", sim_b, "#34d399"),
    ):
        exit_pts = [pt for pt in sim.equity_curve if pt.event_type in ("INIT", "EXIT")]
        fig_r.add_trace(
            go.Scatter(
                x=list(range(len(exit_pts))),
                y=[pt.cumulative_r for pt in exit_pts],
                mode="lines",
                name=label,
                line={"color": color, "width": 2.0},
            ),
            row=1,
            col=1,
        )
        fig_r.add_trace(
            go.Histogram(
                x=[t.r_multiple for t in sim.trades],
                name=f"{label} hist",
                marker_color=color,
                opacity=0.55,
                nbinsx=30,
                showlegend=False,
            ),
            row=1,
            col=2,
        )
    fig_r.update_layout(
        template="plotly_dark",
        barmode="overlay",
        paper_bgcolor="#0f172a",
        plot_bgcolor="#111827",
        height=390,
        margin={"l": 60, "r": 30, "t": 50, "b": 45},
        legend={"orientation": "h", "y": 1.12},
    )
    fig_r.update_xaxes(title_text="Closed Trade #", row=1, col=1)
    fig_r.update_yaxes(title_text="Cumulative R", row=1, col=1)
    fig_r.update_xaxes(title_text="Net R-Multiple", row=1, col=2)
    fig_r.update_yaxes(title_text="Count", row=1, col=2)

    bd_a = compute_all_breakdowns(sim_a.trades)
    bd_b = compute_all_breakdowns(sim_b.trades)

    def _kpi_card(title: str, m: BacktestMetrics, accent: str) -> str:
        pnl_cls = "pos" if m.net_pnl_usd > 0 else ("neg" if m.net_pnl_usd < 0 else "flat")
        return (
            f"<div class='card' style='border-top: 3px solid {accent};'>"
            f"<h2>{html.escape(title)}</h2>"
            "<div class='kpi-grid'>"
            f"<div><span>Trades</span><strong>{m.trades}</strong></div>"
            f"<div><span>Fill Rate</span><strong>{_fmt_pct_opt(m.limit_fill_rate_pct)}</strong></div>"
            f"<div><span>Win Rate</span><strong>{m.win_rate * 100:.1f}%</strong></div>"
            f"<div><span>Expectancy</span><strong class='{pnl_cls}'>{m.expectancy_r:+.3f}R</strong></div>"
            f"<div><span>Profit Factor</span><strong>{_fmt_pf(m.profit_factor)}</strong></div>"
            f"<div><span>Net PnL</span><strong class='{pnl_cls}'>${_fmt_usd(m.net_pnl_usd, True)} ({m.net_pnl_pct:+.2f}%)</strong></div>"
            f"<div><span>Max Drawdown</span><strong>{m.max_drawdown_pct:.2f}%</strong></div>"
            f"<div><span>Sharpe (all days)</span><strong>{m.sharpe_ratio:.2f}</strong></div>"
            f"<div><span>Fees / Slip</span><strong>${_fmt_usd(m.total_fees_usd)} / ${_fmt_usd(m.total_slippage_usd)}</strong></div>"
            f"<div><span>Net Funding</span><strong>${_fmt_usd(m.total_funding_usd, True)}</strong></div>"
            f"<div><span>Max Open Pos / Risk</span><strong>{m.max_concurrent_open_positions} / {m.max_open_risk_pct:.2f}%</strong></div>"
            f"<div><span>Funding Cov.</span><strong>{_fmt_pct_opt(m.funding_coverage_pct)}</strong></div>"
            "</div></div>"
        )

    warn_banner = (
        f"<div class='warn'><strong>Funding Coverage Notice:</strong> {html.escape(funding_warning)}</div>"
        if funding_warning
        else ""
    )

    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>Phase 3 Deterministic Backtest Report ({html.escape(exchange_id.upper())})</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
         background: #020617; color: #e2e8f0; margin: 0; padding: 24px; }}
  h1, h2, h3 {{ color: #f8fafc; margin-top: 24px; }}
  .subtitle {{ color: #94a3b8; font-size: 0.95rem; margin-bottom: 18px; }}
  .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(420px, 1fr)); gap: 16px; }}
  .card {{ background: #0f172a; border: 1px solid #1e293b; border-radius: 10px; padding: 16px 20px; }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin-top: 10px; }}
  .kpi-grid span {{ display: block; color: #94a3b8; font-size: 0.78rem; text-transform: uppercase; }}
  .kpi-grid strong {{ font-size: 1.02rem; }}
  .note {{ background: #0f172a; border-left: 3px solid #38bdf8; padding: 10px 14px;
           margin: 16px 0; color: #cbd5e1; font-size: 0.9rem; }}
  .warn {{ background: #451a03; border-left: 3px solid #f59e0b; padding: 10px 14px;
           margin: 16px 0; color: #fde68a; font-size: 0.9rem; }}
  .chart-box {{ background: #0f172a; border: 1px solid #1e293b; border-radius: 10px;
                padding: 12px; margin: 18px 0; }}
  table {{ width: 100%; border-collapse: collapse; margin: 10px 0 22px 0;
           background: #0f172a; border: 1px solid #1e293b; font-size: 0.86rem; }}
  th, td {{ padding: 8px 10px; text-align: right; border-bottom: 1px solid #1e293b; }}
  th:first-child, td:first-child {{ text-align: left; }}
  th {{ background: #1e293b; color: #cbd5e1; font-weight: 600; }}
  tr:hover {{ background: #172554; }}
  .pos {{ color: #34d399; font-weight: 600; }}
  .neg {{ color: #f87171; font-weight: 600; }}
  .flat {{ color: #94a3b8; }}
  .two-col {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(560px, 1fr)); gap: 18px; }}
</style>
</head>
<body>
  <h1>Phase 3 Deterministic Backtest Report — {html.escape(exchange_id.upper())}</h1>
  <div class="subtitle">
    MWhalekiller V2 · Strict Closed-Candle Parity · Pessimistic Intrabar SL-First Ordering ·
    Initial Equity: ${_fmt_usd(sim_a.initial_equity_usd)} ·
    CSV Trade Logs: <code>trades_closed_candle.csv</code>, <code>trades_causal_limit.csv</code>
  </div>
  {warn_banner}
  <div class="note">
    <strong>IS/OOS Calendar-Integrity Rule:</strong> Chronological 70% In-Sample / 30% Out-of-Sample
    splits are evaluated strictly <strong>per isolated timeframe</strong> (rebased to
    ${_fmt_usd(sim_a.initial_equity_usd)}) so distinct historical windows (<code>5m</code> ~60d,
    <code>15m</code> ~180d, <code>1h</code> ~365d, <code>4h</code> ~730d) are never mixed into a
    single combined portfolio IS/OOS table. Vertical dashed amber lines mark each timeframe's exact cutoff.
  </div>
  <div class="cards">
    {_kpi_card("Variant A — closed_candle (Full Portfolio)", metrics_a, "#38bdf8")}
    {_kpi_card("Variant B — causal_limit (Full Portfolio)", metrics_b, "#34d399")}
  </div>

  <div class="chart-box">
    {fig_port.to_html(full_html=False, include_plotlyjs="cdn")}
  </div>

  <div class="chart-box">
    <h2>Isolated Per-Timeframe Equity Curves &amp; IS/OOS Splits (70% / 30%)</h2>
    {tf_chart_html}
  </div>

  <div class="chart-box">
    {fig_r.to_html(full_html=False, include_plotlyjs=False)}
  </div>

  <h2>Isolated Per-Timeframe Chronological IS / OOS Tables (Rebased ${_fmt_usd(sim_a.initial_equity_usd)})</h2>
  {_html_tf_is_oos_table(tf_reports_a, f"Variant A — {ExecutionVariant.CLOSED_CANDLE.value}")}
  {_html_tf_is_oos_table(tf_reports_b, f"Variant B — {ExecutionVariant.CAUSAL_LIMIT.value}")}

  <h2>Portfolio Diagnostic Breakdowns — Variant A (closed_candle)</h2>
  <div class="two-col">
    <div>{_html_breakdown_table(bd_a["symbol"], "By Symbol")}</div>
    <div>{_html_breakdown_table(bd_a["timeframe"], "By Timeframe")}</div>
    <div>{_html_breakdown_table(bd_a["setup_type"], "By Setup Type")}</div>
    <div>{_html_breakdown_table(bd_a["tier"], "By Tier")}</div>
    <div>{_html_breakdown_table(bd_a["htf_confluence_score"], "By HTF Confluence Score Bucket")}</div>
    <div>{_html_breakdown_table(bd_a["exit_reason"], "By Exit Reason")}</div>
  </div>

  <h2>Portfolio Diagnostic Breakdowns — Variant B (causal_limit)</h2>
  <div class="two-col">
    <div>{_html_breakdown_table(bd_b["symbol"], "By Symbol")}</div>
    <div>{_html_breakdown_table(bd_b["timeframe"], "By Timeframe")}</div>
    <div>{_html_breakdown_table(bd_b["setup_type"], "By Setup Type")}</div>
    <div>{_html_breakdown_table(bd_b["tier"], "By Tier")}</div>
    <div>{_html_breakdown_table(bd_b["htf_confluence_score"], "By HTF Confluence Score Bucket")}</div>
    <div>{_html_breakdown_table(bd_b["exit_reason"], "By Exit Reason")}</div>
  </div>
</body>
</html>
"""
    output_path.write_text(page, encoding="utf-8")
    return output_path

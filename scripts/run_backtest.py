"""CLI runner for Phase 3 deterministic realistic A/B backtesting & reporting.

Usage:
    python scripts/run_backtest.py
    python scripts/run_backtest.py --symbols BTC/USDT:USDT ETH/USDT:USDT --timeframes 15m 1h
    python scripts/run_backtest.py --no-html
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any

import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.backtest.metrics import (
    compute_all_breakdowns,
    compute_metrics_from_simulation,
    evaluate_timeframe_is_oos,
)
from src.backtest.report import (
    export_summary_json,
    export_trades_csv,
    format_ab_comparison_table,
    format_breakdown_table,
    format_metrics_table,
    generate_html_report,
)
from src.backtest.schemas import ExecutionVariant, TimeframeISOOSReport
from src.backtest.simulator import StreamInput, prepare_stream_input, simulate_portfolio
from src.config import Settings, load_settings, timeframe_to_ms
from src.data.storage import load_funding_rates, load_ohlcv


def _default_entry_timeframes(settings: Settings) -> list[str]:
    ordered: list[str] = []
    for tf in ["5m", *settings.strategy.entry_timeframes]:
        if tf in settings.timeframes and tf not in ordered:
            ordered.append(tf)
    return ordered


def load_and_prepare_streams(
    *,
    settings: Settings,
    symbols: list[str] | None = None,
    entry_timeframes: list[str] | None = None,
) -> tuple[list[StreamInput], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Load local Parquet OHLCV + funding rates and compute Phase 2 CONFIRMED signals once."""
    active_symbols = symbols or settings.symbols
    active_tfs = entry_timeframes or _default_entry_timeframes(settings)

    streams: list[StreamInput] = []
    dataset_summary: list[dict[str, Any]] = []
    funding_info: dict[str, dict[str, Any]] = {}

    for symbol in active_symbols:
        tf_frames: dict[str, pd.DataFrame] = {}
        for tf in settings.timeframes:
            df = load_ohlcv(settings.data_dir, settings.exchange_id, symbol, tf)
            if not df.empty:
                tf_frames[tf] = df

        funding_df = load_funding_rates(settings.data_dir, settings.exchange_id, symbol)
        funding_info[symbol] = {
            "rows": len(funding_df),
            "first_utc": (
                funding_df["timestamp"].iloc[0].strftime("%Y-%m-%d %H:%M UTC")
                if not funding_df.empty
                else "-"
            ),
            "last_utc": (
                funding_df["timestamp"].iloc[-1].strftime("%Y-%m-%d %H:%M UTC")
                if not funding_df.empty
                else "-"
            ),
        }

        for entry_tf in active_tfs:
            entry_df = tf_frames.get(entry_tf)
            if entry_df is None or entry_df.empty:
                continue
            entry_ms = timeframe_to_ms(entry_tf)
            htf_dfs = {
                tf: df for tf, df in tf_frames.items() if timeframe_to_ms(tf) > entry_ms
            }
            t0 = time.perf_counter()
            stream = prepare_stream_input(
                symbol=symbol,
                entry_tf=entry_tf,
                entry_df=entry_df,
                htf_dfs=htf_dfs,
                funding_df=funding_df,
                strategy_config=settings.strategy,
                risk_config=settings.risk,
            )
            elapsed = time.perf_counter() - t0
            sig_count = sum(len(v) for v in stream.signals_by_bar.values())
            print(
                f"[prep] {symbol:<14} {entry_tf:<4} bars={stream.n_bars:>6} "
                f"confirmed={sig_count:>4} ({elapsed:.2f}s)",
                flush=True,
            )
            streams.append(stream)
            dataset_summary.append(
                {
                    "symbol": symbol,
                    "timeframe": entry_tf,
                    "bars": stream.n_bars,
                    "first_utc": entry_df["timestamp"].iloc[0].strftime("%Y-%m-%d %H:%M UTC"),
                    "last_utc": entry_df["close_time"].iloc[-1].strftime("%Y-%m-%d %H:%M UTC"),
                    "confirmed_signals": sig_count,
                    "prep_seconds": round(elapsed, 2),
                }
            )

    return streams, dataset_summary, funding_info


def _print_dataset_overview(
    exchange_id: str,
    dataset_summary: list[dict[str, Any]],
    funding_info: dict[str, dict[str, Any]],
) -> None:
    print(f"\n=== Phase 3 Backtest Dataset Overview ({exchange_id.upper()}) ===")
    header = (
        f"{'Symbol':<15} {'TF':<4} {'Bars':>7} {'First Open UTC':<21} "
        f"{'Last Close UTC':<21} {'Confirmed':>9} {'Prep(s)':>7}"
    )
    print(header)
    print("-" * len(header))
    for row in dataset_summary:
        print(
            f"{row['symbol']:<15} {row['timeframe']:<4} {row['bars']:>7} "
            f"{row['first_utc']:<21} {row['last_utc']:<21} "
            f"{row['confirmed_signals']:>9} {row['prep_seconds']:>7.2f}"
        )

    print(f"\n=== Loaded 8h Funding Rate Coverage ({exchange_id.upper()}) ===")
    fh = f"{'Symbol':<15} {'Rows':>7} {'First UTC':<21} {'Last UTC':<21}"
    print(fh)
    print("-" * len(fh))
    for sym, info in funding_info.items():
        print(f"{sym:<15} {info['rows']:>7} {info['first_utc']:<21} {info['last_utc']:<21}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run deterministic Phase 3 A/B backtest (closed_candle vs. causal_limit)."
    )
    parser.add_argument(
        "--config",
        type=str,
        default="config/settings.yaml",
        help="Path to YAML settings file (default: config/settings.yaml).",
    )
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=None,
        help="Optional override list of symbols.",
    )
    parser.add_argument(
        "--timeframes",
        nargs="+",
        default=None,
        help="Optional override list of entry timeframes (default: 5m 15m 1h 4h).",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default="data/reports/phase3_backtest",
        help="Output directory for HTML report, CSV trade logs, and summary JSON.",
    )
    parser.add_argument(
        "--no-html",
        action="store_true",
        help="Skip generating the interactive Plotly HTML report.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = load_settings(args.config)
    bt_cfg = settings.backtest
    rsk_cfg = settings.risk

    t_start = time.perf_counter()
    streams, dataset_summary, funding_info = load_and_prepare_streams(
        settings=settings,
        symbols=args.symbols,
        entry_timeframes=args.timeframes,
    )
    if not streams:
        print("ERROR: No local Parquet OHLCV streams found. Run scripts/fetch_history.py first.")
        return 1

    _print_dataset_overview(settings.exchange_id, dataset_summary, funding_info)

    # 1. Combined multi-stream compounding portfolio (FULL window only — NO mixed IS/OOS!).
    sim_a = simulate_portfolio(
        streams,
        variant=ExecutionVariant.CLOSED_CANDLE,
        backtest_config=bt_cfg,
        risk_config=rsk_cfg,
    )
    sim_b = simulate_portfolio(
        streams,
        variant=ExecutionVariant.CAUSAL_LIMIT,
        backtest_config=bt_cfg,
        risk_config=rsk_cfg,
    )
    metrics_a = compute_metrics_from_simulation(sim_a, label="PORTFOLIO A")
    metrics_b = compute_metrics_from_simulation(sim_b, label="PORTFOLIO B")

    print(
        "\nNOTE: Combined multi-stream portfolio reports FULL compounding window only "
        "(to prevent mixing different calendar IS/OOS cutoffs across 5m/15m/1h/4h). "
        "Strict chronological 70% IS / 30% OOS evaluations follow per isolated timeframe."
    )
    print(format_ab_comparison_table(metrics_a, metrics_b))

    # Funding coverage honesty warning when outside exchange public retention window.
    funding_warning: str | None = None
    missing_any = metrics_a.funding_events_missing > 0 or metrics_b.funding_events_missing > 0
    if missing_any:
        cov_a = (
            f"{metrics_a.funding_coverage_pct:.1f}%"
            if metrics_a.funding_coverage_pct is not None
            else "N/A"
        )
        cov_b = (
            f"{metrics_b.funding_coverage_pct:.1f}%"
            if metrics_b.funding_coverage_pct is not None
            else "N/A"
        )
        funding_warning = (
            f"Historical funding rates do not span the entire OHLCV window "
            f"(Variant A coverage: {cov_a} [{metrics_a.funding_events_matched}/"
            f"{metrics_a.funding_events_expected}, {metrics_a.funding_events_missing} missing]; "
            f"Variant B coverage: {cov_b} [{metrics_b.funding_events_matched}/"
            f"{metrics_b.funding_events_expected}, {metrics_b.funding_events_missing} missing]). "
            "Missing events outside exchange retention are charged 0.0 (never fabricated)."
        )
        print(f"\nWARNING: {funding_warning}")

    # 2. Isolated per-timeframe strict chronological 70% IS / 30% OOS evaluations.
    present_tfs: list[str] = []
    for tf in ("5m", "15m", "1h", "4h"):
        if any(s.entry_tf == tf for s in streams):
            present_tfs.append(tf)
    for s in streams:
        if s.entry_tf not in present_tfs:
            present_tfs.append(s.entry_tf)

    tf_reports_a: list[TimeframeISOOSReport] = []
    tf_reports_b: list[TimeframeISOOSReport] = []

    for tf in present_tfs:
        tf_streams = [s for s in streams if s.entry_tf == tf]
        rep_a = evaluate_timeframe_is_oos(
            timeframe=tf,
            tf_streams=tf_streams,
            variant=ExecutionVariant.CLOSED_CANDLE,
            backtest_config=bt_cfg,
            risk_config=rsk_cfg,
        )
        rep_b = evaluate_timeframe_is_oos(
            timeframe=tf,
            tf_streams=tf_streams,
            variant=ExecutionVariant.CAUSAL_LIMIT,
            backtest_config=bt_cfg,
            risk_config=rsk_cfg,
        )
        tf_reports_a.append(rep_a)
        tf_reports_b.append(rep_b)

    print("\n=== Per-Timeframe Chronological IS/OOS Cutoffs (70% / 30%, NO shuffling) ===")
    for rep_a, rep_b in zip(tf_reports_a, tf_reports_b, strict=True):
        print(
            f"  {rep_a.timeframe:<4}: {rep_a.start_utc.strftime('%Y-%m-%d %H:%M UTC')}  ->  "
            f"SPLIT {rep_a.split_time_utc.strftime('%Y-%m-%d %H:%M UTC')}  ->  "
            f"{rep_a.end_utc.strftime('%Y-%m-%d %H:%M UTC')}  "
            f"(crossing trades: A={rep_a.trades_crossing_split}, B={rep_b.trades_crossing_split})"
        )

    rows_a = [m for rep in tf_reports_a for m in (rep.full_metrics, rep.is_metrics, rep.oos_metrics)]
    rows_b = [m for rep in tf_reports_b for m in (rep.full_metrics, rep.is_metrics, rep.oos_metrics)]
    print(
        format_metrics_table(
            rows_a,
            "Isolated Per-Timeframe Full / IS (70%) / OOS (30%) — Variant A (closed_candle, rebased $10k)",
        )
    )
    print(
        format_metrics_table(
            rows_b,
            "Isolated Per-Timeframe Full / IS (70%) / OOS (30%) — Variant B (causal_limit, rebased $10k)",
        )
    )

    # 3. Diagnostic breakdowns (Symbol, Timeframe, SetupType, Tier, HTF Confluence Score, ExitReason).
    bd_a = compute_all_breakdowns(sim_a.trades)
    bd_b = compute_all_breakdowns(sim_b.trades)
    group_titles = (
        ("symbol", "By Symbol"),
        ("timeframe", "By Timeframe"),
        ("setup_type", "By SetupType"),
        ("tier", "By Tier"),
        ("htf_confluence_score", "By htf_confluence_score Bucket (<50 / 50-75 / >=75)"),
        ("exit_reason", "By ExitReason"),
    )

    print("\n=== Diagnostic Breakdowns — Variant A (closed_candle, Full Portfolio) ===")
    for key, title in group_titles:
        print(format_breakdown_table(bd_a[key], title))

    print("\n=== Diagnostic Breakdowns — Variant B (causal_limit, Full Portfolio) ===")
    for key, title in group_titles:
        print(format_breakdown_table(bd_b[key], title))

    # 4. Export CSV trade logs, JSON summary, and interactive Plotly HTML report (in /data/).
    out_dir = Path(args.output_dir)
    csv_a = export_trades_csv(sim_a.trades, out_dir / "trades_closed_candle.csv")
    csv_b = export_trades_csv(sim_b.trades, out_dir / "trades_causal_limit.csv")
    summary_json = export_summary_json(
        path=out_dir / "summary_metrics.json",
        exchange_id=settings.exchange_id,
        portfolio_metrics={
            ExecutionVariant.CLOSED_CANDLE.value: metrics_a,
            ExecutionVariant.CAUSAL_LIMIT.value: metrics_b,
        },
        tf_reports={
            ExecutionVariant.CLOSED_CANDLE.value: tf_reports_a,
            ExecutionVariant.CAUSAL_LIMIT.value: tf_reports_b,
        },
        breakdowns={
            ExecutionVariant.CLOSED_CANDLE.value: bd_a,
            ExecutionVariant.CAUSAL_LIMIT.value: bd_b,
        },
        dataset_summary=dataset_summary,
    )
    print(f"\nExported trade logs : {csv_a}, {csv_b}")
    print(f"Exported summary    : {summary_json}")

    if not args.no_html:
        html_path = generate_html_report(
            output_path=out_dir / "index.html",
            exchange_id=settings.exchange_id,
            sim_a=sim_a,
            sim_b=sim_b,
            metrics_a=metrics_a,
            metrics_b=metrics_b,
            tf_reports_a=tf_reports_a,
            tf_reports_b=tf_reports_b,
            funding_warning=funding_warning,
        )
        print(f"Exported HTML report: {html_path}")

    print(f"\nCompleted Phase 3 backtest in {time.perf_counter() - t_start:.2f}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

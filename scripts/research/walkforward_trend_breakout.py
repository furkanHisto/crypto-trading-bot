"""Chronological Rolling Walk-Forward evaluation for Track 1A (``trend_breakout_v1``).

Evaluates a strictly causal, parameter-lean Donchian breakout + 1d EMA-200 macro filter
strategy across the 7-asset OKX USDT perpetual research basket on ``4h`` and ``1d``.

Protocol:
  - 12-month train / 3-month blind test, rolling forward in 3-month steps.
  - Coarse 3x3 (9-combo) parameter grid per timeframe (zero micro-tuning):
      * 4h: N in {30, 60, 120}, k in {2.0, 3.0, 4.0} (macro_ema_period = 200 fixed)
      * 1d: N in {20, 40, 60},  k in {2.0, 3.0, 4.0} (macro_ema_period = 200 fixed)
  - Zero-leakage train cutoff (positions still open at ``train_end`` closed at ``train_end``).
  - Selection metric: all-calendar-day annualized Sharpe ratio (with min-trade guard).
  - Continuous stitched OOS simulation (trades opened inside fold ``f`` ride under their
    frozen ``(N*, k*)`` until their causal trailing stop triggers).
  - Side-by-side comparison with unoptimized median baseline (4h: N=60,k=3; 1d: N=40,k=3).
  - Funding honesty: main tables and CSV/JSON exports book ``0.0`` for missing 8h funding
    events outside OKX retention (with explicit ``FundCov%``). A separate reporting-only
    **Funding Stress-Test** line deducts ``0.0001`` (0.01%/8h) per missing event on LONGs
    and ``0.0`` on SHORTs without mutating any trade records.

Usage:
    python scripts/research/walkforward_trend_breakout.py
    python scripts/research/walkforward_trend_breakout.py --exit-mode donchian_half
    python scripts/research/walkforward_trend_breakout.py --timeframes 4h --no-export
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.config import load_settings
from src.data.storage import load_funding_rates, load_ohlcv
from src.strategy.schemas import Direction
from src.strategy.trend_breakout import (
    DEFAULT_GRID_ATR_MULTS,
    DEFAULT_GRID_LOOKBACKS,
    LONG_MISSING_FUNDING_STRESS_RATE,
    SHORT_MISSING_FUNDING_STRESS_RATE,
    STRATEGY_ID,
    ExitMode,
    TrendBreakoutMetrics,
    TrendBreakoutStream,
    TrendBreakoutTrade,
    WalkForwardReport,
    compute_funding_stress_metrics,
    prepare_trend_breakout_stream,
    rebase_trades_metrics,
    run_rolling_walkforward,
)

# SPEC.md Track 1A exit gates
GATE_MIN_NET_PF = 1.25
GATE_MAX_DD_PCT = 20.0
GATE_YEARS = (2024, 2025, 2026)


def _fmt_pf(pf: float | None) -> str:
    if pf is None:
        return "INF"
    if not math.isfinite(pf):
        return "INF"
    return f"{pf:.2f}"


def _fmt_cov(cov: float | None) -> str:
    if cov is None:
        return "n/a"
    return f"{cov:5.1f}%"


def _fmt_signed_usd(val: float) -> str:
    sign = "+" if val >= 0.0 else "-"
    return f"{sign}${abs(val):,.2f}"


def _fmt_signed_pct(val: float) -> str:
    return f"{val:+.2f}%"


def _fmt_signed_r(val: float) -> str:
    return f"{val:+.3f}"


def _short_sym(symbol: str) -> str:
    return symbol.split("/", maxsplit=1)[0]


def _check_spec_gates(
    *,
    metrics: TrendBreakoutMetrics,
    trades: list[TrendBreakoutTrade],
    symbols: list[str],
    initial_equity_usd: float,
    stressed: bool = False,
) -> dict[str, Any]:
    required_profitable = (len(symbols) // 2) + 1
    profitable_coins = 0
    coin_net: dict[str, float] = {}
    for sym in symbols:
        sym_trades = [t for t in trades if t.symbol == sym]
        if not sym_trades:
            coin_net[sym] = 0.0
            continue
        if stressed:
            sm = compute_funding_stress_metrics(
                label=sym,
                trades=sym_trades,
                initial_equity_usd=initial_equity_usd,
                start_utc=metrics.start_utc,
                end_utc=metrics.end_utc,
            )
            net_val = sm.net_pnl_usd
        else:
            net_val = sum(t.net_pnl_usd for t in sym_trades)
        coin_net[sym] = net_val
        if net_val > 0.0:
            profitable_coins += 1

    pf_pass = (metrics.profit_factor is None and metrics.net_pnl_usd > 0.0) or (
        metrics.profit_factor is not None and metrics.profit_factor >= GATE_MIN_NET_PF
    )
    dd_pass = metrics.max_drawdown_pct <= GATE_MAX_DD_PCT
    breadth_pass = profitable_coins >= required_profitable
    overall = bool(pf_pass and dd_pass and breadth_pass and metrics.trades > 0)
    return {
        "overall_pass": overall,
        "pf_pass": pf_pass,
        "dd_pass": dd_pass,
        "breadth_pass": breadth_pass,
        "profitable_coins": profitable_coins,
        "total_coins": len(symbols),
        "required_profitable": required_profitable,
        "net_pf": metrics.profit_factor,
        "max_dd_pct": metrics.max_drawdown_pct,
        "coin_net_usd": coin_net,
    }


def _print_main_summary(report: WalkForwardReport) -> None:
    oos_start = report.folds[0].fold.test_start_utc.strftime("%Y-%m-%d")
    oos_end = report.folds[-1].fold.test_end_utc.strftime("%Y-%m-%d")
    print(
        f"\n--- A. Stitched Out-of-Sample Summary | TF={report.entry_tf} | "
        f"exit={report.exit_mode} | OOS: {oos_start} .. {oos_end} ({len(report.folds)} folds) ---"
    )
    header = (
        f"{'Line':<34} {'Trd':>4} {'Win%':>6} {'AvgW(R)':>8} {'AvgL(R)':>8} "
        f"{'NetExpR':>8} {'GrsPF':>6} {'NetPF':>6} {'Net$':>11} {'Net%':>8} "
        f"{'MaxDD%':>7} {'Sharpe':>7} {'MaxC':>4} {'MaxR%':>6} {'FundCov':>7} {'EOD':>3}"
    )
    print(header)
    print("-" * len(header))

    rows: list[tuple[str, TrendBreakoutMetrics, bool]] = [
        (f"Adaptive WF ({report.exit_mode})", report.wf_metrics, False),
        ("  |_ Stress (-0.01%/8h L miss)", report.wf_stress_metrics, True),
        (f"Median Fixed ({report.baseline_params.label})", report.baseline_metrics, False),
        ("  |_ Stress (-0.01%/8h L miss)", report.baseline_stress_metrics, True),
    ]
    for label, m, is_stress in rows:
        extra = (
            f"  [drag {_fmt_signed_usd(m.extra_stress_funding_usd)}]"
            if is_stress
            else ""
        )
        print(
            f"{label:<34} {m.trades:>4} {m.win_rate * 100.0:>5.1f}% "
            f"{_fmt_signed_r(m.avg_win_r):>8} {_fmt_signed_r(m.avg_loss_r):>8} "
            f"{_fmt_signed_r(m.expectancy_r):>8} {_fmt_pf(m.gross_profit_factor):>6} "
            f"{_fmt_pf(m.profit_factor):>6} {_fmt_signed_usd(m.net_pnl_usd):>11} "
            f"{_fmt_signed_pct(m.net_pnl_pct):>8} {m.max_drawdown_pct:>6.2f}% "
            f"{m.sharpe_ratio:>7.2f} {m.max_concurrent_open_positions:>4} "
            f"{m.max_open_risk_pct:>5.1f}% {_fmt_cov(m.funding_coverage_pct):>7} "
            f"{m.eod_trades:>3}{extra}"
        )


def _print_fold_log(report: WalkForwardReport, initial_equity_usd: float) -> None:
    print(f"\n--- B. Per-Fold Log (12m Train / 3m Blind Test) | TF={report.entry_tf} ---")
    header = (
        f"{'Fold':<4} {'Train Window':<23} {'Test Window':<23} {'Selected':<12} {'FB':>2} "
        f"{'TrnT':>4} {'TrnShp':>6} {'OOST':>4} {'Win%':>6} {'NetExpR':>8} "
        f"{'TotR':>7} {'NetPF':>6} {'PortNet$':>11} {'RebNet%':>8} {'FundCov':>7}"
    )
    print(header)
    print("-" * len(header))

    wf_trades = report.wf_result.trades
    for dec in report.folds:
        f = dec.fold
        tr_str = f"{f.train_start_utc:%Y-%m-%d}..{f.train_end_utc:%Y-%m-%d}"
        te_str = f"{f.test_start_utc:%Y-%m-%d}..{f.test_end_utc:%Y-%m-%d}"
        fold_trades = [t for t in wf_trades if t.fold_idx == f.fold_idx]
        reb = rebase_trades_metrics(
            label=f"F{f.fold_idx:02d}",
            trades=fold_trades,
            initial_equity_usd=initial_equity_usd,
            start_utc=f.test_start_utc,
            end_utc=f.test_end_utc,
        )
        port_net = sum(t.net_pnl_usd for t in fold_trades)
        fb = "Y" if dec.fallback_used else "-"
        print(
            f"F{f.fold_idx:02d}  {tr_str:<23} {te_str:<23} {dec.selected_params.label:<12} {fb:>2} "
            f"{dec.train_metrics.trades:>4} {dec.train_metrics.sharpe_ratio:>6.2f} "
            f"{reb.trades:>4} {reb.win_rate * 100.0:>5.1f}% {_fmt_signed_r(reb.expectancy_r):>8} "
            f"{reb.total_r:>+7.2f} {_fmt_pf(reb.profit_factor):>6} "
            f"{_fmt_signed_usd(port_net):>11} {_fmt_signed_pct(reb.net_pnl_pct):>8} "
            f"{_fmt_cov(reb.funding_coverage_pct):>7}"
        )


def _print_coin_breakdown(
    *,
    title: str,
    trades: list[TrendBreakoutTrade],
    symbols: list[str],
    initial_equity_usd: float,
    start_utc: datetime | None,
    end_utc: datetime | None,
) -> None:
    print(f"\n--- {title} ---")
    header = (
        f"{'Symbol':<14} {'Trd':>4} {'Win%':>6} {'AvgW(R)':>8} {'AvgL(R)':>8} "
        f"{'NetExpR':>8} {'TotR':>7} {'NetPF':>6} {'PortNet$':>11} {'RebNet%':>8} "
        f"{'RebDD%':>7} {'FundCov':>7}  Status"
    )
    print(header)
    print("-" * len(header))

    prof = 0
    for sym in symbols:
        sym_trades = [t for t in trades if t.symbol == sym]
        reb = rebase_trades_metrics(
            label=sym,
            trades=sym_trades,
            initial_equity_usd=initial_equity_usd,
            start_utc=start_utc,
            end_utc=end_utc,
        )
        port_net = sum(t.net_pnl_usd for t in sym_trades)
        if port_net > 0.0:
            status = "PROFIT"
            prof += 1
        elif port_net < 0.0:
            status = "LOSS"
        else:
            status = "FLAT"
        print(
            f"{sym:<14} {reb.trades:>4} {reb.win_rate * 100.0:>5.1f}% "
            f"{_fmt_signed_r(reb.avg_win_r):>8} {_fmt_signed_r(reb.avg_loss_r):>8} "
            f"{_fmt_signed_r(reb.expectancy_r):>8} {reb.total_r:>+7.2f} "
            f"{_fmt_pf(reb.profit_factor):>6} {_fmt_signed_usd(port_net):>11} "
            f"{_fmt_signed_pct(reb.net_pnl_pct):>8} {reb.max_drawdown_pct:>6.2f}% "
            f"{_fmt_cov(reb.funding_coverage_pct):>7}  {status}"
        )
    print(f"Profitable coins: {prof}/{len(symbols)}")


def _print_direction_breakdown(
    report: WalkForwardReport,
    initial_equity_usd: float,
) -> None:
    print(f"\n--- D. Long vs. Short Breakdown (OOS) | TF={report.entry_tf} ---")
    header = (
        f"{'Series / Side':<28} {'Trd':>4} {'Win%':>6} {'AvgW(R)':>8} {'AvgL(R)':>8} "
        f"{'NetExpR':>8} {'TotR':>7} {'NetPF':>6} {'PortNet$':>11} {'Cost$':>9} "
        f"{'Fund$':>9} {'FundCov':>7}"
    )
    print(header)
    print("-" * len(header))

    series_list = [
        ("Adaptive WF", report.wf_result.trades, report.wf_metrics),
        ("Median Fixed", report.baseline_result.trades, report.baseline_metrics),
    ]
    for s_name, all_trades, parent_m in series_list:
        for direction in (Direction.LONG, Direction.SHORT):
            sub = [t for t in all_trades if t.direction is direction]
            reb = rebase_trades_metrics(
                label=f"{s_name} {direction.value}",
                trades=sub,
                initial_equity_usd=initial_equity_usd,
                start_utc=parent_m.start_utc,
                end_utc=parent_m.end_utc,
            )
            port_net = sum(t.net_pnl_usd for t in sub)
            port_cost = sum(t.fees_usd + t.slippage_usd for t in sub)
            port_fund = sum(t.funding_pnl_usd for t in sub)
            print(
                f"{s_name + ' ' + direction.value:<28} {reb.trades:>4} "
                f"{reb.win_rate * 100.0:>5.1f}% {_fmt_signed_r(reb.avg_win_r):>8} "
                f"{_fmt_signed_r(reb.avg_loss_r):>8} {_fmt_signed_r(reb.expectancy_r):>8} "
                f"{reb.total_r:>+7.2f} {_fmt_pf(reb.profit_factor):>6} "
                f"{_fmt_signed_usd(port_net):>11} ${port_cost:>8,.2f} "
                f"{_fmt_signed_usd(port_fund):>9} {_fmt_cov(reb.funding_coverage_pct):>7}"
            )


def _print_yearly_stability(
    report: WalkForwardReport,
    initial_equity_usd: float,
) -> None:
    print(
        f"\n--- E. Year-over-Year OOS Stability (grouped by entry year) | TF={report.entry_tf} ---"
    )
    header = (
        f"{'Series / Year':<24} {'Trd':>4} {'Win%':>6} {'AvgW(R)':>8} {'AvgL(R)':>8} "
        f"{'NetExpR':>8} {'TotR':>7} {'NetPF':>6} {'AbsNet$':>11} {'RebNet%':>8} "
        f"{'RebDD%':>7} {'Sharpe':>7} {'FundCov':>7}"
    )
    print(header)
    print("-" * len(header))

    observed_years = {
        t.entry_time_utc.year
        for t in (*report.wf_result.trades, *report.baseline_result.trades)
    }
    years = sorted(set(GATE_YEARS) | observed_years)
    oos_start = report.folds[0].fold.test_start_utc
    oos_end = report.folds[-1].fold.test_end_utc

    for s_name, all_trades in (
        ("Adaptive WF", report.wf_result.trades),
        ("Median Fixed", report.baseline_result.trades),
    ):
        for yr in years:
            sub = [t for t in all_trades if t.entry_time_utc.year == yr]
            yr_start = max(oos_start, datetime(yr, 1, 1, tzinfo=UTC))
            yr_end = min(oos_end, datetime(yr, 12, 31, 23, 59, 59, tzinfo=UTC))
            if sub:
                yr_end = max(yr_end, max(t.exit_time_utc for t in sub))
            if yr_end < yr_start:
                yr_start = datetime(yr, 1, 1, tzinfo=UTC)
                yr_end = datetime(yr, 12, 31, 23, 59, 59, tzinfo=UTC)
            reb = rebase_trades_metrics(
                label=f"{s_name} {yr}",
                trades=sub,
                initial_equity_usd=initial_equity_usd,
                start_utc=yr_start,
                end_utc=yr_end,
            )
            abs_net = sum(t.net_pnl_usd for t in sub)
            print(
                f"{f'{s_name} {yr}':<24} {reb.trades:>4} {reb.win_rate * 100.0:>5.1f}% "
                f"{_fmt_signed_r(reb.avg_win_r):>8} {_fmt_signed_r(reb.avg_loss_r):>8} "
                f"{_fmt_signed_r(reb.expectancy_r):>8} {reb.total_r:>+7.2f} "
                f"{_fmt_pf(reb.profit_factor):>6} {_fmt_signed_usd(abs_net):>11} "
                f"{_fmt_signed_pct(reb.net_pnl_pct):>8} {reb.max_drawdown_pct:>6.2f}% "
                f"{reb.sharpe_ratio:>7.2f} {_fmt_cov(reb.funding_coverage_pct):>7}"
            )


def _print_gate_verdict(
    report: WalkForwardReport,
    symbols: list[str],
    initial_equity_usd: float,
) -> dict[str, Any]:
    print(
        f"\n--- F. SPEC.md Track 1A Exit Gate | TF={report.entry_tf} "
        f"(NetPF >= {GATE_MIN_NET_PF:.2f}, MaxDD <= {GATE_MAX_DD_PCT:.0f}%, "
        f">= {(len(symbols) // 2) + 1}/{len(symbols)} coins profitable) ---"
    )
    verdicts: dict[str, Any] = {}
    items = [
        ("Adaptive WF (honest)", "wf_honest", report.wf_metrics, report.wf_result.trades, False),
        (
            "Adaptive WF (stress)",
            "wf_stress",
            report.wf_stress_metrics,
            report.wf_result.trades,
            True,
        ),
        (
            "Median Fixed (honest)",
            "median_honest",
            report.baseline_metrics,
            report.baseline_result.trades,
            False,
        ),
        (
            "Median Fixed (stress)",
            "median_stress",
            report.baseline_stress_metrics,
            report.baseline_result.trades,
            True,
        ),
    ]
    for label, key, met, trds, is_stress in items:
        g = _check_spec_gates(
            metrics=met,
            trades=trds,
            symbols=symbols,
            initial_equity_usd=initial_equity_usd,
            stressed=is_stress,
        )
        verdicts[key] = g
        tag = "PASS" if g["overall_pass"] else "FAIL"
        pf_tag = "PASS" if g["pf_pass"] else "FAIL"
        dd_tag = "PASS" if g["dd_pass"] else "FAIL"
        br_tag = "PASS" if g["breadth_pass"] else "FAIL"
        print(
            f"  {label:<24} => [{tag:<4}]  "
            f"NetPF={_fmt_pf(g['net_pf']):>5} ({pf_tag}) | "
            f"MaxDD={g['max_dd_pct']:5.2f}% ({dd_tag}) | "
            f"Coins={g['profitable_coins']}/{g['total_coins']} ({br_tag})"
        )
    return verdicts


def _export_trades_csv(path: Path, trades: list[TrendBreakoutTrade]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = list(TrendBreakoutTrade.model_fields.keys())
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for t in trades:
            writer.writerow(t.model_dump(mode="json"))


def _export_reports(
    *,
    out_dir: Path,
    exit_mode: ExitMode,
    reports: list[WalkForwardReport],
    verdicts_by_tf: dict[str, dict[str, Any]],
    symbols: list[str],
    initial_equity_usd: float,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "strategy_id": STRATEGY_ID,
        "generated_utc": datetime.now(tz=UTC).isoformat(),
        "exit_mode": exit_mode,
        "funding_policy": (
            "Honest: missing 8h funding events outside exchange public retention are booked at 0.0 "
            "in all trades, CSVs, and primary metrics. See `funding_stress_test_diagnostic` for "
            "the reporting-only sensitivity check."
        ),
        "symbols": symbols,
        "initial_equity_usd": initial_equity_usd,
        "timeframes": {},
    }

    for rep in reports:
        tf = rep.entry_tf
        wf_csv = out_dir / f"oos_trades_{tf}_{exit_mode}_wf.csv"
        med_csv = out_dir / f"oos_trades_{tf}_{exit_mode}_median.csv"
        _export_trades_csv(wf_csv, rep.wf_result.trades)
        _export_trades_csv(med_csv, rep.baseline_result.trades)

        payload["timeframes"][tf] = {
            "entry_tf": tf,
            "exit_mode": exit_mode,
            "macro_ema_period": rep.macro_ema_period,
            "baseline_params": rep.baseline_params.model_dump(mode="json"),
            "folds": [
                {
                    "fold_idx": d.fold.fold_idx,
                    "train_start_utc": d.fold.train_start_utc.isoformat(),
                    "train_end_utc": d.fold.train_end_utc.isoformat(),
                    "test_start_utc": d.fold.test_start_utc.isoformat(),
                    "test_end_utc": d.fold.test_end_utc.isoformat(),
                    "selected_params": d.selected_params.model_dump(mode="json"),
                    "fallback_used": d.fallback_used,
                    "train_trades": d.train_metrics.trades,
                    "train_sharpe": d.train_metrics.sharpe_ratio,
                }
                for d in rep.folds
            ],
            "adaptive_wf_metrics": rep.wf_metrics.model_dump(mode="json"),
            "median_fixed_metrics": rep.baseline_metrics.model_dump(mode="json"),
            "funding_stress_test_diagnostic": {
                "note": "Reporting-only sensitivity check; NOT fabricated exchange funding data.",
                "long_missing_8h_rate": LONG_MISSING_FUNDING_STRESS_RATE,
                "short_missing_8h_rate": SHORT_MISSING_FUNDING_STRESS_RATE,
                "adaptive_wf_stressed_metrics": rep.wf_stress_metrics.model_dump(mode="json"),
                "median_fixed_stressed_metrics": rep.baseline_stress_metrics.model_dump(
                    mode="json"
                ),
            },
            "spec_gates": verdicts_by_tf[tf],
            "artifacts": {
                "wf_trades_csv": str(wf_csv),
                "median_trades_csv": str(med_csv),
            },
        }

    summary_path = out_dir / f"summary_{exit_mode}.json"
    with summary_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
    return summary_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run Track 1A (trend_breakout_v1) chronological Rolling Walk-Forward evaluation."
    )
    parser.add_argument(
        "--config",
        type=str,
        default="config/settings.yaml",
        help="Path to YAML settings file (default: config/settings.yaml).",
    )
    parser.add_argument(
        "--timeframes",
        nargs="+",
        default=None,
        help="Subset of timeframes to evaluate (default: research_basket.timeframes = 4h 1d).",
    )
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=None,
        help="Optional override symbol list (default: 7-asset research_basket.symbols).",
    )
    parser.add_argument(
        "--exit-mode",
        type=str,
        choices=("chandelier", "donchian_half"),
        default="chandelier",
        help="Trailing exit mode: 'chandelier' (default) or 'donchian_half' (M=max(5, N//2)).",
    )
    parser.add_argument(
        "--macro-ema",
        type=int,
        default=200,
        help="Fixed causal 1d macro EMA regime period (default: 200).",
    )
    parser.add_argument(
        "--train-months",
        type=int,
        default=12,
        help="Rolling train window length in calendar months (default: 12).",
    )
    parser.add_argument(
        "--test-months",
        type=int,
        default=3,
        help="Rolling blind test window length in calendar months (default: 3).",
    )
    parser.add_argument(
        "--step-months",
        type=int,
        default=3,
        help="Rolling forward step size in calendar months (default: 3).",
    )
    parser.add_argument(
        "--out-dir",
        type=str,
        default="data/reports/track1a_walkforward",
        help="Output directory for honest CSV/JSON exports (git-ignored).",
    )
    parser.add_argument(
        "--no-export",
        action="store_true",
        help="Skip writing CSV/JSON reports under data/reports/.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    t0 = time.perf_counter()
    args = parse_args(argv)
    settings = load_settings(args.config)
    exit_mode: ExitMode = args.exit_mode

    symbols = args.symbols or list(settings.research_basket.symbols)
    timeframes = [tf.strip().lower() for tf in (args.timeframes or settings.research_basket.timeframes)]
    bt_cfg = settings.backtest
    rsk_cfg = settings.risk

    print("=" * 116)
    print(
        f"TRACK 1A ROLLING WALK-FORWARD | strategy_id={STRATEGY_ID} | "
        f"exit_mode={exit_mode} | exchange={settings.exchange_id.upper()}"
    )
    print(
        f"Basket ({len(symbols)}): {', '.join(_short_sym(s) for s in symbols)} | "
        f"TFs: {', '.join(timeframes)} | Macro filter: 1d EMA-{args.macro_ema} (causal)"
    )
    print(
        f"Costs: taker={bt_cfg.taker_fee_pct * 100:.2f}%, slip={bt_cfg.slippage_pct * 100:.2f}%, "
        f"risk={rsk_cfg.risk_per_trade_pct * 100:.2f}%/trade, max_lev={rsk_cfg.max_leverage:.1f}x, "
        f"init_eq=${bt_cfg.initial_equity_usd:,.0f}, max_conc/sym=1"
    )
    print(
        f"Walk-Forward: {args.train_months}m train / {args.test_months}m blind test "
        f"(step {args.step_months}m) | Selection: all-calendar-day Sharpe | "
        f"ATR mult grid: {list(DEFAULT_GRID_ATR_MULTS)}"
    )
    print(
        f"Funding policy: honest (0.0 for missing 8h events outside retention) | "
        f"Stress line: -{LONG_MISSING_FUNDING_STRESS_RATE * 100:.2f}%/8h missing LONG, "
        f"{SHORT_MISSING_FUNDING_STRESS_RATE * 100:.2f}% SHORT"
    )
    print("=" * 116)

    # Load 1d macro frames & funding schedules once across all symbols.
    macro_dfs: dict[str, pd.DataFrame] = {}
    funding_dfs: dict[str, pd.DataFrame | None] = {}
    missing_files: list[str] = []

    for sym in symbols:
        df_1d = load_ohlcv(settings.data_dir, settings.exchange_id, sym, "1d")
        if df_1d is None or df_1d.empty:
            missing_files.append(f"{sym} 1d")
        else:
            macro_dfs[sym] = df_1d
        funding_dfs[sym] = load_funding_rates(settings.data_dir, settings.exchange_id, sym)

    if missing_files:
        print(
            "ERROR: Missing required local 1d Parquet files: "
            + ", ".join(missing_files)
            + "\nRun: python scripts/fetch_history.py --research-basket --incremental"
        )
        return 1

    reports: list[WalkForwardReport] = []
    verdicts_by_tf: dict[str, dict[str, Any]] = {}

    for tf in timeframes:
        max_lb = max(DEFAULT_GRID_LOOKBACKS[tf])
        streams: list[TrendBreakoutStream] = []
        print(f"\n{'=' * 116}")
        print(
            f"TIMEFRAME: {tf.upper()} | Lookback grid N={list(DEFAULT_GRID_LOOKBACKS[tf])} "
            f"x k={list(DEFAULT_GRID_ATR_MULTS)} (9 combos) | exit_mode={exit_mode}"
        )
        print(f"{'=' * 116}")
        print(
            f"{'Symbol':<15} {'Bars':>6} {'First UTC':<17} {'Last UTC':<17} "
            f"{'WarmupReady':<17} {'FundRows':>8}"
        )
        print("-" * 86)

        for sym in symbols:
            entry_df = (
                macro_dfs[sym]
                if tf == "1d"
                else load_ohlcv(settings.data_dir, settings.exchange_id, sym, tf)
            )
            if entry_df is None or entry_df.empty:
                print(
                    f"ERROR: Missing local Parquet for {sym} {tf}. "
                    f"Run: python scripts/fetch_history.py --research-basket --incremental"
                )
                return 1
            f_df = funding_dfs[sym]
            stream = prepare_trend_breakout_stream(
                symbol=sym,
                entry_tf=tf,
                entry_df=entry_df,
                macro_df=None if tf == "1d" else macro_dfs[sym],
                funding_df=f_df,
                macro_tf="1d",
                macro_ema_period=args.macro_ema,
            )
            streams.append(stream)

            first_s = pd.Timestamp(int(stream.open_ns[0]), unit="ns", tz="UTC").strftime(
                "%Y-%m-%d %H:%M"
            )
            last_s = pd.Timestamp(int(stream.close_ns[-1]), unit="ns", tz="UTC").strftime(
                "%Y-%m-%d %H:%M"
            )
            wr_ns = stream.first_valid_close_ns(max_lb)
            wr_s = (
                pd.Timestamp(wr_ns, unit="ns", tz="UTC").strftime("%Y-%m-%d %H:%M")
                if wr_ns is not None
                else "NOT_READY"
            )
            f_rows = 0 if f_df is None else len(f_df)
            print(f"{sym:<15} {stream.n_bars:>6} {first_s:<17} {last_s:<17} {wr_s:<17} {f_rows:>8}")

        report = run_rolling_walkforward(
            streams,
            entry_tf=tf,
            exit_mode=exit_mode,
            macro_ema_period=args.macro_ema,
            backtest_config=bt_cfg,
            risk_config=rsk_cfg,
            train_months=args.train_months,
            test_months=args.test_months,
            step_months=args.step_months,
        )
        reports.append(report)

        _print_main_summary(report)
        _print_fold_log(report, bt_cfg.initial_equity_usd)
        _print_coin_breakdown(
            title=f"C1. Per-Coin OOS Breakdown — Adaptive WF | TF={tf}",
            trades=report.wf_result.trades,
            symbols=symbols,
            initial_equity_usd=bt_cfg.initial_equity_usd,
            start_utc=report.wf_metrics.start_utc,
            end_utc=report.wf_metrics.end_utc,
        )
        _print_coin_breakdown(
            title=f"C2. Per-Coin OOS Breakdown — Median Fixed ({report.baseline_params.label}) | TF={tf}",
            trades=report.baseline_result.trades,
            symbols=symbols,
            initial_equity_usd=bt_cfg.initial_equity_usd,
            start_utc=report.baseline_metrics.start_utc,
            end_utc=report.baseline_metrics.end_utc,
        )
        _print_direction_breakdown(report, bt_cfg.initial_equity_usd)
        _print_yearly_stability(report, bt_cfg.initial_equity_usd)
        verdicts_by_tf[tf] = _print_gate_verdict(report, symbols, bt_cfg.initial_equity_usd)

    if not args.no_export and reports:
        summary_path = _export_reports(
            out_dir=Path(args.out_dir),
            exit_mode=exit_mode,
            reports=reports,
            verdicts_by_tf=verdicts_by_tf,
            symbols=symbols,
            initial_equity_usd=bt_cfg.initial_equity_usd,
        )
        print(f"\nExported honest CSV/JSON reports to: {summary_path}")

    elapsed = time.perf_counter() - t0
    print(f"Completed in {elapsed:.2f}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

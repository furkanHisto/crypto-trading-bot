"""CLI script & library to verify numeric parity against an exported TradingView CSV.

Usage:
    python scripts/verify_tv_parity.py path/to/tradingview_export.csv
    python scripts/verify_tv_parity.py path/to/tradingview_export.csv --warmup-bars 300 --threshold 1e-4
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.indicators.mwhalekiller import compute_mwhalekiller

DEFAULT_MAX_REL_ERROR = 1e-4  # 0.01%
DEFAULT_WARMUP_BARS = 300

_CLOSE_CANDIDATES = ("close", "Close", "CLOSE")
_EMA34_CANDIDATES = ("ema_34", "EMA", "EMA 34", "EMA34", "ema1", "EMA 1")
_SMA21_CANDIDATES = ("sma_21", "SMA", "SMA 21", "SMA21", "sma1", "SMA 1")
_EMA200_CANDIDATES = ("ema_200", "EMA200", "EMA 200", "ema2", "EMA 2")


@dataclass(frozen=True)
class MetricParityResult:
    """Parity statistics for a single indicator column."""

    indicator: str
    tv_column: str
    compared_rows: int
    max_abs_error: float
    max_rel_error: float
    mean_rel_error: float
    threshold: float
    passed: bool


@dataclass(frozen=True)
class ParityReport:
    """Aggregated TradingView CSV parity verification report."""

    csv_path: Path
    total_rows: int
    warmup_bars: int
    threshold: float
    metrics: dict[str, MetricParityResult]
    passed: bool


def _resolve_column(
    columns: list[str],
    explicit: str | None,
    candidates: tuple[str, ...],
    label: str,
) -> str:
    if explicit is not None:
        if explicit in columns:
            return explicit
        raise ValueError(f"Explicit column '{explicit}' for {label} not found in CSV: {columns}")

    lower_map = {col.strip().lower(): col for col in columns}
    for cand in candidates:
        if cand in columns:
            return cand
        match = lower_map.get(cand.lower())
        if match is not None:
            return match

    raise ValueError(
        f"Could not auto-detect column for {label}. Tried {candidates}; found columns: {columns}"
    )


def verify_tv_csv_parity(
    csv_path: str | Path,
    warmup_bars: int = DEFAULT_WARMUP_BARS,
    max_rel_error: float = DEFAULT_MAX_REL_ERROR,
    close_col: str | None = None,
    ema_34_col: str | None = None,
    sma_21_col: str | None = None,
    ema_200_col: str | None = None,
) -> ParityReport:
    """Compare Python MWhalekiller V2 calculations against an exported TradingView CSV.

    Fails (``report.passed == False``) if any indicator has zero comparable rows after
    ``warmup_bars`` or if its maximum relative error is ``>= max_rel_error`` (default ``1e-4``).
    """
    path = Path(csv_path)
    if not path.exists():
        raise FileNotFoundError(f"TradingView CSV file not found: {path}")

    df = pd.read_csv(path)
    if df.empty:
        raise ValueError(f"TradingView CSV file is empty: {path}")

    cols = list(df.columns)
    resolved_close = _resolve_column(cols, close_col, _CLOSE_CANDIDATES, "close")
    resolved_ema34 = _resolve_column(cols, ema_34_col, _EMA34_CANDIDATES, "ema_34")
    resolved_sma21 = _resolve_column(cols, sma_21_col, _SMA21_CANDIDATES, "sma_21")
    resolved_ema200 = _resolve_column(cols, ema_200_col, _EMA200_CANDIDATES, "ema_200")

    if warmup_bars < 0 or warmup_bars >= len(df):
        raise ValueError(
            f"warmup_bars ({warmup_bars}) must be >= 0 and < total CSV rows ({len(df)})."
        )

    calc_input = pd.DataFrame(
        {
            "close": pd.to_numeric(df[resolved_close], errors="coerce"),
            "is_closed": True,
        }
    )
    computed = compute_mwhalekiller(calc_input, close_col="close")

    mapping = {
        "ema_34": resolved_ema34,
        "sma_21": resolved_sma21,
        "ema_200": resolved_ema200,
    }

    metrics: dict[str, MetricParityResult] = {}
    all_passed = True

    for py_col, tv_col in mapping.items():
        py_slice = computed[py_col].iloc[warmup_bars:].to_numpy(dtype=np.float64)
        tv_slice = pd.to_numeric(df[tv_col].iloc[warmup_bars:], errors="coerce").to_numpy(
            dtype=np.float64
        )

        valid = np.isfinite(py_slice) & np.isfinite(tv_slice)
        compared_rows = int(valid.sum())

        if compared_rows == 0:
            metric = MetricParityResult(
                indicator=py_col,
                tv_column=tv_col,
                compared_rows=0,
                max_abs_error=float("inf"),
                max_rel_error=float("inf"),
                mean_rel_error=float("inf"),
                threshold=max_rel_error,
                passed=False,
            )
            all_passed = False
        else:
            abs_err = np.abs(py_slice[valid] - tv_slice[valid])
            denom = np.maximum(np.abs(tv_slice[valid]), 1e-12)
            rel_err = abs_err / denom
            max_abs = float(np.max(abs_err))
            max_rel = float(np.max(rel_err))
            mean_rel = float(np.mean(rel_err))
            passed = max_rel < max_rel_error
            if not passed:
                all_passed = False

            metric = MetricParityResult(
                indicator=py_col,
                tv_column=tv_col,
                compared_rows=compared_rows,
                max_abs_error=max_abs,
                max_rel_error=max_rel,
                mean_rel_error=mean_rel,
                threshold=max_rel_error,
                passed=passed,
            )

        metrics[py_col] = metric

    return ParityReport(
        csv_path=path,
        total_rows=len(df),
        warmup_bars=warmup_bars,
        threshold=max_rel_error,
        metrics=metrics,
        passed=all_passed,
    )


def _print_report(report: ParityReport) -> None:
    print(f"\n=== TradingView Parity Report: {report.csv_path} ===")
    print(
        f"Rows: {report.total_rows} | Warmup skipped: {report.warmup_bars} | "
        f"Max allowed rel error: < {report.threshold:.6f} ({report.threshold * 100:.4f}%)"
    )
    header = (
        f"{'Indicator':<10} {'TV Column':<12} {'Compared':>8} "
        f"{'Max Abs Err':>14} {'Max Rel Err':>14} {'Max Rel %':>11}  Status"
    )
    print(header)
    print("-" * len(header))
    for metric in report.metrics.values():
        status = "PASS" if metric.passed else "FAIL"
        print(
            f"{metric.indicator:<10} {metric.tv_column:<12} {metric.compared_rows:>8} "
            f"{metric.max_abs_error:>14.8e} {metric.max_rel_error:>14.8e} "
            f"{metric.max_rel_error * 100:>10.6f}%  {status}"
        )
    print(f"\nOverall Parity Verdict: {'PASS' if report.passed else 'FAIL'}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify MWhalekiller V2 numeric parity against a TradingView CSV export."
    )
    parser.add_argument("csv_path", type=str, help="Path to exported TradingView CSV file.")
    parser.add_argument(
        "--warmup-bars",
        type=int,
        default=DEFAULT_WARMUP_BARS,
        help=f"Number of initial bars to skip for EMA convergence (default: {DEFAULT_WARMUP_BARS}).",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=DEFAULT_MAX_REL_ERROR,
        help=f"Maximum allowed relative error (default: {DEFAULT_MAX_REL_ERROR} = 0.01%%).",
    )
    parser.add_argument("--close-col", type=str, default=None, help="Override close column name.")
    parser.add_argument("--ema34-col", type=str, default=None, help="Override EMA 34 column name.")
    parser.add_argument("--sma21-col", type=str, default=None, help="Override SMA 21 column name.")
    parser.add_argument(
        "--ema200-col", type=str, default=None, help="Override EMA 200 column name."
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = verify_tv_csv_parity(
        csv_path=args.csv_path,
        warmup_bars=args.warmup_bars,
        max_rel_error=args.threshold,
        close_col=args.close_col,
        ema_34_col=args.ema34_col,
        sma_21_col=args.sma21_col,
        ema_200_col=args.ema200_col,
    )
    _print_report(report)
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())

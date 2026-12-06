"""Local Parquet storage, incremental upserts, and OHLCV integrity validation."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from src.config import timeframe_to_timedelta
from src.data.exchange_client import (
    FUNDING_COLUMNS,
    OHLCV_COLUMNS,
    empty_funding_dataframe,
    empty_ohlcv_dataframe,
)


def sanitize_symbol(symbol: str) -> str:
    """Convert a CCXT market symbol into a cross-platform filesystem-safe folder name.

    Example: ``BTC/USDT:USDT`` -> ``BTC_USDT_USDT``.
    """
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", symbol.strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        raise ValueError(f"Cannot sanitize empty symbol: '{symbol}'")
    return cleaned


def ohlcv_parquet_path(
    data_dir: str | Path,
    exchange_id: str,
    symbol: str,
    timeframe: str,
) -> Path:
    """Return canonical Parquet path: data/parquet/{exchange}/{sanitized_symbol}/{timeframe}.parquet."""
    return (
        Path(data_dir)
        / exchange_id.strip().lower()
        / sanitize_symbol(symbol)
        / f"{timeframe.strip().lower()}.parquet"
    )


def funding_parquet_path(
    data_dir: str | Path,
    exchange_id: str,
    symbol: str,
) -> Path:
    """Return canonical funding Parquet path: data/parquet/{exchange}/{sanitized_symbol}/funding_rates.parquet."""
    return (
        Path(data_dir)
        / exchange_id.strip().lower()
        / sanitize_symbol(symbol)
        / "funding_rates.parquet"
    )


@dataclass(frozen=True)
class CandleGap:
    """Represents a contiguous range of missing candles between two timestamps."""

    expected_start: pd.Timestamp
    actual_next: pd.Timestamp
    missing_bars: int


@dataclass
class ValidationReport:
    """Structured integrity report for an OHLCV dataset."""

    is_valid: bool
    row_count: int
    duplicate_count: int
    is_monotonic_increasing: bool
    non_closed_count: int
    gaps: list[CandleGap] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    first_timestamp: pd.Timestamp | None = None
    last_timestamp: pd.Timestamp | None = None


def validate_ohlcv_dataframe(df: pd.DataFrame, timeframe: str) -> ValidationReport:
    """Validate OHLCV integrity: UTC ordering, no duplicates, closed candles only, zero gaps."""
    errors: list[str] = []
    gaps: list[CandleGap] = []

    if df.empty:
        return ValidationReport(
            is_valid=False,
            row_count=0,
            duplicate_count=0,
            is_monotonic_increasing=True,
            non_closed_count=0,
            gaps=[],
            errors=["OHLCV DataFrame is empty."],
        )

    missing_cols = [col for col in OHLCV_COLUMNS if col not in df.columns]
    if missing_cols:
        errors.append(f"Missing required OHLCV columns: {missing_cols}")
        return ValidationReport(
            is_valid=False,
            row_count=len(df),
            duplicate_count=0,
            is_monotonic_increasing=False,
            non_closed_count=0,
            gaps=[],
            errors=errors,
        )

    ts = df["timestamp"]
    if not isinstance(ts.dtype, pd.DatetimeTZDtype) or str(ts.dt.tz) != "UTC":
        errors.append("timestamp column must be timezone-aware UTC (datetime64[ns, UTC]).")

    duplicate_count = int(ts.duplicated().sum())
    if duplicate_count > 0:
        errors.append(f"Found {duplicate_count} duplicate timestamp(s).")

    is_monotonic = bool(ts.is_monotonic_increasing)
    if not is_monotonic:
        errors.append("Timestamps are not sorted in monotonic ascending order.")

    non_closed_count = int((~df["is_closed"].astype(bool)).sum())
    if non_closed_count > 0:
        errors.append(f"Found {non_closed_count} unclosed candle(s) (is_closed == False).")

    numeric_cols = ["open", "high", "low", "close", "volume"]
    if df[numeric_cols].isna().any().any():
        errors.append("Found NaN values in OHLCV numeric columns.")

    if (df["high"] < df[["open", "close"]].max(axis=1)).any():
        errors.append("Found candle(s) where high < max(open, close).")
    if (df["low"] > df[["open", "close"]].min(axis=1)).any():
        errors.append("Found candle(s) where low > min(open, close).")
    if (df["volume"] < 0).any():
        errors.append("Found candle(s) with negative volume.")

    # Detect exact timeframe gaps only when timestamps are monotonic and UTC-aware.
    tf_delta = timeframe_to_timedelta(timeframe)
    if len(df) >= 2 and isinstance(ts.dtype, pd.DatetimeTZDtype):
        ordered_ts = ts if is_monotonic else ts.sort_values()
        diffs = ordered_ts.diff()
        gap_mask = diffs > tf_delta
        if gap_mask.any():
            for idx in ordered_ts.index[gap_mask]:
                pos = ordered_ts.index.get_loc(idx)
                prev_ts = ordered_ts.iloc[pos - 1]
                curr_ts = ordered_ts.iloc[pos]
                delta = curr_ts - prev_ts
                missing_bars = round(delta / tf_delta) - 1
                if missing_bars > 0:
                    gaps.append(
                        CandleGap(
                            expected_start=prev_ts + tf_delta,
                            actual_next=curr_ts,
                            missing_bars=missing_bars,
                        )
                    )
            if gaps:
                total_missing = sum(g.missing_bars for g in gaps)
                errors.append(
                    f"Detected {len(gaps)} candle gap(s) totaling {total_missing} missing bar(s)."
                )

    first_ts = ts.iloc[0] if len(df) > 0 and isinstance(ts.dtype, pd.DatetimeTZDtype) else None
    last_ts = ts.iloc[-1] if len(df) > 0 and isinstance(ts.dtype, pd.DatetimeTZDtype) else None

    return ValidationReport(
        is_valid=len(errors) == 0,
        row_count=len(df),
        duplicate_count=duplicate_count,
        is_monotonic_increasing=is_monotonic,
        non_closed_count=non_closed_count,
        gaps=gaps,
        errors=errors,
        first_timestamp=first_ts,
        last_timestamp=last_ts,
    )


def _atomic_write_parquet(df: pd.DataFrame, path: Path) -> None:
    """Atomically write a DataFrame to Parquet via temporary file + replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}")
    try:
        df.to_parquet(tmp_path, engine="pyarrow", index=False)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def load_ohlcv(
    data_dir: str | Path,
    exchange_id: str,
    symbol: str,
    timeframe: str,
) -> pd.DataFrame:
    """Load stored OHLCV Parquet file, or return an empty DataFrame if not present."""
    path = ohlcv_parquet_path(data_dir, exchange_id, symbol, timeframe)
    if not path.exists():
        return empty_ohlcv_dataframe()

    df = pd.read_parquet(path, engine="pyarrow")
    if df.empty:
        return empty_ohlcv_dataframe()

    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df["close_time"] = pd.to_datetime(df["close_time"], utc=True)
    df["is_closed"] = df["is_closed"].astype(bool)
    return df[OHLCV_COLUMNS].sort_values("timestamp").reset_index(drop=True)


def save_ohlcv(
    df: pd.DataFrame,
    data_dir: str | Path,
    exchange_id: str,
    symbol: str,
    timeframe: str,
    validate: bool = True,
) -> tuple[Path, ValidationReport]:
    """Save an OHLCV DataFrame to Parquet, optionally validating integrity first."""
    path = ohlcv_parquet_path(data_dir, exchange_id, symbol, timeframe)
    cleaned = df[OHLCV_COLUMNS].copy()
    cleaned["timestamp"] = pd.to_datetime(cleaned["timestamp"], utc=True)
    cleaned["close_time"] = pd.to_datetime(cleaned["close_time"], utc=True)
    cleaned["is_closed"] = cleaned["is_closed"].astype(bool)
    cleaned = (
        cleaned.drop_duplicates(subset=["timestamp"], keep="last")
        .sort_values("timestamp", ascending=True)
        .reset_index(drop=True)
    )

    report = validate_ohlcv_dataframe(cleaned, timeframe=timeframe)
    if validate and report.non_closed_count > 0:
        raise ValueError(
            f"Refusing to persist {report.non_closed_count} unclosed candle(s) to {path}."
        )

    _atomic_write_parquet(cleaned, path)
    return path, report


def upsert_ohlcv(
    new_df: pd.DataFrame,
    data_dir: str | Path,
    exchange_id: str,
    symbol: str,
    timeframe: str,
) -> tuple[Path, ValidationReport]:
    """Incrementally merge new closed candles into existing Parquet file and validate."""
    existing = load_ohlcv(data_dir, exchange_id, symbol, timeframe)
    if existing.empty:
        combined = new_df.copy()
    elif new_df.empty:
        combined = existing.copy()
    else:
        combined = pd.concat([existing, new_df], ignore_index=True)

    return save_ohlcv(
        combined,
        data_dir=data_dir,
        exchange_id=exchange_id,
        symbol=symbol,
        timeframe=timeframe,
        validate=True,
    )


def load_funding_rates(
    data_dir: str | Path,
    exchange_id: str,
    symbol: str,
) -> pd.DataFrame:
    """Load stored funding rates Parquet file, or return an empty DataFrame if absent."""
    path = funding_parquet_path(data_dir, exchange_id, symbol)
    if not path.exists():
        return empty_funding_dataframe()

    df = pd.read_parquet(path, engine="pyarrow")
    if df.empty:
        return empty_funding_dataframe()

    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df["symbol"] = df["symbol"].astype("string")
    df["funding_rate"] = df["funding_rate"].astype("float64")
    return df[FUNDING_COLUMNS].sort_values("timestamp").reset_index(drop=True)


def upsert_funding_rates(
    new_df: pd.DataFrame,
    data_dir: str | Path,
    exchange_id: str,
    symbol: str,
) -> tuple[Path, int]:
    """Incrementally merge new funding rate records into Parquet storage."""
    path = funding_parquet_path(data_dir, exchange_id, symbol)
    existing = load_funding_rates(data_dir, exchange_id, symbol)
    if existing.empty:
        combined = new_df.copy()
    elif new_df.empty:
        combined = existing.copy()
    else:
        combined = pd.concat([existing, new_df], ignore_index=True)

    if combined.empty:
        _atomic_write_parquet(empty_funding_dataframe(), path)
        return path, 0

    combined["timestamp"] = pd.to_datetime(combined["timestamp"], utc=True)
    combined["symbol"] = combined["symbol"].astype("string")
    combined["funding_rate"] = combined["funding_rate"].astype("float64")
    combined = (
        combined[FUNDING_COLUMNS]
        .drop_duplicates(subset=["timestamp"], keep="last")
        .sort_values("timestamp", ascending=True)
        .reset_index(drop=True)
    )
    _atomic_write_parquet(combined, path)
    return path, len(combined)


ALLOWED_OKX_FUNDING_INTERVAL_HOURS: tuple[int, ...] = (1, 2, 4, 8)
_FUNDING_JITTER_TOLERANCE_SECONDS = 60.0


def _normalize_allowed_funding_intervals(
    allowed_interval_hours: tuple[int, ...],
) -> tuple[int, ...]:
    cleaned = tuple(sorted({int(h) for h in allowed_interval_hours}))
    if not cleaned:
        raise ValueError("allowed_interval_hours must not be empty.")
    for h in cleaned:
        if h <= 0 or 24 % h != 0:
            raise ValueError(
                f"Invalid funding interval hour {h}: must be a positive integer dividing 24."
            )
    return cleaned


def infer_funding_interval_hours(
    df: pd.DataFrame | None,
    *,
    allowed_interval_hours: tuple[int, ...] = ALLOWED_OKX_FUNDING_INTERVAL_HOURS,
    default_hours: int = 8,
) -> int:
    """Infer the dominant valid funding interval (hours) from a funding DataFrame."""
    if df is None or len(df) < 2 or "timestamp" not in df.columns:
        return int(default_hours)
    allowed = _normalize_allowed_funding_intervals(allowed_interval_hours)
    allowed_set = set(allowed)
    ts = pd.to_datetime(df["timestamp"], utc=True).sort_values()
    diffs_sec = ts.diff().dt.total_seconds().dropna().to_numpy(dtype=np.float64)
    valid_hours: list[int] = []
    for sec in diffs_sec:
        if sec <= 0.0:
            continue
        nearest_h = round(sec / 3_600.0)
        if nearest_h in allowed_set and abs(sec - nearest_h * 3_600.0) <= _FUNDING_JITTER_TOLERANCE_SECONDS:
            valid_hours.append(int(nearest_h))
    if not valid_hours:
        return int(default_hours)
    med = float(np.median(valid_hours))
    candidates = sorted(set(valid_hours))
    return min(candidates, key=lambda h: (abs(h - med), -h))


@dataclass
class FundingValidationReport:
    """Structured integrity report for a historical perpetual funding-rate dataset."""

    is_valid: bool
    row_count: int
    duplicate_count: int
    is_monotonic_increasing: bool
    nan_or_inf_count: int
    gaps: list[CandleGap] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    first_timestamp: pd.Timestamp | None = None
    last_timestamp: pd.Timestamp | None = None
    min_rate: float | None = None
    max_rate: float | None = None
    observed_intervals_hours: list[int] = field(default_factory=list)


def validate_funding_dataframe(
    df: pd.DataFrame,
    expected_interval_hours: int = 8,
    max_abs_rate: float = 0.10,
    allowed_interval_hours: tuple[int, ...] = ALLOWED_OKX_FUNDING_INTERVAL_HOURS,
) -> FundingValidationReport:
    """Validate UTC ordering, deduplication, finite numeric rates, and variable OKX intervals.

    Accepts valid positive integer hour intervals dividing 24 (default ``(1, 2, 4, 8)``) so
    symbols with dynamic 4h/1h funding cadences (e.g. ``ZEC/USDT:USDT`` on OKX) validate
    cleanly without breaking 8h gap-detection parity for Track 1A.
    """
    allowed = _normalize_allowed_funding_intervals(allowed_interval_hours)
    allowed_set = set(allowed)
    max_allowed_h = allowed[-1]
    if expected_interval_hours <= 0 or 24 % expected_interval_hours != 0:
        raise ValueError(
            f"expected_interval_hours must be a positive integer dividing 24, got {expected_interval_hours}."
        )

    errors: list[str] = []
    gaps: list[CandleGap] = []
    observed_intervals_hours: list[int] = []

    if df.empty:
        return FundingValidationReport(
            is_valid=False,
            row_count=0,
            duplicate_count=0,
            is_monotonic_increasing=True,
            nan_or_inf_count=0,
            gaps=[],
            errors=["Funding rate DataFrame is empty."],
        )

    required_cols = ("timestamp", "funding_rate")
    missing_cols = [col for col in required_cols if col not in df.columns]
    if missing_cols:
        return FundingValidationReport(
            is_valid=False,
            row_count=len(df),
            duplicate_count=0,
            is_monotonic_increasing=False,
            nan_or_inf_count=0,
            gaps=[],
            errors=[f"Missing required funding columns: {missing_cols}"],
        )

    ts = df["timestamp"]
    is_utc = isinstance(ts.dtype, pd.DatetimeTZDtype) and str(ts.dt.tz) == "UTC"
    if not is_utc:
        errors.append("timestamp column must be timezone-aware UTC (datetime64[ns, UTC]).")

    duplicate_count = int(ts.duplicated().sum())
    if duplicate_count > 0:
        errors.append(f"Found {duplicate_count} duplicate funding timestamp(s).")

    is_monotonic = bool(ts.is_monotonic_increasing)
    if not is_monotonic:
        errors.append("Funding timestamps are not sorted in monotonic ascending order.")

    rates = pd.to_numeric(df["funding_rate"], errors="coerce").to_numpy(dtype=np.float64)
    nan_or_inf_count = int((~np.isfinite(rates)).sum())
    if nan_or_inf_count > 0:
        errors.append(f"Found {nan_or_inf_count} NaN/inf funding_rate value(s).")

    finite_rates = rates[np.isfinite(rates)]
    min_rate = float(finite_rates.min()) if len(finite_rates) > 0 else None
    max_rate = float(finite_rates.max()) if len(finite_rates) > 0 else None
    if len(finite_rates) > 0 and float(np.max(np.abs(finite_rates))) > max_abs_rate:
        errors.append(
            f"Funding rate magnitude exceeds sanity threshold {max_abs_rate:.2%} "
            f"(min={min_rate:.4%}, max={max_rate:.4%})."
        )

    if len(df) >= 2 and isinstance(ts.dtype, pd.DatetimeTZDtype):
        ordered_ts = (ts if is_monotonic else ts.sort_values()).reset_index(drop=True)
        diffs_sec = ordered_ts.diff().dt.total_seconds().to_numpy(dtype=np.float64)

        valid_hours: list[int] = []
        for sec in diffs_sec[1:]:
            if not np.isfinite(sec) or sec <= 0.0:
                continue
            nearest_h = round(sec / 3_600.0)
            if (
                nearest_h in allowed_set
                and abs(sec - nearest_h * 3_600.0) <= _FUNDING_JITTER_TOLERANCE_SECONDS
            ):
                valid_hours.append(int(nearest_h))

        observed_intervals_hours = sorted(set(valid_hours))
        if valid_hours:
            med_h = float(np.median(valid_hours))
            gap_step_h = min(observed_intervals_hours, key=lambda h: (abs(h - med_h), -h))
        else:
            gap_step_h = int(expected_interval_hours)
        gap_step_delta = timedelta(hours=gap_step_h)

        unexpected_msgs: list[str] = []
        max_allowed_sec = max_allowed_h * 3_600.0 + _FUNDING_JITTER_TOLERANCE_SECONDS

        for pos in range(1, len(ordered_ts)):
            sec = float(diffs_sec[pos])
            if not np.isfinite(sec) or sec <= 0.0:
                continue
            nearest_h = round(sec / 3_600.0)
            is_near_whole_h = abs(sec - nearest_h * 3_600.0) <= _FUNDING_JITTER_TOLERANCE_SECONDS
            if is_near_whole_h and nearest_h in allowed_set:
                continue

            prev_ts = ordered_ts.iloc[pos - 1]
            curr_ts = ordered_ts.iloc[pos]
            if sec > max_allowed_sec:
                missing = max(1, round(sec / (gap_step_h * 3_600.0)) - 1)
                gaps.append(
                    CandleGap(
                        expected_start=prev_ts + gap_step_delta,
                        actual_next=curr_ts,
                        missing_bars=missing,
                    )
                )
            else:
                if is_near_whole_h and nearest_h > gap_step_h and nearest_h % gap_step_h == 0:
                    missing = (nearest_h // gap_step_h) - 1
                    gaps.append(
                        CandleGap(
                            expected_start=prev_ts + gap_step_delta,
                            actual_next=curr_ts,
                            missing_bars=missing,
                        )
                    )
                else:
                    unexpected_msgs.append(
                        f"{sec / 3_600.0:.2f}h ({prev_ts.isoformat()} -> {curr_ts.isoformat()})"
                    )

        if gaps:
            total_missing = sum(g.missing_bars for g in gaps)
            errors.append(
                f"Detected {len(gaps)} funding gap(s) totaling {total_missing} missing "
                f"{gap_step_h}h record(s)."
            )
        if unexpected_msgs:
            preview = ", ".join(unexpected_msgs[:3])
            extra = f" (+{len(unexpected_msgs) - 3} more)" if len(unexpected_msgs) > 3 else ""
            errors.append(
                f"Detected {len(unexpected_msgs)} invalid funding interval(s) outside "
                f"{list(allowed)}h: {preview}{extra}."
            )

    first_ts = ts.iloc[0] if len(df) > 0 and isinstance(ts.dtype, pd.DatetimeTZDtype) else None
    last_ts = ts.iloc[-1] if len(df) > 0 and isinstance(ts.dtype, pd.DatetimeTZDtype) else None

    return FundingValidationReport(
        is_valid=len(errors) == 0,
        row_count=len(df),
        duplicate_count=duplicate_count,
        is_monotonic_increasing=is_monotonic,
        nan_or_inf_count=nan_or_inf_count,
        gaps=gaps,
        errors=errors,
        first_timestamp=first_ts,
        last_timestamp=last_ts,
        min_rate=min_rate,
        max_rate=max_rate,
        observed_intervals_hours=observed_intervals_hours,
    )

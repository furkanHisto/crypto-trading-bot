"""Unit tests for open-candle filtering, pagination termination, Parquet storage, and gap detection."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import pandas as pd
import pytest

from src.config import ExchangeOptions, timeframe_to_ms
from src.data.exchange_client import CCXTExchangeClient, filter_closed_candles
from src.data.storage import (
    load_ohlcv,
    ohlcv_parquet_path,
    sanitize_symbol,
    upsert_ohlcv,
    validate_ohlcv_dataframe,
)


def _make_closed_ohlcv(
    start_utc: datetime,
    count: int,
    timeframe_minutes: int,
) -> pd.DataFrame:
    rows = []
    delta = timedelta(minutes=timeframe_minutes)
    for i in range(count):
        ts = start_utc + i * delta
        rows.append(
            {
                "timestamp": ts,
                "close_time": ts + delta,
                "open": 100.0 + i,
                "high": 102.0 + i,
                "low": 99.0 + i,
                "close": 101.0 + i,
                "volume": 10.0 + i,
                "is_closed": True,
            }
        )
    df = pd.DataFrame(rows)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df["close_time"] = pd.to_datetime(df["close_time"], utc=True)
    df["is_closed"] = df["is_closed"].astype(bool)
    return df


def test_filter_closed_candles_strips_open_candles_strictly_utc() -> None:
    """Only candles whose close_time <= now_utc may survive."""
    # Reference UTC time: 12:15:00 exactly ->
    #   11:45 (closes 12:00) -> CLOSED
    #   12:00 (closes 12:15) -> CLOSED (exact boundary)
    #   12:15 (closes 12:30) -> OPEN (must be stripped)
    now_utc = datetime(2026, 1, 10, 12, 15, 0, tzinfo=UTC)
    raw = pd.DataFrame(
        [
            [int(datetime(2026, 1, 10, 11, 45, tzinfo=UTC).timestamp() * 1000), 100, 105, 99, 104, 50],
            [int(datetime(2026, 1, 10, 12, 0, tzinfo=UTC).timestamp() * 1000), 104, 106, 103, 105, 60],
            [int(datetime(2026, 1, 10, 12, 15, tzinfo=UTC).timestamp() * 1000), 105, 108, 104, 107, 12],
        ],
        columns=["timestamp", "open", "high", "low", "close", "volume"],
    )

    filtered = filter_closed_candles(raw, timeframe="15m", now_utc=now_utc)
    assert len(filtered) == 2
    assert filtered["is_closed"].all()
    assert filtered["timestamp"].iloc[-1] == pd.Timestamp("2026-01-10T12:00:00Z")
    assert filtered["close_time"].iloc[-1] == pd.Timestamp("2026-01-10T12:15:00Z")

    # 1 second earlier (12:14:59 UTC): the 12:00 candle is STILL OPEN and must be stripped.
    earlier_utc = datetime(2026, 1, 10, 12, 14, 59, tzinfo=UTC)
    filtered_earlier = filter_closed_candles(raw, timeframe="15m", now_utc=earlier_utc)
    assert len(filtered_earlier) == 1
    assert filtered_earlier["timestamp"].iloc[0] == pd.Timestamp("2026-01-10T11:45:00Z")

    # Naive now_utc must raise ValueError.
    with pytest.raises(ValueError, match="timezone-aware"):
        filter_closed_candles(raw, timeframe="15m", now_utc=datetime(2026, 1, 10, 12, 15, 0))


def test_validate_ohlcv_detects_gaps_duplicates_and_unsorted() -> None:
    """Gap detector must pinpoint missing bars, duplicates, and unsorted timestamps."""
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    df = _make_closed_ohlcv(start, count=10, timeframe_minutes=60)

    # Clean data passes with zero gaps.
    clean_report = validate_ohlcv_dataframe(df, timeframe="1h")
    assert clean_report.is_valid
    assert clean_report.gaps == []
    assert clean_report.duplicate_count == 0
    assert clean_report.is_monotonic_increasing

    # Remove bars at index 4 and 5 -> 1 gap of 2 missing 1h candles.
    gapped = df.drop(index=[4, 5]).reset_index(drop=True)
    gap_report = validate_ohlcv_dataframe(gapped, timeframe="1h")
    assert not gap_report.is_valid
    assert len(gap_report.gaps) == 1
    assert gap_report.gaps[0].missing_bars == 2
    assert gap_report.gaps[0].expected_start == pd.Timestamp("2026-01-01T04:00:00Z")
    assert gap_report.gaps[0].actual_next == pd.Timestamp("2026-01-01T06:00:00Z")

    # Duplicate timestamp detected.
    duplicated = pd.concat([df, df.iloc[[3]]], ignore_index=True)
    dup_report = validate_ohlcv_dataframe(duplicated, timeframe="1h")
    assert not dup_report.is_valid
    assert dup_report.duplicate_count == 1

    # Unsorted timestamps detected.
    unsorted = df.iloc[::-1].reset_index(drop=True)
    unsorted_report = validate_ohlcv_dataframe(unsorted, timeframe="1h")
    assert not unsorted_report.is_valid
    assert not unsorted_report.is_monotonic_increasing


def test_parquet_incremental_upsert_and_symbol_sanitization(tmp_path: Path) -> None:
    """Incremental upsert merges overlapping candles cleanly and writes to sanitized Windows-safe path."""
    assert sanitize_symbol("BTC/USDT:USDT") == "BTC_USDT_USDT"
    expected_path = ohlcv_parquet_path(tmp_path, "okx", "BTC/USDT:USDT", "1h")
    assert expected_path == tmp_path / "okx" / "BTC_USDT_USDT" / "1h.parquet"

    start = datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
    part1 = _make_closed_ohlcv(start, count=10, timeframe_minutes=60)
    # Overlap last 3 bars of part1 and add 5 newer bars.
    part2 = _make_closed_ohlcv(start + timedelta(hours=7), count=8, timeframe_minutes=60)

    path1, rep1 = upsert_ohlcv(part1, tmp_path, "okx", "BTC/USDT:USDT", "1h")
    assert path1.exists()
    assert rep1.is_valid
    assert rep1.row_count == 10

    path2, rep2 = upsert_ohlcv(part2, tmp_path, "okx", "BTC/USDT:USDT", "1h")
    assert path2 == path1
    assert rep2.is_valid
    assert rep2.row_count == 15
    assert rep2.duplicate_count == 0
    assert rep2.gaps == []

    reloaded = load_ohlcv(tmp_path, "okx", "BTC/USDT:USDT", "1h")
    assert len(reloaded) == 15
    assert reloaded["is_closed"].all()


class _FakeShortHistoryExchange:
    """Mock CCXT exchange with only 250 historical 1w bars (simulates younger perp listings)."""

    has: ClassVar[dict[str, bool]] = {"fetchFundingRateHistory": False}

    def __init__(self, bars: list[list[Any]]) -> None:
        self._bars = bars
        self.calls = 0

    async def load_markets(self) -> dict[str, Any]:
        return {}

    async def close(self) -> None:
        return None

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str = "1w",
        since: int | None = None,
        limit: int = 100,
    ) -> list[list[Any]]:
        self.calls += 1
        if since is None:
            return self._bars[-limit:]
        # Simulate OKX-like window behavior: return candles in [since, since + limit * tf_ms).
        tf_ms = timeframe_to_ms(timeframe)
        end = since + limit * tf_ms
        return [row for row in self._bars if since <= row[0] < end][:limit]


@pytest.mark.asyncio
async def test_backward_pagination_stops_cleanly_when_listing_shorter_than_target() -> None:
    """Requesting 1000 1w candles when exchange only has 250 must terminate cleanly without gaps."""
    tf_ms = timeframe_to_ms("1w")
    # 250 closed weekly bars + 1 currently open weekly bar
    start_ms = int(datetime(2021, 1, 4, 0, 0, tzinfo=UTC).timestamp() * 1000)
    total_bars = 251
    bars = [
        [start_ms + i * tf_ms, 100.0 + i, 110.0 + i, 90.0 + i, 105.0 + i, 1000.0]
        for i in range(total_bars)
    ]
    # Set now_utc inside the last bar so bar index 250 is open and bars 0..249 are closed.
    now_utc = datetime.fromtimestamp((start_ms + 250 * tf_ms + 3600_000) / 1000, tz=UTC)

    fake_exchange = _FakeShortHistoryExchange(bars)
    client = CCXTExchangeClient(
        exchange_id="okx",
        options=ExchangeOptions(ohlcv_batch_limit=100),
        exchange_instance=fake_exchange,
    )

    df = await client.fetch_ohlcv("SOL/USDT:USDT", "1w", limit=1_000, now_utc=now_utc)
    assert len(df) == 250
    assert df["is_closed"].all()
    assert fake_exchange.calls <= 10  # Stopped cleanly without looping

    report = validate_ohlcv_dataframe(df, timeframe="1w")
    assert report.is_valid
    assert report.gaps == []

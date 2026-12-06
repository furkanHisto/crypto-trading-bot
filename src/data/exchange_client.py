"""Exchange-agnostic async CCXT adapter for USDT perpetual futures market data."""

from __future__ import annotations

import asyncio
import itertools
import logging
import math
import os
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from datetime import datetime
from types import TracebackType
from typing import Any, Self, TypeVar

import ccxt.async_support as ccxt_async
import pandas as pd

from src.config import ExchangeOptions, timeframe_to_ms, timeframe_to_timedelta

logger = logging.getLogger(__name__)

T = TypeVar("T")

OHLCV_COLUMNS = [
    "timestamp",
    "close_time",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "is_closed",
]

FUNDING_COLUMNS = [
    "timestamp",
    "symbol",
    "funding_rate",
]

_RETRYABLE_EXCEPTIONS = (
    ccxt_async.RateLimitExceeded,
    ccxt_async.DDoSProtection,
    ccxt_async.NetworkError,
    ccxt_async.RequestTimeout,
    ccxt_async.ExchangeNotAvailable,
)


def empty_ohlcv_dataframe() -> pd.DataFrame:
    """Return an empty OHLCV DataFrame with canonical schema and UTC dtypes."""
    return pd.DataFrame(
        {
            "timestamp": pd.Series(dtype="datetime64[ns, UTC]"),
            "close_time": pd.Series(dtype="datetime64[ns, UTC]"),
            "open": pd.Series(dtype="float64"),
            "high": pd.Series(dtype="float64"),
            "low": pd.Series(dtype="float64"),
            "close": pd.Series(dtype="float64"),
            "volume": pd.Series(dtype="float64"),
            "is_closed": pd.Series(dtype="bool"),
        }
    )


def empty_funding_dataframe() -> pd.DataFrame:
    """Return an empty funding rate DataFrame with canonical schema and UTC dtypes."""
    return pd.DataFrame(
        {
            "timestamp": pd.Series(dtype="datetime64[ns, UTC]"),
            "symbol": pd.Series(dtype="string"),
            "funding_rate": pd.Series(dtype="float64"),
        }
    )


def _normalize_now_utc(now_utc: datetime | None) -> pd.Timestamp:
    """Return a UTC-aware pandas Timestamp for current reference time."""
    if now_utc is None:
        return pd.Timestamp.now(tz="UTC")
    if now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware (UTC).")
    return pd.Timestamp(now_utc).tz_convert("UTC")


def filter_closed_candles(
    df: pd.DataFrame,
    timeframe: str,
    now_utc: datetime | None = None,
) -> pd.DataFrame:
    """Strictly remove incomplete (open) candles based on UTC close_time <= now_utc.

    Every retained candle has:
      - UTC-aware ``timestamp`` (candle open time)
      - UTC-aware ``close_time`` (``timestamp + timeframe_delta``)
      - ``is_closed == True``
    """
    if df.empty:
        return empty_ohlcv_dataframe()

    required = {"timestamp", "open", "high", "low", "close", "volume"}
    missing = required.difference(df.columns)
    if missing:
        raise ValueError(f"OHLCV DataFrame missing required columns: {sorted(missing)}")

    now_ts = _normalize_now_utc(now_utc)
    tf_delta = timeframe_to_timedelta(timeframe)

    out = df.copy()
    if pd.api.types.is_numeric_dtype(out["timestamp"]):
        out["timestamp"] = pd.to_datetime(out["timestamp"], unit="ms", utc=True)
    else:
        ts = pd.to_datetime(out["timestamp"], utc=True)
        out["timestamp"] = ts

    out["close_time"] = out["timestamp"] + tf_delta
    out = out.loc[out["close_time"] <= now_ts].copy()

    if out.empty:
        return empty_ohlcv_dataframe()

    for col in ("open", "high", "low", "close", "volume"):
        out[col] = out[col].astype("float64")

    out["is_closed"] = True
    out = (
        out[OHLCV_COLUMNS]
        .drop_duplicates(subset=["timestamp"], keep="last")
        .sort_values("timestamp", ascending=True)
        .reset_index(drop=True)
    )
    return out


class ExchangeClient(ABC):
    """Abstract exchange-agnostic interface for USDT perpetual futures data."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    @abstractmethod
    async def close(self) -> None:
        """Release underlying network connections."""

    @abstractmethod
    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        since: int | None = None,
        limit: int = 1_000,
        now_utc: datetime | None = None,
        before_ts_ms: int | None = None,
    ) -> pd.DataFrame:
        """Fetch closed historical OHLCV candles with pagination."""

    @abstractmethod
    async def fetch_funding_rates(
        self,
        symbol: str,
        since: int | None = None,
        limit: int = 1_000,
        now_utc: datetime | None = None,
        before_ts_ms: int | None = None,
    ) -> pd.DataFrame:
        """Fetch historical funding rates with pagination."""

    async def fetch_open_candle_open_price(
        self,
        symbol: str,
        timeframe: str,
        expected_open_ts_ms: int,
    ) -> float | None:
        """Strictly read-only lookup for the scalar ``open`` price of a newly opened candle.

        Never writes or exposes incomplete candles for indicator calculation or Parquet storage.
        Returns ``None`` when unavailable so paper-execution callers can fall back explicitly.
        """
        return None


class CCXTExchangeClient(ExchangeClient):
    """Async CCXT implementation supporting any CCXT USDT perpetual futures venue."""

    def __init__(
        self,
        exchange_id: str,
        options: ExchangeOptions | None = None,
        exchange_instance: Any | None = None,
    ) -> None:
        self.exchange_id = exchange_id.strip().lower()
        self.options = options or ExchangeOptions()
        self._markets_loaded = False

        if exchange_instance is not None:
            self._exchange = exchange_instance
            return

        exchange_cls = getattr(ccxt_async, self.exchange_id, None)
        if exchange_cls is None:
            raise ValueError(f"Unknown CCXT exchange_id: '{self.exchange_id}'")

        ccxt_config: dict[str, Any] = {
            "enableRateLimit": self.options.enable_rate_limit,
            "timeout": self.options.request_timeout_ms,
            "options": {
                "defaultType": self.options.default_type,
            },
        }

        api_key = os.getenv("EXCHANGE_API_KEY", "").strip()
        api_secret = os.getenv("EXCHANGE_API_SECRET", "").strip()
        api_passphrase = os.getenv("EXCHANGE_API_PASSPHRASE", "").strip()
        if api_key and api_secret:
            ccxt_config["apiKey"] = api_key
            ccxt_config["secret"] = api_secret
            if api_passphrase:
                ccxt_config["password"] = api_passphrase

        self._exchange = exchange_cls(ccxt_config)

    async def close(self) -> None:
        if hasattr(self._exchange, "close"):
            await self._exchange.close()

    async def _call_with_retry(
        self,
        operation: str,
        fn: Callable[[], Awaitable[T]],
    ) -> T:
        """Execute an async CCXT call with exponential backoff on transient/rate-limit errors."""
        attempt = 0
        while True:
            try:
                return await fn()
            except _RETRYABLE_EXCEPTIONS as exc:
                attempt += 1
                if attempt > self.options.max_retries:
                    logger.error(
                        "[%s] %s failed after %d retries: %s",
                        self.exchange_id,
                        operation,
                        self.options.max_retries,
                        exc,
                    )
                    raise
                delay = self.options.retry_backoff_seconds * (2 ** (attempt - 1))
                logger.warning(
                    "[%s] Transient error during %s (attempt %d/%d): %s — retrying in %.2fs",
                    self.exchange_id,
                    operation,
                    attempt,
                    self.options.max_retries,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)

    async def _ensure_markets(self) -> None:
        if not self._markets_loaded and hasattr(self._exchange, "load_markets"):
            await self._call_with_retry("load_markets", self._exchange.load_markets)
            self._markets_loaded = True

    async def _fetch_ohlcv_page(
        self,
        symbol: str,
        timeframe: str,
        since: int | None,
        limit: int,
    ) -> list[list[Any]]:
        return await self._call_with_retry(
            f"fetch_ohlcv({symbol}, {timeframe}, since={since}, limit={limit})",
            lambda: self._exchange.fetch_ohlcv(symbol, timeframe=timeframe, since=since, limit=limit),
        )

    @staticmethod
    def _rows_to_ohlcv_df(rows_by_ts: dict[int, list[Any]]) -> pd.DataFrame:
        if not rows_by_ts:
            return empty_ohlcv_dataframe()
        ordered = [rows_by_ts[ts] for ts in sorted(rows_by_ts)]
        return pd.DataFrame(
            ordered,
            columns=["timestamp", "open", "high", "low", "close", "volume"],
        )

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        since: int | None = None,
        limit: int = 1_000,
        now_utc: datetime | None = None,
        before_ts_ms: int | None = None,
    ) -> pd.DataFrame:
        """Fetch closed OHLCV candles with pagination.

        - If ``since`` is provided: paginates forward from ``since`` up to ``now_utc``.
        - If ``since`` is None and ``before_ts_ms`` is provided: paginates backward starting
          strictly before ``before_ts_ms`` (resumable backfill without re-fetching newer bars).
        - If both are None: paginates backward from the latest available candle until
          at least ``limit`` closed candles are collected OR the exchange's oldest available
          historical candle is reached (stopping cleanly without an infinite loop).
        """
        if limit < 1:
            raise ValueError("limit must be >= 1.")
        if since is not None and before_ts_ms is not None:
            raise ValueError("Specify at most one of 'since' or 'before_ts_ms'.")

        await self._ensure_markets()
        tf_ms = timeframe_to_ms(timeframe)
        now_ts = _normalize_now_utc(now_utc)
        now_ms = int(now_ts.timestamp() * 1000)
        batch_limit = self.options.ohlcv_batch_limit

        if since is not None:
            return await self._fetch_ohlcv_forward(
                symbol=symbol,
                timeframe=timeframe,
                since=since,
                tf_ms=tf_ms,
                now_ts=now_ts,
                now_ms=now_ms,
                batch_limit=batch_limit,
            )

        return await self._fetch_ohlcv_backward(
            symbol=symbol,
            timeframe=timeframe,
            target_bars=limit,
            tf_ms=tf_ms,
            now_ts=now_ts,
            now_ms=now_ms,
            batch_limit=batch_limit,
            before_ts_ms=before_ts_ms,
        )

    async def _fetch_ohlcv_forward(
        self,
        symbol: str,
        timeframe: str,
        since: int,
        tf_ms: int,
        now_ts: pd.Timestamp,
        now_ms: int,
        batch_limit: int,
    ) -> pd.DataFrame:
        rows_by_ts: dict[int, list[Any]] = {}
        cursor = since
        max_pages = max(50, int((max(0, now_ms - since) // max(1, tf_ms * batch_limit)) + 20))

        for _ in range(max_pages):
            if cursor + tf_ms > now_ms:
                break
            batch = await self._fetch_ohlcv_page(symbol, timeframe, since=cursor, limit=batch_limit)
            if not batch:
                break

            batch_max_ts: int | None = None
            added = 0
            for row in batch:
                ts = int(row[0])
                if ts not in rows_by_ts:
                    added += 1
                rows_by_ts[ts] = row[:6]
                if batch_max_ts is None or ts > batch_max_ts:
                    batch_max_ts = ts

            if batch_max_ts is None or batch_max_ts < cursor or added == 0:
                break

            next_cursor = batch_max_ts + tf_ms
            if next_cursor <= cursor:
                break
            cursor = next_cursor

        raw_df = self._rows_to_ohlcv_df(rows_by_ts)
        return filter_closed_candles(raw_df, timeframe=timeframe, now_utc=now_ts.to_pydatetime())

    async def _fetch_ohlcv_backward(
        self,
        symbol: str,
        timeframe: str,
        target_bars: int,
        tf_ms: int,
        now_ts: pd.Timestamp,
        now_ms: int,
        batch_limit: int,
        before_ts_ms: int | None = None,
    ) -> pd.DataFrame:
        rows_by_ts: dict[int, list[Any]] = {}
        closed_count = 0

        if before_ts_ms is None:
            # Step 1: Fetch the newest available page (since=None works across all CCXT venues).
            latest_batch = await self._fetch_ohlcv_page(
                symbol, timeframe, since=None, limit=batch_limit
            )
            if not latest_batch:
                return empty_ohlcv_dataframe()

            for row in latest_batch:
                ts = int(row[0])
                rows_by_ts[ts] = row[:6]

            oldest_ts = min(rows_by_ts)
            closed_count = sum(1 for ts in rows_by_ts if ts + tf_ms <= now_ms)
            observed_page = max(1, len(latest_batch))
        else:
            # Resumable backward backfill anchored immediately at `before_ts_ms`.
            oldest_ts = int(before_ts_ms)
            observed_page = max(2, batch_limit)

        # Safety ceiling to guarantee termination even under unexpected exchange responses.
        max_pages = max(25, (target_bars // max(1, min(batch_limit, observed_page) // 2)) + 30)
        prev_window_since: int | None = None

        for page_num in range(1, max_pages + 1):
            if closed_count >= target_bars:
                break
            if oldest_ts <= 0:
                break

            step_bars = max(1, min(batch_limit, observed_page) - 1)
            next_since = oldest_ts - step_bars * tf_ms
            if next_since <= 0:
                # Clamp once to 0 if we haven't already queried epoch 0; stop if already tried.
                if prev_window_since == 0:
                    break
                next_since = 0

            # Hard stop invariant (c): next_since must strictly decrease across iterations.
            if next_since >= oldest_ts or (
                prev_window_since is not None and next_since >= prev_window_since
            ):
                break
            prev_window_since = next_since

            batch = await self._fetch_ohlcv_page(
                symbol, timeframe, since=next_since, limit=batch_limit
            )
            # Hard stop invariant (a): empty batch -> oldest available history reached.
            if not batch:
                logger.info(
                    "[%s] %s %s reached oldest available exchange candle at %s (%d closed bars).",
                    self.exchange_id,
                    symbol,
                    timeframe,
                    pd.Timestamp(oldest_ts, unit="ms", tz="UTC").isoformat(),
                    closed_count,
                )
                break

            batch_timestamps = [int(row[0]) for row in batch]
            batch_oldest_ts = min(batch_timestamps)

            # Hard stop invariant (b): oldest timestamp in batch must strictly decrease.
            if batch_oldest_ts >= oldest_ts:
                logger.info(
                    "[%s] %s %s returned no older candles before %s (%d closed bars).",
                    self.exchange_id,
                    symbol,
                    timeframe,
                    pd.Timestamp(oldest_ts, unit="ms", tz="UTC").isoformat(),
                    closed_count,
                )
                break

            older_timestamps = [ts for ts in batch_timestamps if ts < oldest_ts]
            for row in batch:
                ts = int(row[0])
                if before_ts_ms is None or ts <= before_ts_ms:
                    rows_by_ts[ts] = row[:6]

            batch_max_older = max(older_timestamps)

            # If the exchange historical endpoint returned a smaller page than `step_bars`,
            # bridge any intermediate gap up to `oldest_ts` before walking further back.
            if batch_max_older + tf_ms < oldest_ts:
                observed_page = min(observed_page, max(2, len(batch)))
                bridge_cursor = batch_max_older + tf_ms
                bridge_guard = 0
                while bridge_cursor < oldest_ts and bridge_guard < 20:
                    bridge_guard += 1
                    bridge_batch = await self._fetch_ohlcv_page(
                        symbol, timeframe, since=bridge_cursor, limit=batch_limit
                    )
                    if not bridge_batch:
                        break
                    bridge_ts_list = [int(r[0]) for r in bridge_batch]
                    for r in bridge_batch:
                        rts = int(r[0])
                        if before_ts_ms is None or rts <= before_ts_ms:
                            rows_by_ts[rts] = r[:6]
                    bridge_max = max(bridge_ts_list)
                    if bridge_max < bridge_cursor:
                        break
                    bridge_cursor = bridge_max + tf_ms

            oldest_ts = batch_oldest_ts
            closed_count = sum(1 for ts in rows_by_ts if ts + tf_ms <= now_ms)
            if page_num % 25 == 0:
                logger.info(
                    "[%s] %s %s backward progress: %d/%d closed bars (oldest=%s, page=%d)",
                    self.exchange_id,
                    symbol,
                    timeframe,
                    closed_count,
                    target_bars,
                    pd.Timestamp(oldest_ts, unit="ms", tz="UTC").strftime("%Y-%m-%d %H:%M UTC"),
                    page_num,
                )
            if next_since == 0:
                break

        raw_df = self._rows_to_ohlcv_df(rows_by_ts)
        return filter_closed_candles(raw_df, timeframe=timeframe, now_utc=now_ts.to_pydatetime())

    async def fetch_open_candle_open_price(
        self,
        symbol: str,
        timeframe: str,
        expected_open_ts_ms: int,
    ) -> float | None:
        """Read-only lookup for the scalar ``open`` of the bar at ``expected_open_ts_ms``.

        Queries the public OHLCV endpoint only and returns the matching bar's ``open`` float
        (never ``high``/``low``/``close``/``volume`` and never persists unclosed bars to disk).
        """
        await self._ensure_markets()
        target_ms = int(expected_open_ts_ms)
        latest = await self._fetch_ohlcv_page(symbol, timeframe, since=None, limit=3)
        for row in latest or []:
            if len(row) >= 2 and int(row[0]) == target_ms:
                val = float(row[1])
                if math.isfinite(val) and val > 0.0:
                    return val

        fallback = await self._fetch_ohlcv_page(symbol, timeframe, since=target_ms, limit=2)
        for row in fallback or []:
            if len(row) >= 2 and int(row[0]) == target_ms:
                val = float(row[1])
                if math.isfinite(val) and val > 0.0:
                    return val
        return None

    async def fetch_funding_rates(
        self,
        symbol: str,
        since: int | None = None,
        limit: int = 1_000,
        now_utc: datetime | None = None,
        before_ts_ms: int | None = None,
    ) -> pd.DataFrame:
        """Fetch historical funding rates with pagination and graceful termination.

        - If ``since`` is set: paginates forward from ``since`` up to ``now_utc``.
        - If ``before_ts_ms`` is set: paginates backward strictly before ``before_ts_ms``.
        - Otherwise: fetches newest page first, then walks strictly backward using pure
          ``until`` pagination (mapping cleanly to OKX v5 ``after`` without conflicting
          ``before`` constraints), falling back to windowed ``since``+``until`` if a venue
          ignores ``until`` alone.
        """
        if limit < 1:
            raise ValueError("limit must be >= 1.")
        if since is not None and before_ts_ms is not None:
            raise ValueError("Specify at most one of 'since' or 'before_ts_ms'.")

        await self._ensure_markets()
        if not self._exchange.has.get("fetchFundingRateHistory", False):
            logger.warning(
                "[%s] Exchange does not advertise fetchFundingRateHistory; skipping %s.",
                self.exchange_id,
                symbol,
            )
            return empty_funding_dataframe()

        now_ts = _normalize_now_utc(now_utc)
        now_ms = int(now_ts.timestamp() * 1000)
        batch_limit = min(self.options.funding_batch_limit, limit)
        records_by_ts: dict[int, dict[str, Any]] = {}

        if since is not None:
            cursor = since
            max_pages = max(20, (limit // max(1, batch_limit)) + 15)
            for _ in range(max_pages):
                if cursor > now_ms or len(records_by_ts) >= limit:
                    break
                batch = await self._call_with_retry(
                    f"fetch_funding_rate_history({symbol}, since={cursor}, limit={batch_limit})",
                    lambda c=cursor: self._exchange.fetch_funding_rate_history(
                        symbol, since=c, limit=batch_limit
                    ),
                )
                if not batch:
                    break
                valid_ts: list[int] = []
                added = 0
                for item in batch:
                    ts = item.get("timestamp")
                    rate = item.get("fundingRate")
                    if ts is None or rate is None:
                        continue
                    ts_int = int(ts)
                    if ts_int > now_ms:
                        continue
                    if ts_int not in records_by_ts:
                        added += 1
                    records_by_ts[ts_int] = {
                        "timestamp": ts_int,
                        "symbol": symbol,
                        "funding_rate": float(rate),
                    }
                    valid_ts.append(ts_int)
                if not valid_ts or added == 0:
                    break
                next_cursor = max(valid_ts) + 1
                if next_cursor <= cursor:
                    break
                cursor = next_cursor
        else:
            oldest_ts: int | None = None
            interval_ms = 8 * 3_600 * 1_000

            if before_ts_ms is None:
                first_batch = await self._call_with_retry(
                    f"fetch_funding_rate_history({symbol}, since=None, limit={batch_limit})",
                    lambda: self._exchange.fetch_funding_rate_history(symbol, limit=batch_limit),
                )
                for item in first_batch or []:
                    ts = item.get("timestamp")
                    rate = item.get("fundingRate")
                    if ts is None or rate is None:
                        continue
                    ts_int = int(ts)
                    if ts_int <= now_ms:
                        records_by_ts[ts_int] = {
                            "timestamp": ts_int,
                            "symbol": symbol,
                            "funding_rate": float(rate),
                        }
                if records_by_ts:
                    oldest_ts = min(records_by_ts)
                    sorted_ts = sorted(records_by_ts)
                    if len(sorted_ts) >= 2:
                        diffs = [b - a for a, b in itertools.pairwise(sorted_ts) if b > a]
                        valid_diffs = [d for d in diffs if d >= 3_540_000]
                        if valid_diffs:
                            # Use min observed >=1h step so dynamic 4h/1h regimes never skip rows.
                            interval_ms = max(
                                3_600_000,
                                min(8 * 3_600_000, int(min(valid_diffs))),
                            )
            else:
                oldest_ts = int(before_ts_ms)

            if oldest_ts is not None:
                max_pages = max(20, (limit // max(1, batch_limit)) + 20)
                use_until_only = True
                prev_window_since: int | None = None

                for page_num in range(1, max_pages + 1):
                    if len(records_by_ts) >= limit or oldest_ts <= 0:
                        break

                    until_cursor = oldest_ts - 1
                    batch: list[dict[str, Any]] | None = None

                    if use_until_only:
                        batch = await self._call_with_retry(
                            f"fetch_funding_rate_history({symbol}, until={until_cursor})",
                            lambda uc=until_cursor: self._exchange.fetch_funding_rate_history(
                                symbol,
                                since=None,
                                limit=batch_limit,
                                params={"until": uc},
                            ),
                        )
                        valid_check = [
                            int(item["timestamp"])
                            for item in (batch or [])
                            if item.get("timestamp") is not None
                            and item.get("fundingRate") is not None
                        ]
                        # If the venue returned records but none older than oldest_ts, retry once
                        # with explicit windowed `since` + `until` for venues ignoring bare `until`.
                        if valid_check and min(valid_check) >= oldest_ts:
                            use_until_only = False
                            batch = None

                    if not use_until_only:
                        step_records = max(1, batch_limit - 1)
                        next_since = oldest_ts - step_records * interval_ms
                        if next_since <= 0:
                            if prev_window_since == 0:
                                break
                            next_since = 0
                        if next_since >= oldest_ts or (
                            prev_window_since is not None and next_since >= prev_window_since
                        ):
                            break
                        prev_window_since = next_since
                        batch = await self._call_with_retry(
                            f"fetch_funding_rate_history({symbol}, since={next_since}, until={until_cursor})",
                            lambda ws=next_since, uc=until_cursor: (
                                self._exchange.fetch_funding_rate_history(
                                    symbol,
                                    since=ws,
                                    limit=batch_limit,
                                    params={"until": uc},
                                )
                            ),
                        )

                    if not batch:
                        logger.info(
                            "[%s] %s funding history reached oldest available record at %s (%d rows).",
                            self.exchange_id,
                            symbol,
                            pd.Timestamp(oldest_ts, unit="ms", tz="UTC").isoformat(),
                            len(records_by_ts),
                        )
                        break

                    older_ts: list[int] = []
                    for item in batch:
                        ts = item.get("timestamp")
                        rate = item.get("fundingRate")
                        if ts is None or rate is None:
                            continue
                        ts_int = int(ts)
                        if ts_int < oldest_ts and ts_int <= now_ms:
                            records_by_ts[ts_int] = {
                                "timestamp": ts_int,
                                "symbol": symbol,
                                "funding_rate": float(rate),
                            }
                            older_ts.append(ts_int)

                    if not older_ts:
                        logger.info(
                            "[%s] %s funding history returned no older records before %s (%d rows).",
                            self.exchange_id,
                            symbol,
                            pd.Timestamp(oldest_ts, unit="ms", tz="UTC").isoformat(),
                            len(records_by_ts),
                        )
                        break

                    oldest_ts = min(older_ts)
                    if len(older_ts) >= 2:
                        sorted_older = sorted(set(older_ts))
                        page_diffs = [
                            b - a
                            for a, b in itertools.pairwise(sorted_older)
                            if (b - a) >= 3_540_000
                        ]
                        if page_diffs:
                            interval_ms = max(
                                3_600_000,
                                min(8 * 3_600_000, int(min(page_diffs))),
                            )
                    if page_num % 10 == 0:
                        logger.info(
                            "[%s] %s funding backward progress: %d/%d rows (oldest=%s)",
                            self.exchange_id,
                            symbol,
                            len(records_by_ts),
                            limit,
                            pd.Timestamp(oldest_ts, unit="ms", tz="UTC").strftime("%Y-%m-%d %H:%M UTC"),
                        )
                    if not use_until_only and prev_window_since == 0:
                        break

        if not records_by_ts:
            return empty_funding_dataframe()

        ordered = [records_by_ts[ts] for ts in sorted(records_by_ts)]
        df = pd.DataFrame(ordered)
        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
        df["symbol"] = df["symbol"].astype("string")
        df["funding_rate"] = df["funding_rate"].astype("float64")
        return df[FUNDING_COLUMNS].sort_values("timestamp").reset_index(drop=True)

"""CLI script to download and validate historical OHLCV candles and funding rates.

Usage:
    python scripts/fetch_history.py
    python scripts/fetch_history.py --config config/settings.yaml --bars 1000
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from dataclasses import dataclass
from pathlib import Path

# Allow running directly as `python scripts/fetch_history.py` without installing package first.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.config import Settings, load_settings, timeframe_to_ms
from src.data.exchange_client import CCXTExchangeClient
from src.data.storage import (
    ValidationReport,
    load_funding_rates,
    load_ohlcv,
    upsert_funding_rates,
    upsert_ohlcv,
)

logger = logging.getLogger("fetch_history")


@dataclass
class OHLCVFetchResult:
    symbol: str
    timeframe: str
    path: Path | None
    report: ValidationReport | None
    target_bars: int
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.report is not None and self.report.is_valid


@dataclass
class FundingFetchResult:
    symbol: str
    path: Path | None
    record_count: int
    first_timestamp: str | None = None
    last_timestamp: str | None = None
    error: str | None = None


async def fetch_all_history(
    settings: Settings,
    symbols: list[str] | None = None,
    timeframes: list[str] | None = None,
    target_bars: int | None = None,
    fetch_funding: bool = True,
    incremental: bool = False,
) -> tuple[list[OHLCVFetchResult], list[FundingFetchResult]]:
    """Download historical OHLCV + funding rates for configured markets and persist to Parquet."""
    active_symbols = symbols or settings.symbols
    active_timeframes = timeframes or settings.timeframes
    bars = target_bars if target_bars is not None else settings.warmup_bars

    ohlcv_results: list[OHLCVFetchResult] = []
    funding_results: list[FundingFetchResult] = []

    async with CCXTExchangeClient(
        exchange_id=settings.exchange_id,
        options=settings.exchange_options,
    ) as client:
        for symbol in active_symbols:
            for timeframe in active_timeframes:
                logger.info(
                    "Fetching %s %s from %s (target=%d closed bars)...",
                    symbol,
                    timeframe,
                    settings.exchange_id,
                    bars,
                )
                try:
                    since_ms: int | None = None
                    if incremental:
                        existing = load_ohlcv(
                            settings.data_dir, settings.exchange_id, symbol, timeframe
                        )
                        if len(existing) >= bars:
                            last_ts_ms = int(existing["timestamp"].iloc[-1].timestamp() * 1000)
                            since_ms = last_ts_ms + timeframe_to_ms(timeframe)

                    df = await client.fetch_ohlcv(
                        symbol=symbol,
                        timeframe=timeframe,
                        since=since_ms,
                        limit=bars,
                    )
                    path, report = upsert_ohlcv(
                        df,
                        data_dir=settings.data_dir,
                        exchange_id=settings.exchange_id,
                        symbol=symbol,
                        timeframe=timeframe,
                    )
                    ohlcv_results.append(
                        OHLCVFetchResult(
                            symbol=symbol,
                            timeframe=timeframe,
                            path=path,
                            report=report,
                            target_bars=bars,
                        )
                    )
                except Exception as exc:
                    logger.exception("Failed fetching %s %s", symbol, timeframe)
                    ohlcv_results.append(
                        OHLCVFetchResult(
                            symbol=symbol,
                            timeframe=timeframe,
                            path=None,
                            report=None,
                            target_bars=bars,
                            error=str(exc),
                        )
                    )

            if fetch_funding:
                logger.info("Fetching funding rate history for %s...", symbol)
                try:
                    since_funding: int | None = None
                    if incremental:
                        existing_funding = load_funding_rates(
                            settings.data_dir, settings.exchange_id, symbol
                        )
                        if not existing_funding.empty:
                            since_funding = (
                                int(existing_funding["timestamp"].iloc[-1].timestamp() * 1000) + 1
                            )

                    funding_df = await client.fetch_funding_rates(
                        symbol=symbol,
                        since=since_funding,
                        limit=settings.exchange_options.funding_max_records,
                    )
                    path, count = upsert_funding_rates(
                        funding_df,
                        data_dir=settings.data_dir,
                        exchange_id=settings.exchange_id,
                        symbol=symbol,
                    )
                    stored_funding = load_funding_rates(
                        settings.data_dir, settings.exchange_id, symbol
                    )
                    first_ts = (
                        stored_funding["timestamp"].iloc[0].strftime("%Y-%m-%d %H:%M UTC")
                        if not stored_funding.empty
                        else None
                    )
                    last_ts = (
                        stored_funding["timestamp"].iloc[-1].strftime("%Y-%m-%d %H:%M UTC")
                        if not stored_funding.empty
                        else None
                    )
                    funding_results.append(
                        FundingFetchResult(
                            symbol=symbol,
                            path=path,
                            record_count=count,
                            first_timestamp=first_ts,
                            last_timestamp=last_ts,
                        )
                    )
                except Exception as exc:
                    logger.exception("Failed fetching funding rates for %s", symbol)
                    funding_results.append(
                        FundingFetchResult(
                            symbol=symbol,
                            path=None,
                            record_count=0,
                            error=str(exc),
                        )
                    )

    return ohlcv_results, funding_results


def _print_summary(
    exchange_id: str,
    ohlcv_results: list[OHLCVFetchResult],
    funding_results: list[FundingFetchResult],
) -> None:
    print(f"\n=== Historical OHLCV Summary ({exchange_id.upper()}) ===")
    header = (
        f"{'Symbol':<15} {'TF':<5} {'Bars':>6} {'First UTC':<21} {'Last UTC':<21} "
        f"{'Gaps':>5} {'Dups':>5}  Status"
    )
    print(header)
    print("-" * len(header))

    for res in ohlcv_results:
        if res.error is not None or res.report is None:
            print(
                f"{res.symbol:<15} {res.timeframe:<5} {'0':>6} {'-':<21} {'-':<21} "
                f"{'-':>5} {'-':>5}  ERROR: {res.error}"
            )
            continue

        rep = res.report
        first_str = (
            rep.first_timestamp.strftime("%Y-%m-%d %H:%M UTC") if rep.first_timestamp is not None else "-"
        )
        last_str = (
            rep.last_timestamp.strftime("%Y-%m-%d %H:%M UTC") if rep.last_timestamp is not None else "-"
        )
        if rep.is_valid:
            if rep.row_count < res.target_bars:
                status = f"OK (max exchange history < {res.target_bars})"
            else:
                status = "OK"
        else:
            status = "INVALID: " + "; ".join(rep.errors)

        print(
            f"{res.symbol:<15} {res.timeframe:<5} {rep.row_count:>6} {first_str:<21} "
            f"{last_str:<21} {len(rep.gaps):>5} {rep.duplicate_count:>5}  {status}"
        )

    if funding_results:
        print(f"\n=== Funding Rate History Summary ({exchange_id.upper()}) ===")
        f_header = f"{'Symbol':<15} {'Rows':>6} {'First UTC':<21} {'Last UTC':<21}  Status"
        print(f_header)
        print("-" * len(f_header))
        for fres in funding_results:
            if fres.error:
                print(f"{fres.symbol:<15} {'0':>6} {'-':<21} {'-':<21}  ERROR: {fres.error}")
            else:
                print(
                    f"{fres.symbol:<15} {fres.record_count:>6} "
                    f"{(fres.first_timestamp or '-'):<21} {(fres.last_timestamp or '-'):<21}  OK"
                )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch historical closed OHLCV candles and funding rates into Parquet."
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
        help="Optional override list of symbols (e.g. BTC/USDT:USDT ETH/USDT:USDT).",
    )
    parser.add_argument(
        "--timeframes",
        nargs="+",
        default=None,
        help="Optional override list of timeframes (e.g. 5m 15m 1h 4h 1d 1w).",
    )
    parser.add_argument(
        "--bars",
        type=int,
        default=None,
        help="Target closed candles per timeframe (default: warmup_bars from config).",
    )
    parser.add_argument(
        "--no-funding",
        action="store_true",
        help="Skip downloading historical funding rates.",
    )
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="Fetch only new candles since the last stored timestamp when history already exists.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    )

    settings = load_settings(args.config)
    ohlcv_results, funding_results = asyncio.run(
        fetch_all_history(
            settings=settings,
            symbols=args.symbols,
            timeframes=args.timeframes,
            target_bars=args.bars,
            fetch_funding=not args.no_funding,
            incremental=args.incremental,
        )
    )

    _print_summary(settings.exchange_id, ohlcv_results, funding_results)

    has_ohlcv_failure = any(not r.ok for r in ohlcv_results)
    has_funding_failure = any(f.error is not None for f in funding_results)
    return 1 if (has_ohlcv_failure or has_funding_failure) else 0


if __name__ == "__main__":
    raise SystemExit(main())

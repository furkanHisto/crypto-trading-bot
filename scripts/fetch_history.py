"""CLI script to download and validate historical OHLCV candles and funding rates.

Usage:
    python scripts/fetch_history.py
    python scripts/fetch_history.py --extended --incremental
    python scripts/fetch_history.py --research-basket --incremental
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
    FundingValidationReport,
    ValidationReport,
    load_funding_rates,
    load_ohlcv,
    upsert_funding_rates,
    upsert_ohlcv,
    validate_funding_dataframe,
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
    report: FundingValidationReport | None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.report is not None and self.report.is_valid


async def fetch_all_history(
    settings: Settings,
    symbols: list[str] | None = None,
    timeframes: list[str] | None = None,
    target_bars: int | None = None,
    extended: bool = False,
    fetch_funding: bool = True,
    incremental: bool = False,
    use_research_basket: bool = False,
) -> tuple[list[OHLCVFetchResult], list[FundingFetchResult]]:
    """Download historical OHLCV + funding rates for configured markets and persist to Parquet.

    When ``incremental=True`` and local Parquet already exists, performs a bi-directional
    resumable sync:
      1. Forward catch-up from the newest stored timestamp to ``now_utc``.
      2. Backward backfill strictly before the oldest stored timestamp if ``len < target_bars``.

    When ``use_research_basket=True``, defaults ``symbols``, ``timeframes``, and per-timeframe
    bar targets to ``settings.research_basket`` (Track 1A multi-asset universe).
    """
    if use_research_basket:
        active_symbols = symbols or settings.research_basket.symbols
        active_timeframes = timeframes or settings.research_basket.timeframes
    else:
        active_symbols = symbols or settings.symbols
        active_timeframes = timeframes or settings.timeframes

    ohlcv_results: list[OHLCVFetchResult] = []
    funding_results: list[FundingFetchResult] = []

    async with CCXTExchangeClient(
        exchange_id=settings.exchange_id,
        options=settings.exchange_options,
    ) as client:
        for symbol in active_symbols:
            for timeframe in active_timeframes:
                if target_bars is not None:
                    bars = target_bars
                elif use_research_basket:
                    bars = settings.research_basket.target_bars_for_timeframe(
                        timeframe, fallback=settings.warmup_bars
                    )
                else:
                    bars = settings.target_bars_for_timeframe(timeframe, extended=extended)
                logger.info(
                    "Fetching %s %s from %s (target=%d closed bars, incremental=%s)...",
                    symbol,
                    timeframe,
                    settings.exchange_id,
                    bars,
                    incremental,
                )
                try:
                    existing = (
                        load_ohlcv(settings.data_dir, settings.exchange_id, symbol, timeframe)
                        if incremental
                        else None
                    )
                    if existing is not None and not existing.empty:
                        # 1. Forward catch-up for any newer closed candles.
                        last_ts_ms = int(existing["timestamp"].iloc[-1].timestamp() * 1000)
                        since_ms = last_ts_ms + timeframe_to_ms(timeframe)
                        fwd_df = await client.fetch_ohlcv(
                            symbol=symbol,
                            timeframe=timeframe,
                            since=since_ms,
                            limit=bars,
                        )
                        path, report = upsert_ohlcv(
                            fwd_df,
                            data_dir=settings.data_dir,
                            exchange_id=settings.exchange_id,
                            symbol=symbol,
                            timeframe=timeframe,
                        )

                        # 2. Backward backfill if still shorter than target_bars.
                        if report.row_count < bars:
                            merged = load_ohlcv(
                                settings.data_dir, settings.exchange_id, symbol, timeframe
                            )
                            first_ts_ms = int(merged["timestamp"].iloc[0].timestamp() * 1000)
                            needed = (bars - len(merged)) + 2
                            logger.info(
                                "Backfilling %s %s backward before %s (have=%d, target=%d, need=%d)...",
                                symbol,
                                timeframe,
                                merged["timestamp"].iloc[0].strftime("%Y-%m-%d %H:%M UTC"),
                                len(merged),
                                bars,
                                needed,
                            )
                            bwd_df = await client.fetch_ohlcv(
                                symbol=symbol,
                                timeframe=timeframe,
                                limit=needed,
                                before_ts_ms=first_ts_ms,
                            )
                            if not bwd_df.empty:
                                path, report = upsert_ohlcv(
                                    bwd_df,
                                    data_dir=settings.data_dir,
                                    exchange_id=settings.exchange_id,
                                    symbol=symbol,
                                    timeframe=timeframe,
                                )
                    else:
                        df = await client.fetch_ohlcv(
                            symbol=symbol,
                            timeframe=timeframe,
                            since=None,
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
                funding_limit = settings.exchange_options.funding_max_records
                logger.info(
                    "Fetching funding rate history for %s (max_records=%d, incremental=%s)...",
                    symbol,
                    funding_limit,
                    incremental,
                )
                try:
                    existing_funding = (
                        load_funding_rates(settings.data_dir, settings.exchange_id, symbol)
                        if incremental
                        else None
                    )
                    if existing_funding is not None and not existing_funding.empty:
                        # 1. Forward catch-up.
                        last_f_ms = int(existing_funding["timestamp"].iloc[-1].timestamp() * 1000)
                        fwd_f = await client.fetch_funding_rates(
                            symbol=symbol,
                            since=last_f_ms + 1,
                            limit=funding_limit,
                        )
                        path, count = upsert_funding_rates(
                            fwd_f,
                            data_dir=settings.data_dir,
                            exchange_id=settings.exchange_id,
                            symbol=symbol,
                        )
                        # 2. Backward backfill for deeper historical funding rates.
                        if count < funding_limit:
                            merged_f = load_funding_rates(
                                settings.data_dir, settings.exchange_id, symbol
                            )
                            first_f_ms = int(merged_f["timestamp"].iloc[0].timestamp() * 1000)
                            needed_f = funding_limit - len(merged_f)
                            bwd_f = await client.fetch_funding_rates(
                                symbol=symbol,
                                limit=needed_f,
                                before_ts_ms=first_f_ms,
                            )
                            if not bwd_f.empty:
                                path, _ = upsert_funding_rates(
                                    bwd_f,
                                    data_dir=settings.data_dir,
                                    exchange_id=settings.exchange_id,
                                    symbol=symbol,
                                )
                    else:
                        funding_df = await client.fetch_funding_rates(
                            symbol=symbol,
                            since=None,
                            limit=funding_limit,
                        )
                        path, _ = upsert_funding_rates(
                            funding_df,
                            data_dir=settings.data_dir,
                            exchange_id=settings.exchange_id,
                            symbol=symbol,
                        )

                    stored_funding = load_funding_rates(
                        settings.data_dir, settings.exchange_id, symbol
                    )
                    f_report = validate_funding_dataframe(stored_funding)
                    funding_results.append(
                        FundingFetchResult(symbol=symbol, path=path, report=f_report)
                    )
                except Exception as exc:
                    logger.exception("Failed fetching funding rates for %s", symbol)
                    funding_results.append(
                        FundingFetchResult(
                            symbol=symbol,
                            path=None,
                            report=None,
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
        f"{'Symbol':<15} {'TF':<5} {'Bars':>7} {'First UTC':<21} {'Last UTC':<21} "
        f"{'Gaps':>5} {'Dups':>5}  Status"
    )
    print(header)
    print("-" * len(header))

    for res in ohlcv_results:
        if res.error is not None or res.report is None:
            print(
                f"{res.symbol:<15} {res.timeframe:<5} {'0':>7} {'-':<21} {'-':<21} "
                f"{'-':>5} {'-':>5}  ERROR: {res.error}"
            )
            continue

        rep = res.report
        first_str = (
            rep.first_timestamp.strftime("%Y-%m-%d %H:%M UTC")
            if rep.first_timestamp is not None
            else "-"
        )
        last_str = (
            rep.last_timestamp.strftime("%Y-%m-%d %H:%M UTC")
            if rep.last_timestamp is not None
            else "-"
        )
        if rep.is_valid:
            if rep.row_count < res.target_bars:
                status = f"OK (max exchange history < {res.target_bars})"
            else:
                status = "OK"
        else:
            status = "INVALID: " + "; ".join(rep.errors)

        print(
            f"{res.symbol:<15} {res.timeframe:<5} {rep.row_count:>7} {first_str:<21} "
            f"{last_str:<21} {len(rep.gaps):>5} {rep.duplicate_count:>5}  {status}"
        )

    if funding_results:
        print(f"\n=== Funding Rate History Summary ({exchange_id.upper()}) ===")
        f_header = (
            f"{'Symbol':<15} {'Rows':>7} {'First UTC':<21} {'Last UTC':<21} "
            f"{'Gaps':>5} {'Dups':>5}  Status"
        )
        print(f_header)
        print("-" * len(f_header))
        for fres in funding_results:
            if fres.error or fres.report is None:
                print(
                    f"{fres.symbol:<15} {'0':>7} {'-':<21} {'-':<21} "
                    f"{'-':>5} {'-':>5}  ERROR: {fres.error}"
                )
            else:
                frep = fres.report
                first_str = (
                    frep.first_timestamp.strftime("%Y-%m-%d %H:%M UTC")
                    if frep.first_timestamp is not None
                    else "-"
                )
                last_str = (
                    frep.last_timestamp.strftime("%Y-%m-%d %H:%M UTC")
                    if frep.last_timestamp is not None
                    else "-"
                )
                status = "OK" if frep.is_valid else "INVALID: " + "; ".join(frep.errors)
                print(
                    f"{fres.symbol:<15} {frep.row_count:>7} {first_str:<21} "
                    f"{last_str:<21} {len(frep.gaps):>5} {frep.duplicate_count:>5}  {status}"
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
        help="Explicit target closed candles per timeframe (overrides warmup/extended config).",
    )
    parser.add_argument(
        "--extended",
        action="store_true",
        help="Use per-timeframe extended targets from history_target_bars in config.",
    )
    parser.add_argument(
        "--research-basket",
        action="store_true",
        help="Use Track 1A research_basket symbols, timeframes, and history_target_bars from config.",
    )
    parser.add_argument(
        "--no-funding",
        action="store_true",
        help="Skip downloading historical funding rates.",
    )
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="Bi-directional incremental sync (forward catch-up + backward backfill if shorter than target).",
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
            extended=args.extended,
            fetch_funding=not args.no_funding,
            incremental=args.incremental,
            use_research_basket=args.research_basket,
        )
    )

    _print_summary(settings.exchange_id, ohlcv_results, funding_results)

    has_ohlcv_failure = any(not r.ok for r in ohlcv_results)
    has_funding_failure = any(not f.ok for f in funding_results)
    return 1 if (has_ohlcv_failure or has_funding_failure) else 0


if __name__ == "__main__":
    raise SystemExit(main())

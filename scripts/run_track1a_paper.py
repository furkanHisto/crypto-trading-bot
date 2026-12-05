"""CLI runner for Track 1A (``trend_breakout_v1``) autonomous paper trading & Telegram alerts.

Strictly paper/signal-only (NO live order execution).

Usage:
    python scripts/run_track1a_paper.py --offline --dry-run
    python scripts/run_track1a_paper.py --dry-run
    python scripts/run_track1a_paper.py --status
    python scripts/run_track1a_paper.py --offline --dry-run --as-of 2026-12-05T00:00:00Z
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

# Allow running directly as `python scripts/run_track1a_paper.py`.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.config import load_settings
from src.paper.track1a_runner import format_portfolio_status, run_track1a_cycle
from src.state.db import StateDB


def _parse_as_of_utc(raw: str) -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        raise argparse.ArgumentTypeError(
            f"--as-of timestamp must include timezone (e.g. '2026-12-05T00:00:00Z'); got '{raw}'."
        )
    return dt.astimezone(UTC)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Track 1A (trend_breakout_v1) 1d closed-candle paper-trading runner & Telegram alerts "
            "(read-only exchange access; ZERO live order execution)."
        )
    )
    parser.add_argument(
        "--config",
        default="config/settings.yaml",
        help="Path to YAML configuration file (default: config/settings.yaml).",
    )
    parser.add_argument(
        "--env-file",
        default=".env",
        help=(
            "Optional .env path loaded with override=False so existing OS environment variables "
            "always take precedence (default: .env)."
        ),
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Optional override path for SQLite state DB (default: paper_trading.db_path).",
    )
    parser.add_argument(
        "--as-of",
        default=None,
        type=_parse_as_of_utc,
        help="Optional timezone-aware ISO-8601 UTC cutoff timestamp (default: now UTC).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Update local SQLite paper state and print alerts to console without Telegram HTTP.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Use local Parquet files only (zero live exchange API calls).",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Print current SQLite portfolio summary for trend_breakout_v1 and exit.",
    )
    parser.add_argument(
        "--recent-trades",
        type=int,
        default=10,
        help="Number of recent closed trades to show with --status (default: 10).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable DEBUG logging.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    env_path = Path(args.env_file) if args.env_file else None
    settings = load_settings(config_path=args.config, env_path=env_path)
    db_path = Path(args.db) if args.db is not None else settings.paper_trading.db_path

    if args.status:
        if not db_path.exists():
            print(
                f"No SQLite paper-trading database found at {db_path} "
                f"(strategy_id={settings.track1a.strategy_id})."
            )
            return 0
        with StateDB(db_path, busy_timeout_ms=settings.paper_trading.busy_timeout_ms) as db:
            print(
                format_portfolio_status(
                    db,
                    settings.track1a,
                    recent_trades_limit=max(0, int(args.recent_trades)),
                )
            )
        return 0

    result = asyncio.run(
        run_track1a_cycle(
            settings,
            as_of_utc=args.as_of,
            dry_run=bool(args.dry_run),
            offline=bool(args.offline),
            db_path=db_path,
        )
    )

    latest_str = (
        result.latest_bar_close_utc.strftime("%Y-%m-%d %H:%M UTC")
        if result.latest_bar_close_utc is not None
        else "none"
    )
    print(
        f"[{result.strategy_id}] cycle done | bar={latest_str} | "
        f"offline={result.offline} dry_run={result.dry_run} | "
        f"synced={result.bars_synced} bars / {result.funding_synced} fund | "
        f"managed={result.positions_managed} trailed={result.stops_trailed} "
        f"closed={result.positions_closed} opened={result.entries_opened} "
        f"skipped={result.signals_skipped} | "
        f"alerts={len(result.alerts_emitted)} (sent={result.alerts_sent}, "
        f"failed={result.alerts_failed}) | "
        f"equity=${result.realized_equity_usd:,.2f} open={result.open_positions_count} "
        f"heat={result.open_risk_pct:.2f}%"
    )
    if result.warnings:
        for warn in result.warnings:
            print(f"  WARN: {warn}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

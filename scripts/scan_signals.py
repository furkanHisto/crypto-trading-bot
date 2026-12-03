"""CLI script to scan local Parquet OHLCV data for Phase 2 setups and vetoed candidates.

Usage:
    python scripts/scan_signals.py
    python scripts/scan_signals.py --show-vetoed
    python scripts/scan_signals.py --symbols BTC/USDT:USDT --timeframes 15m 1h --show-vetoed
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.config import Settings, load_settings, timeframe_to_ms
from src.data.storage import load_ohlcv
from src.strategy.engine import StrategyEngine
from src.strategy.schemas import SignalState, TradeSignal


@dataclass
class ScanSummaryRow:
    symbol: str
    timeframe: str
    bars: int
    first_utc: str
    last_utc: str
    confirmed_count: int
    vetoed_count: int


def _default_scan_timeframes(settings: Settings) -> list[str]:
    ordered: list[str] = []
    for tf in ["5m", *settings.strategy.entry_timeframes]:
        if tf in settings.timeframes and tf not in ordered:
            ordered.append(tf)
    return ordered


def run_signal_scan(
    settings: Settings,
    symbols: list[str] | None = None,
    scan_timeframes: list[str] | None = None,
    show_vetoed: bool = False,
    equity_usd: float | None = None,
) -> tuple[list[ScanSummaryRow], list[TradeSignal], list[TradeSignal]]:
    """Scan local Parquet files across symbols and timeframes using StrategyEngine."""
    active_symbols = symbols or settings.symbols
    active_tfs = scan_timeframes or _default_scan_timeframes(settings)
    engine = StrategyEngine(strategy_config=settings.strategy, risk_config=settings.risk)

    summaries: list[ScanSummaryRow] = []
    confirmed_signals: list[TradeSignal] = []
    vetoed_signals: list[TradeSignal] = []

    for symbol in active_symbols:
        tf_frames: dict[str, pd.DataFrame] = {}
        for tf in settings.timeframes:
            df = load_ohlcv(settings.data_dir, settings.exchange_id, symbol, tf)
            if not df.empty:
                tf_frames[tf] = df

        for entry_tf in active_tfs:
            entry_df = tf_frames.get(entry_tf)
            if entry_df is None or entry_df.empty:
                summaries.append(
                    ScanSummaryRow(
                        symbol=symbol,
                        timeframe=entry_tf,
                        bars=0,
                        first_utc="-",
                        last_utc="-",
                        confirmed_count=0,
                        vetoed_count=0,
                    )
                )
                continue

            entry_ms = timeframe_to_ms(entry_tf)
            htf_dfs = {
                tf: df for tf, df in tf_frames.items() if timeframe_to_ms(tf) > entry_ms
            }

            evaluated = engine.evaluate_closed_bars(
                symbol=symbol,
                entry_tf=entry_tf,
                entry_df=entry_df,
                htf_dfs=htf_dfs,
                equity_usd=equity_usd,
                include_vetoed=True,
            )

            conf = [s for s in evaluated if s.state is SignalState.CONFIRMED]
            veto = [
                s
                for s in evaluated
                if s.state is SignalState.INVALIDATED and len(s.veto_reasons) > 0
            ]

            confirmed_signals.extend(conf)
            if show_vetoed:
                vetoed_signals.extend(veto)

            first_str = entry_df["timestamp"].iloc[0].strftime("%Y-%m-%d %H:%M")
            last_str = entry_df["timestamp"].iloc[-1].strftime("%Y-%m-%d %H:%M")
            summaries.append(
                ScanSummaryRow(
                    symbol=symbol,
                    timeframe=entry_tf,
                    bars=len(entry_df),
                    first_utc=first_str,
                    last_utc=last_str,
                    confirmed_count=len(conf),
                    vetoed_count=len(veto),
                )
            )

    confirmed_signals.sort(key=lambda s: (s.timestamp_utc, s.symbol, s.entry_tf))
    vetoed_signals.sort(key=lambda s: (s.timestamp_utc, s.symbol, s.entry_tf))
    return summaries, confirmed_signals, vetoed_signals


def _fmt_price(px: float) -> str:
    if px >= 1_000.0:
        return f"{px:,.2f}"
    if px >= 10.0:
        return f"{px:,.3f}"
    return f"{px:,.4f}"


def _print_results(
    exchange_id: str,
    summaries: list[ScanSummaryRow],
    confirmed: list[TradeSignal],
    vetoed: list[TradeSignal],
    show_vetoed: bool,
    max_vetoed_rows: int,
) -> None:
    print(f"\n=== Phase 2 Signal Scan Summary ({exchange_id.upper()}) ===")
    s_header = (
        f"{'Symbol':<15} {'TF':<4} {'Bars':>6} {'First Open UTC':<17} "
        f"{'Last Open UTC':<17} {'Confirmed':>9} {'Vetoed':>8}"
    )
    print(s_header)
    print("-" * len(s_header))
    for row in summaries:
        print(
            f"{row.symbol:<15} {row.timeframe:<4} {row.bars:>6} {row.first_utc:<17} "
            f"{row.last_utc:<17} {row.confirmed_count:>9} {row.vetoed_count:>8}"
        )

    print(f"\n=== CONFIRMED Signals (total={len(confirmed)}) ===")
    if not confirmed:
        print("No CONFIRMED signals found in the scanned window.")
    else:
        c_header = (
            f"{'Close UTC':<17} {'Symbol':<14} {'TF':<4} {'Setup':<15} {'Dir':<5} "
            f"{'Tier':<10} {'Entry':>10} {'SL':>10} {'TP1':>10} {'TP2':>10} "
            f"{'RR1':>5} {'RR2':>5} {'Risk%':>6} {'Warn':<4} {'Score':>5}"
        )
        print(c_header)
        print("-" * len(c_header))
        for sig in confirmed:
            ts_str = sig.timestamp_utc.strftime("%Y-%m-%d %H:%M")
            warn = "WIDE" if sig.wide_band_caution else "-"
            print(
                f"{ts_str:<17} {sig.symbol:<14} {sig.entry_tf:<4} "
                f"{sig.setup_type.value:<15} {sig.direction.value:<5} {sig.tier.value:<10} "
                f"{_fmt_price(sig.entry_price):>10} {_fmt_price(sig.sl_price):>10} "
                f"{_fmt_price(sig.tp1_price):>10} {_fmt_price(sig.tp2_price):>10} "
                f"{sig.net_rr_tp1:>5.2f} {sig.net_rr_tp2:>5.2f} "
                f"{sig.effective_risk_pct * 100:>5.2f}% {warn:<4} {sig.htf_confluence_score:>5.1f}"
            )

    if show_vetoed:
        reason_counter: Counter[str] = Counter()
        for sig in vetoed:
            for reason in sig.veto_reasons:
                tag = reason.split(":", maxsplit=1)[0].strip()
                reason_counter[tag] += 1

        print(f"\n=== Veto Breakdown Across {len(vetoed)} Blocked Candidates ===")
        if not reason_counter:
            print("No vetoed candidates recorded.")
        else:
            for tag, count in reason_counter.most_common():
                print(f"  {tag:<22}: {count}")

        displayed = vetoed[-max_vetoed_rows:] if max_vetoed_rows > 0 else vetoed
        label = (
            f"last {len(displayed)} of {len(vetoed)}"
            if 0 < max_vetoed_rows < len(vetoed)
            else f"all {len(vetoed)}"
        )
        print(f"\n=== Vetoed Candidate Details ({label}) ===")
        if displayed:
            v_header = (
                f"{'Close UTC':<17} {'Symbol':<14} {'TF':<4} {'Setup':<15} {'Dir':<5} "
                f"{'Entry':>10} {'SL':>10} {'RR1':>6} {'RR2':>6}  Veto Reasons"
            )
            print(v_header)
            print("-" * len(v_header))
            for sig in displayed:
                ts_str = sig.timestamp_utc.strftime("%Y-%m-%d %H:%M")
                reasons_str = " | ".join(sig.veto_reasons)
                print(
                    f"{ts_str:<17} {sig.symbol:<14} {sig.entry_tf:<4} "
                    f"{sig.setup_type.value:<15} {sig.direction.value:<5} "
                    f"{_fmt_price(sig.entry_price):>10} {_fmt_price(sig.sl_price):>10} "
                    f"{sig.net_rr_tp1:>6.2f} {sig.net_rr_tp2:>6.2f}  {reasons_str}"
                )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scan local Parquet OHLCV history for Phase 2 MWhalekiller V2 trade signals."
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
        "--show-vetoed",
        action="store_true",
        help="Display blocked candidate setups and exact deterministic veto_reasons.",
    )
    parser.add_argument(
        "--max-vetoed-rows",
        type=int,
        default=40,
        help="Max vetoed candidate rows to print (0 = print all, default: 40).",
    )
    parser.add_argument(
        "--equity",
        type=float,
        default=None,
        help="Account equity in USD for position sizing (default: risk.default_equity_usd).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = load_settings(args.config)
    summaries, confirmed, vetoed = run_signal_scan(
        settings=settings,
        symbols=args.symbols,
        scan_timeframes=args.timeframes,
        show_vetoed=args.show_vetoed,
        equity_usd=args.equity,
    )
    _print_results(
        exchange_id=settings.exchange_id,
        summaries=summaries,
        confirmed=confirmed,
        vetoed=vetoed,
        show_vetoed=args.show_vetoed,
        max_vetoed_rows=args.max_vetoed_rows,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

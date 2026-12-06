"""Download Binance USDT-M perp history (klines + funding) for the band-retest backtest.

Usage:
    python scripts/fetch_binance_history.py --end 2026-12-05
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.bandretest.data import (
    DEFAULT_DATA_DIR,
    TF_MINUTES,
    download_funding,
    download_klines,
    save,
)

DEFAULT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "ZECUSDT", "XAUUSDT", "XAGUSDT"]


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--symbols", nargs="+", default=DEFAULT_SYMBOLS)
    p.add_argument("--timeframes", nargs="+", default=list(TF_MINUTES))
    p.add_argument("--start", default="2020-01-01")
    p.add_argument("--end", required=True, help="Last full UTC day to include, e.g. 2026-12-05")
    p.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    a = p.parse_args()
    start, end = date.fromisoformat(a.start), date.fromisoformat(a.end)
    sess = requests.Session()
    for sym in a.symbols:
        for tf in a.timeframes:
            df = download_klines(sym, tf, start, end, session=sess)
            save(df, Path(a.data_dir), sym, tf)
            print(f"{sym} {tf}: {len(df)} candles", flush=True)
        fdf = download_funding(sym, start, end, session=sess)
        save(fdf, Path(a.data_dir), sym, "funding")
        print(f"{sym} funding: {len(fdf)} records", flush=True)


if __name__ == "__main__":
    main()

"""Look-ahead check on real data.

Runs each variant twice per symbol and timeframe: on all 5m candles and on the candles
before a cut-off date. Every trade closed before the cut-off must be identical in both
runs (entry, stop, exit, result). A difference means the strategy used future data.

Usage:
    python scripts/check_no_lookahead.py --cut 2024-07-01 --symbols ETHUSDT BTCUSDT
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.run_bandretest_backtest import VARIANTS
from src.bandretest.data import load_funding, load_klines
from src.bandretest.engine import ENTRY_TFS, run_stream, symbol_from_5m

DEFAULT_VARIANTS = ["base", "fc_two_step_touch_flip_sl2%", "fc_struct_touch_flip_sl2%"]


def _key(t: dict) -> tuple:
    return (t["entry_ns"], t["dir"], round(t["entry"], 6), round(t["sl"], 6), t["exit_ns"],
            t["reason"], round(t["r_gross"], 6), round(t["r_net"], 6))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data/binance")
    ap.add_argument("--symbols", nargs="+", default=["ETHUSDT", "BTCUSDT"])
    ap.add_argument("--variants", nargs="+", default=DEFAULT_VARIANTS)
    ap.add_argument("--cut", default="2024-07-01")
    a = ap.parse_args()

    cut = pd.Timestamp(a.cut, tz="UTC")
    cut_ns, cut_ms = cut.value, cut.value // 1_000_000
    bad = 0
    for symbol in a.symbols:
        df5 = load_klines(Path(a.data_dir), symbol, "5m")
        funding = load_funding(Path(a.data_dir), symbol)
        full = symbol_from_5m(symbol, df5, funding)
        part = symbol_from_5m(symbol, df5[df5["open_time"] < cut_ms], funding[funding["time"] < cut_ms])
        for name in a.variants:
            for tf in ENTRY_TFS:
                t_full, _ = run_stream(full, tf, VARIANTS[name])
                t_part, _ = run_stream(part, tf, VARIANTS[name])
                k_full = [_key(t) for t in t_full if t["exit_ns"] < cut_ns]
                k_part = [_key(t) for t in t_part if t["exit_ns"] < cut_ns]
                same = k_full == k_part
                bad += not same
                print(f"{symbol} {tf:>3} {name:<28} trades voor {a.cut}: {len(k_full):>5}  "
                      f"{'gelijk' if same else 'VERSCHIL'}")
    print("Geen look-ahead gevonden." if bad == 0 else f"{bad} runs verschillen: look-ahead!")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())

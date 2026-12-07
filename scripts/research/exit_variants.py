"""Compare ways of leaving a band-retest trade, on the same entries (test of 2026-12-07).

Question from the user: in the two-step exit the second half ("runner") often falls back to
the entry price after the first half took its profit. Does another exit keep more?

Exits compared (entries, initial stop and targets are identical):

nu            : two steps. Half out at the target (or tight trailing stop); the other half
                has its stop at the entry from +1R and trails behind the higher-timeframe band.
alles_op_doel : the whole position leaves at the target; before that, stop to the entry at
                +1R and then trailing behind the entry-timeframe band.
rest_50%      : two steps, but once the first half is out at the target the runner's stop is
                put halfway between the entry and that target.
rest_strak    : two steps, the runner trails behind the entry-timeframe band (no target).
vast_2R       : whole position, fixed target at 2R instead of the zone, stop never moves.

Usage:
    python scripts/research/exit_variants.py run --out trades.csv
    python scripts/research/exit_variants.py report --trades trades.csv
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.research.btc_setup_score import D_NOLIMIT, M, build_gates, day_ctx
from scripts.research.daily_band_strategy import SYMBOLS, line
from src.bandretest.engine import Params, load_symbol, run_stream, trades_frame

FOCUS = ("BTCUSDT", "ETHUSDT")


def exits(base: Params) -> dict[str, Params]:
    return {
        "nu": base,
        "alles_op_doel": replace(base, two_step=False),
        "rest_50%": replace(base, runner_lock=0.5),
        "rest_strak": replace(base, runner_trail="tight"),
        "vast_2R": replace(base, two_step=False, tp_r_cap=2.0, tp_fixed_only=True,
                           be_trigger_r=1e9),
    }


SETUPS = ("5m na dagdoorbraak", "5m", "15m", "1h", "4h", "1d")


def _run_symbol(args: tuple[str, str]) -> pd.DataFrame:
    data_dir, symbol = args
    sd = load_symbol(data_dir, symbol)
    gate = build_gates(sd, day_ctx(sd.tfs["1d"]), "5m")["intra_hv"]
    frames = []
    for setup in SETUPS:
        tf = "5m" if setup.startswith("5m") else setup
        base = D_NOLIMIT if tf == "1d" else M
        for name, p in exits(base).items():
            g = gate if setup == "5m na dagdoorbraak" else None
            df = trades_frame(run_stream(sd, tf, p, gate=g)[0])
            if not df.empty:
                df["setup"], df["exit"] = setup, name
                frames.append(df)
    return pd.concat(frames, ignore_index=True)


def cmd_run(a: argparse.Namespace) -> None:
    with ProcessPoolExecutor(max_workers=4) as pool:
        frames = list(pool.map(_run_symbol, [(a.data, s) for s in SYMBOLS]))
    df = pd.concat(frames, ignore_index=True)
    df.to_csv(a.out, index=False)
    print(f"{len(df)} trades -> {a.out}")


def cmd_report(a: argparse.Namespace) -> None:
    df = pd.read_csv(a.trades)
    df["entry_time"] = pd.to_datetime(df["entry_time"], utc=True)
    groups = (("BTC + ETH", df[df.symbol.isin(FOCUS)]), ("12 andere munten", df[~df.symbol.isin(FOCUS)]))
    for gname, g in groups:
        print(f"\n================ {gname} ================")
        for setup in SETUPS:
            print(f" {setup}")
            for name in exits(M):
                s = g[(g.setup == setup) & (g["exit"] == name)]
                flat = 100 * (s.r_net.abs() < 0.15).mean() if len(s) else 0
                big = 100 * (s.r_net >= 1.0).mean() if len(s) else 0
                print(f"  {name:14s} {line(s)}  rond nul {flat:3.0f}%  >=1R {big:3.0f}%")
            now = g[(g.setup == setup) & (g["exit"] == "nu")]
            if len(now):
                share = (100 * now.reason.value_counts(normalize=True)).round(0).to_dict()
                print(f"  einde van de trade bij 'nu' (% van de trades): {share}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data/binance")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--out", required=True)
    r.set_defaults(fn=cmd_run)
    rep = sub.add_parser("report")
    rep.add_argument("--trades", required=True)
    rep.set_defaults(fn=cmd_report)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()

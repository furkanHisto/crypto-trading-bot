"""Entries on a lower timeframe after a REALLY big daily candle through the band (2026-12-07).

The user judged the earlier "big break" days (true range >= 1.5 ATR) too small: many were
ordinary swings in a quiet market. The stricter rule (``BIG_QUANTILE`` / ``BIG_ATR`` in
btc_setup_score.py): the candle goes through the band in one go, and its body is at least as
large as the top 5% of daily bodies of the past year and at least 1.5 times the 14-day ATR.

Compared here, on the same entry rules (band retest on 5m / 15m / 1h, in the direction of
the break, on the break day itself and the five days after it):

    gate "oud"   : break candle with a true range >= 1.5 ATR (the earlier test);
    gate "groot" : the stricter rule above;
    exit "nu"    : two steps (half at the target, half trailing);
    exit "vast_2R": whole position, fixed stop, fixed target at 2R.

Usage:
    python scripts/research/big_break.py list
    python scripts/research/big_break.py run --out trades.csv
    python scripts/research/big_break.py report --trades trades.csv
    python scripts/research/big_break.py plot --symbol BTCUSDT --out docs/voorbeelden
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.research.btc_setup_score import LOWER_TFS, M, build_gates, day_ctx
from scripts.research.daily_band_strategy import SYMBOLS, line
from src.bandretest.engine import load_symbol, run_stream, trades_frame

FOCUS = ("BTCUSDT", "ETHUSDT")
GATES = {"oud": "intra_hv", "groot": "intra_big"}
EXITS = {
    "nu": M,
    "vast_2R": replace(M, two_step=False, tp_r_cap=2.0, tp_fixed_only=True, be_trigger_r=1e9),
}


def big_days(symbol: str, data_dir: str = "data/binance") -> pd.DataFrame:
    """Every daily candle that broke the band in one go and was really big."""
    day = load_symbol(data_dir, symbol).tfs["1d"]
    ctx = day_ctx(day)
    idx = np.nonzero((ctx.sharp != 0) & ctx.big)[0]
    return pd.DataFrame({
        "symbol": symbol,
        "i": idx,
        "day": pd.to_datetime(day.open_ns[idx], utc=True),
        "dir": ctx.sharp[idx],
        "body_pct": 100 * np.abs(day.c[idx] - day.o[idx]) / day.o[idx],
        "body_atr": np.abs(day.c[idx] - day.o[idx]) / ctx.atr[idx - 1],
    })


def cmd_list(a: argparse.Namespace) -> None:
    for s in SYMBOLS:
        d = big_days(s, a.data_dir)
        print(f"\n{s}: {len(d)} days")
        for r in d.itertuples():
            print(f"  {r.day:%Y-%m-%d}  {'up  ' if r.dir == 1 else 'down'}  body {r.body_pct:4.1f}%"
                  f"  = {r.body_atr:.1f} x ATR")


def _run_symbol(args: tuple[str, str]) -> pd.DataFrame:
    data_dir, symbol = args
    sd = load_symbol(data_dir, symbol)
    ctx = day_ctx(sd.tfs["1d"])
    frames = []
    for tf in LOWER_TFS:
        gates = build_gates(sd, ctx, tf)
        for gname, key in GATES.items():
            for ename, p in EXITS.items():
                df = trades_frame(run_stream(sd, tf, p, gate=gates[key])[0])
                if len(df):
                    df["gate"], df["exit"] = gname, ename
                    frames.append(df)
    return pd.concat(frames, ignore_index=True)


def cmd_run(a: argparse.Namespace) -> None:
    with ProcessPoolExecutor(max_workers=a.workers) as ex:
        res = list(ex.map(_run_symbol, [(a.data_dir, s) for s in SYMBOLS]))
    pd.concat(res, ignore_index=True).to_csv(a.out, index=False)
    print(f"wrote {a.out}")


def cmd_report(a: argparse.Namespace) -> None:
    df = pd.read_csv(a.trades, parse_dates=["entry_time", "exit_time"])
    groups = (("BTC", df.symbol == "BTCUSDT"), ("BTC + ETH", df.symbol.isin(FOCUS)),
              ("12 other coins", ~df.symbol.isin(FOCUS)), ("all 14 coins", df.symbol != ""))
    for title, mask in groups:
        print(f"\n===== {title} =====")
        for tf in LOWER_TFS:
            for gname in GATES:
                for ename in EXITS:
                    d = df[mask & (df.tf == tf) & (df.gate == gname) & (df.exit == ename)]
                    print(f"  {tf:3s} {gname:5s} {ename:8s} {line(d)}")
    d = df[(df.gate == "groot") & (df.exit == "vast_2R") & (df.tf == "5m")]
    print("\n5m, groot, vast_2R per coin:")
    for s, g in d.groupby("symbol"):
        print(f"  {s:9s} {line(g)}")
    print("\n5m, groot, vast_2R, all coins per period:")
    for name, g in (("2020-22", d[d.entry_time < "2023-01-01"]), ("2023+", d[d.entry_time >= "2023-01-01"])):
        print(f"  {name:8s} {line(g)}")


def cmd_plot(a: argparse.Namespace) -> None:
    """One small daily chart per big break day, so the rule can be judged by eye."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    from scripts.plot_bandretest import BREAK, INK, MUTED
    from scripts.research.plot_setup_examples import DAY, candles, day_txt, nl, style

    sd = load_symbol(a.data_dir, a.symbol)
    day = sd.tfs["1d"]
    rows = list(big_days(a.symbol, a.data_dir).itertuples())
    cols = 4
    n_rows = -(-len(rows) // cols)
    fig, axes = plt.subplots(n_rows, cols, figsize=(15, 3.3 * n_rows), dpi=150, squeeze=False)
    for ax, r in zip(axes.flat, rows):
        idx = np.arange(max(0, r.i - 25), min(len(day.c), r.i + 12))
        candles(ax, day, idx)
        t0 = pd.Timestamp(day.open_ns[r.i], tz="UTC")
        ax.axvspan(t0, t0 + DAY, color=BREAK, alpha=0.18, linewidth=0, zorder=0)
        style(ax, f"{day_txt(t0)} · {'omhoog' if r.dir == 1 else 'omlaag'}",
              f"candle {nl(r.body_pct, 1)}% = {nl(r.body_atr, 1)}× normale dag")
        ax.title.set_fontsize(10)
        ax.set_xticks([t0 + DAY / 2])
        ax.set_xticklabels([f"{t0.day}/{t0.month}"], color=MUTED)
        ax.tick_params(labelsize=8)
    for ax in axes.flat[len(rows):]:
        ax.axis("off")
    coin = a.symbol.replace("USDT", "")
    fig.suptitle(
        f"{coin} (Binance-perp, dagkaart): alle dagen waarop één grote candle door de band ging\n"
        "Regel: de candle hoort bij de 5% grootste van het afgelopen jaar én is minstens 1,5× een "
        "normale dag (ATR 14). Gekleurd = de doorbraakdag; blauw = de band.",
        x=0.01, ha="left", fontsize=12, color=INK)
    fig.tight_layout(rect=(0, 0, 1, 0.985 - 0.035 * 4 / n_rows))
    out = Path(a.out) / f"e_{coin}_grote_dagdoorbraken.png"
    fig.savefig(out)
    plt.close(fig)
    print(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, func in (("list", cmd_list), ("run", cmd_run), ("report", cmd_report), ("plot", cmd_plot)):
        s = sub.add_parser(name)
        s.add_argument("--data-dir", default="data/binance")
        s.set_defaults(func=func)
        if name == "run":
            s.add_argument("--out", required=True)
            s.add_argument("--workers", type=int, default=4)
        if name == "report":
            s.add_argument("--trades", required=True)
        if name == "plot":
            s.add_argument("--symbol", default="BTCUSDT")
            s.add_argument("--out", required=True)
    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()

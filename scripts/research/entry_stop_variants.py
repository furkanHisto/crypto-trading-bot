"""Entry in the middle of the band and a stop that follows the price (test of 2026-12-09).

Questions from the user:

1. The bot enters the moment price touches the band. What if it only enters once price is
   back in the MIDDLE of the band (half the band's width past the edge)?
2. Many trades end at the entry price: the stop goes to the entry at +1R and then waits for
   the band to catch up. Can the stop follow the price better?

Entries compared:

rand   : limit order on the near edge of the band (as it was).
midden : limit order halfway the band (``entry_depth=0.5``); a retest that only touches the
         edge is not traded. The initial stop is found the same way (behind the far side of
         the band, at least ``sl_min_pct`` and at most ``sl_max_pct`` from the entry).

Stops compared (the initial stop and the target are the same in all of them):

nu        : at +1R the stop goes to the entry; after that it trails behind the band.
volg_1R   : as nu, and from +1R on the stop also follows the best price at 1R distance
            (``peak_trail_r=1``). At +1.5R it stands at +0.5R, at +2R at +1R, and so on.
volg_0.5R : the same at 0.5R distance: at +1R the stop jumps to +0.5R.
be_2R     : the stop only goes to the entry at +2R instead of +1R (more room first).

Setups: the band retest on 5m, 15m, 1h, 4h and 1d as it is; "1d groot doel" (daily retest
with the big daily top/bottom as target, no zone filter); and "5m groot" / "15m groot"
(lower-timeframe retest after a really big daily break, see big_break.py).

Usage:
    python scripts/research/entry_stop_variants.py run --out trades.csv
    python scripts/research/entry_stop_variants.py report --trades trades.csv
    python scripts/research/entry_stop_variants.py plot --out docs/voorbeelden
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
D_SWING = replace(D_NOLIMIT, zone_filter=False, zone_flip_filter=False, target_levels="swing")
# name -> (entry timeframe, base parameters, gate key or None)
SETUPS: dict[str, tuple[str, Params, str | None]] = {
    "5m": ("5m", M, None),
    "15m": ("15m", M, None),
    "1h": ("1h", M, None),
    "4h": ("4h", M, None),
    "1d": ("1d", D_NOLIMIT, None),
    "1d groot doel": ("1d", D_SWING, None),
    "5m groot": ("5m", M, "intra_big"),
    "15m groot": ("15m", M, "intra_big"),
}
ENTRIES = {"rand": 0.0, "midden": 0.5}


def stops(base: Params) -> dict[str, Params]:
    return {
        "nu": base,
        "volg_1R": replace(base, peak_trail_r=1.0),
        "volg_0.5R": replace(base, peak_trail_r=0.5),
        "be_2R": replace(base, be_trigger_r=2.0),
    }


def variant(setup: str, entry: str, stop: str) -> Params:
    return replace(stops(SETUPS[setup][1])[stop], entry_depth=ENTRIES[entry])


def _run_symbol(args: tuple[str, str]) -> pd.DataFrame:
    data_dir, symbol = args
    sd = load_symbol(data_dir, symbol)
    ctx = day_ctx(sd.tfs["1d"])
    frames = []
    for setup, (tf, base, gate_key) in SETUPS.items():
        gate = build_gates(sd, ctx, tf)[gate_key] if gate_key else None
        for entry in ENTRIES:
            for stop in stops(base):
                df = trades_frame(run_stream(sd, tf, variant(setup, entry, stop), gate=gate)[0])
                if len(df):
                    df["setup"], df["entry_at"], df["stop"] = setup, entry, stop
                    frames.append(df)
    return pd.concat(frames, ignore_index=True)


def cmd_run(a: argparse.Namespace) -> None:
    with ProcessPoolExecutor(max_workers=a.workers) as ex:
        res = list(ex.map(_run_symbol, [(a.data_dir, s) for s in SYMBOLS]))
    pd.concat(res, ignore_index=True).to_csv(a.out, index=False)
    print(f"wrote {a.out}")


def cmd_report(a: argparse.Namespace) -> None:
    df = pd.read_csv(a.trades, parse_dates=["entry_time", "exit_time"])
    names = list(stops(M))
    for title, mask in (("BTC + ETH", df.symbol.isin(FOCUS)), ("12 other coins", ~df.symbol.isin(FOCUS))):
        print(f"\n===== {title} =====")
        for setup in SETUPS:
            print(f"\n{setup}")
            for entry in ENTRIES:
                for stop in names:
                    d = df[mask & (df.setup == setup) & (df.entry_at == entry) & (df["stop"] == stop)]
                    flat = (d.r_net.abs() < 0.15).mean() if len(d) else 0.0
                    print(f"  {entry:6s} {stop:9s} {line(d)}  rond nul {100 * flat:3.0f}%")
    print("\nHow trades end (BTC + ETH), share of trades per exit reason:")
    d = df[df.symbol.isin(FOCUS)]
    tab = (d.groupby(["setup", "entry_at", "stop"]).reason.value_counts(normalize=True)
           .unstack().fillna(0).mul(100).round(0))
    print(tab.to_string())
    print("\nAll 14 coins per period, setup x entry x stop (avg R, n):")
    for setup in ("4h", "1d", "1d groot doel", "5m groot", "15m groot"):
        for entry in ENTRIES:
            for stop in names:
                d = df[(df.setup == setup) & (df.entry_at == entry) & (df["stop"] == stop)]
                a_, b_ = d[d.entry_time < "2023-01-01"], d[d.entry_time >= "2023-01-01"]
                print(f"  {setup:14s} {entry:6s} {stop:9s} 2020-22 {a_.r_net.mean():+.2f} ({len(a_)})"
                      f"   2023+ {b_.r_net.mean():+.2f} ({len(b_)})")


# (file name, symbol, setup, first trade on or after this day, heading)
CASES = (
    ("g1_BTC_dagretest_sep-2026", "BTCUSDT", "1d groot doel", "2026-09-09", "BTC dagretest van september 2026"),
    ("g2_BTC_grootste_dagwinnaar", "BTCUSDT", "1d groot doel", "", "BTC: de grootste winnaar op de dagkaart"),
    ("g3_BTC_5m_jouw_foto_1", "BTCUSDT", "5m groot", "2022-02-28", "BTC 5m na de grote dagcandle van 28 feb 2022 (jouw foto 1)"),
    ("g4_BTC_5m_jan-2026", "BTCUSDT", "5m groot", "2026-01-20", "BTC 5m na de grote dagcandle van 20 jan 2026"),
    ("g5_ETH_5m_nov-2026", "ETHUSDT", "5m groot", "2026-11-04", "ETH 5m na de grote dagcandles van 4–5 nov 2026"),
)
OLD, NEW = ("rand", "nu"), ("midden", "volg_1R")


def cmd_plot(a: argparse.Namespace) -> None:
    """The same situation twice: as the bot trades it now, and with the user's two changes."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    from scripts.plot_bandretest import MUTED, _ts
    from scripts.research.plot_setup_examples import (
        DAY,
        HOUR,
        candles,
        draw_trade,
        limits,
        save,
        style,
        time_axis,
        trade_info,
        window,
    )

    out = Path(a.out)
    loaded: dict[str, object] = {}
    for name, symbol, setup, day, head in CASES:
        if symbol not in loaded:
            loaded[symbol] = load_symbol(a.data_dir, symbol)
        sd = loaded[symbol]
        tf, _, gate_key = SETUPS[setup]
        e = sd.tfs[tf]
        gate = build_gates(sd, day_ctx(sd.tfs["1d"]), tf)[gate_key] if gate_key else None
        frames = {
            v: trades_frame(run_stream(sd, tf, variant(setup, *v), gate=gate, record=True)[0])
            for v in (OLD, NEW)
        }
        if day:
            t0 = pd.Timestamp(day, tz="UTC")
        else:  # the best trade of the current strategy
            t0 = frames[OLD].sort_values("r_net").iloc[-1].entry_time - DAY
        picks = {}
        for v, df in frames.items():
            df = df[(df.entry_time >= t0) & (df.entry_time < t0 + (40 * DAY if tf == "1d" else 6 * DAY))]
            picks[v] = df.iloc[0].to_dict() if len(df) else None
        found = [t for t in picks.values() if t]
        first = min(t["entry_time"] for t in found)
        last_exit = max(t["exit_time"] for t in found)
        if tf == "1d":
            za, zb = first - 45 * DAY, min(last_exit + 10 * DAY, first + 200 * DAY)
        else:
            za, zb = first - 10 * HOUR, min(last_exit + 3 * HOUR, first + 70 * HOUR)
        idx = window(e, za, zb)
        fig, axes = plt.subplots(2, 1, figsize=(15, 14), dpi=150)
        titles = {
            OLD: "ZOALS HET NU IS — instap op de rand van de band; stop naar de instap bij +1R, "
                 "daarna achter de band",
            NEW: "JOUW VOORSTEL — instap in het midden van de band; stop volgt vanaf +1R de beste "
                 "prijs op 1R afstand",
        }
        for ax, v in zip(axes, (OLD, NEW)):
            x = candles(ax, e, idx)
            ax.plot(x, (e.upper[idx] + e.lower[idx]) / 2, color=MUTED, linewidth=1.0,
                    linestyle=(0, (4, 2)), zorder=3)
            last = _ts(int(e.close_ns[idx[-1]]))
            t = picks[v]
            if t is None:
                limits(ax, e, idx, [])
                info = "Geen trade: de prijs kwam in deze periode niet terug tot het instapniveau."
            else:
                limits(ax, e, idx, draw_trade(ax, t, last, two_step=True))
                info = trade_info(t, True)
                if t["exit_time"] > last:
                    info += " (uitstap valt buiten de grafiek)"
            ax.set_xlim(x[0] - (x[1] - x[0]), x[-1] + (x[1] - x[0]))
            time_axis(ax, x[0], x[-1])
            style(ax, f"{head} ({'dagkaart' if tf == '1d' else tf}, Binance-perp)\n{titles[v]}", info)
        save(fig, out, name, ["band", "mid", "entry", "exit", "target", "stop", "stop2"])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--data-dir", default="data/binance")
    r.add_argument("--out", required=True)
    r.add_argument("--workers", type=int, default=4)
    r.set_defaults(func=cmd_run)
    q = sub.add_parser("report")
    q.add_argument("--trades", required=True)
    q.set_defaults(func=cmd_report)
    g = sub.add_parser("plot")
    g.add_argument("--data-dir", default="data/binance")
    g.add_argument("--out", required=True)
    g.set_defaults(func=cmd_plot)
    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()

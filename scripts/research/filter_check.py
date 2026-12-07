"""Which retests does the bot refuse, and what would they have earned? (test of 2026-12-07)

Question from the user: the bot does not trade the way I do. Example: BTC broke above the
daily band on 17 Aug 2026 and came back to it on 9 Sep 2026. I would go long there and take
profit at the resistance above. The bot skipped it because a weekly zone was close above the
entry ("zone filter").

This script counts how often each filter refuses a retest and reruns the same strategy with
the filters taken away one by one:

nu          : the strategy as it is.
zone_doel   : a weekly zone close ahead no longer blocks the trade; it is only the target.
              (zone_filter and zone_flip_filter off)
ook_dichtbij: as zone_doel, and a target closer than 1R no longer blocks the trade either.
              (min_rr = 0)
geen_filter : as ook_dichtbij, and price inside the band of the higher timeframe no longer
              blocks the trade. (htf_inside_filter off; on 1d it already is)
dagtop_doel : as zone_doel, but the target is the nearest unbroken top/bottom of the daily
              chart (5 candles on each side). Bands, 4h swings and weekly zones are no target.
swing_doel  : as zone_doel, but the target is the nearest big daily top/bottom: one that
              price moved at least 2 daily ATRs away from. A trade is still skipped when
              that level is closer than 1R.

Usage:
    python scripts/research/filter_check.py run --out trades.csv --stats stats.csv
    python scripts/research/filter_check.py report --trades trades.csv --stats stats.csv
    python scripts/research/filter_check.py plot --out docs/voorbeelden
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.research.btc_setup_score import D_NOLIMIT, M
from scripts.research.daily_band_strategy import SYMBOLS, line
from src.bandretest.engine import Params, load_symbol, run_stream, trades_frame

FOCUS = ("BTCUSDT", "ETHUSDT")
TFS = ("5m", "15m", "1h", "4h", "1d")
SKIPS = ("skip_zone", "skip_zone_flip", "skip_rr", "skip_filter_htf", "skip_busy")


def variants(base: Params) -> dict[str, Params]:
    zone = replace(base, zone_filter=False, zone_flip_filter=False)
    near = replace(zone, min_rr=0.0)
    return {
        "nu": base,
        "zone_doel": zone,
        "ook_dichtbij": near,
        "geen_filter": replace(near, htf_inside_filter=False),
        "dagtop_doel": replace(zone, target_levels="day"),
        "swing_doel": replace(zone, target_levels="swing"),
    }


def _run_symbol(args: tuple[str, str]) -> tuple[pd.DataFrame, list[dict]]:
    data_dir, symbol, only = args
    sd = load_symbol(data_dir, symbol)
    frames, rows = [], []
    for tf in TFS:
        for name, p in variants(D_NOLIMIT if tf == "1d" else M).items():
            if only and name not in only:
                continue
            trades, stats = run_stream(sd, tf, p)
            df = trades_frame(trades)
            if len(df):
                df["variant"] = name
                frames.append(df)
            rows.append({"symbol": symbol, "tf": tf, "variant": name, "trades": len(trades),
                         "retests": stats["retests"], **{k: stats[k] for k in SKIPS}})
    return pd.concat(frames, ignore_index=True), rows


def cmd_run(a: argparse.Namespace) -> None:
    only = tuple(a.variants.split(",")) if a.variants else ()
    jobs = [(a.data_dir, s, only) for s in SYMBOLS]
    with ProcessPoolExecutor(max_workers=a.workers) as ex:
        res = list(ex.map(_run_symbol, jobs))
    pd.concat([r[0] for r in res], ignore_index=True).to_csv(a.out, index=False)
    pd.DataFrame([row for r in res for row in r[1]]).to_csv(a.stats, index=False)
    print(f"wrote {a.out} and {a.stats}")


def cmd_report(a: argparse.Namespace) -> None:
    df = pd.read_csv(a.trades, parse_dates=["entry_time", "exit_time"])
    st = pd.read_csv(a.stats)
    names = [n for n in variants(M) if n in set(df.variant)]
    groups = (("BTC + ETH", df.symbol.isin(FOCUS), st.symbol.isin(FOCUS)),
              ("12 other coins", ~df.symbol.isin(FOCUS), ~st.symbol.isin(FOCUS)))
    for title, mask, smask in groups:
        print(f"\n===== {title} =====")
        print("\nRetests the strategy saw, and what happened to them (variant 'nu'):")
        s = st[smask & (st.variant == "nu")].groupby("tf")[["retests", "trades", *SKIPS]].sum()
        s = s.reindex(TFS)
        print(s.rename(columns=lambda c: c.replace("skip_", "no:")).to_string())
        for tf in TFS:
            print(f"\n{tf}")
            for name in names:
                d = df[mask & (df.tf == tf) & (df.variant == name)]
                print(f"  {name:13s} {line(d)}")
            # The trades that only exist because the filters are gone.
            base = df[mask & (df.tf == tf) & (df.variant == "nu")]
            free = df[mask & (df.tf == tf) & (df.variant == "geen_filter")]
            key = ["symbol", "entry_ns", "dir"]
            extra = free.merge(base[key], on=key, how="left", indicator=True)
            extra = extra[extra["_merge"] == "left_only"]
            print(f"  {'alleen extra':13s} {line(extra)}")


def cmd_plot(a: argparse.Namespace) -> None:
    """The case the user pointed at: BTC, daily break of 17 Aug 2026, retest on 9 Sep 2026."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    from scripts.plot_bandretest import BREAK, INK, _ts
    from scripts.research.plot_setup_examples import (
        DAY,
        ZONE,
        candles,
        draw_trade,
        limits,
        px,
        save,
        span_day,
        style,
        tag,
        time_axis,
        trade_info,
        window,
    )
    from src.bandretest.engine import _levels

    sd = load_symbol(a.data_dir, "BTCUSDT")
    day = sd.tfs["1d"]
    t0, t1 = pd.Timestamp("2026-07-20", tz="UTC"), pd.Timestamp("2026-11-03", tz="UTC")
    brk, ret = pd.Timestamp("2026-08-17", tz="UTC"), pd.Timestamp("2026-09-09", tz="UTC")
    idx = window(day, t0, t1)
    lo, hi = float(day.l[idx].min()), float(day.h[idx].max())
    zlo, zhi = _levels(sd, D_NOLIMIT)[2].active(ret.value)
    trades = trades_frame(run_stream(sd, "1d", variants(D_NOLIMIT)["swing_doel"], record=True)[0])
    t = trades[(trades.entry_time >= ret) & (trades.entry_time < ret + DAY)].iloc[0].to_dict()

    fig, (a1, a2) = plt.subplots(2, 1, figsize=(15, 14), dpi=150)
    for ax in (a1, a2):
        x = candles(ax, day, idx)
        span_day(ax, brk, "doorbraak omhoog\nma 17 aug")
        ax.set_xlim(x[0] - DAY, x[-1] + DAY)
        time_axis(ax, x[0], x[-1])
    for zl, zh in zip(zlo, zhi):
        if zh >= lo and zl <= hi:
            a1.axhspan(zl, zh, color=ZONE, alpha=0.22, linewidth=0, zorder=1)
    near = float(zlo[zlo > t["entry"]].min())
    a1.plot(_ts(int(t["entry_ns"])), t["entry"], marker="o", color=INK, markersize=9,
            markerfacecolor="white", markeredgewidth=1.6, zorder=7)
    tag(a1, f"wo 9 sep: prijs terug op de band ({px(t['entry'])})\nbot wil long, maar de dichtste "
            f"weekzone begint al op {px(near)}\n→ doel te dichtbij, geen trade",
        (_ts(int(t["entry_ns"])), t["entry"]), 300, -118)
    limits(a1, day, idx, [])
    style(a1, "Dagkaart BTCUSDT (Binance-perp) — zo keek de bot: elke roze strook is een weekzone "
              "die hij als weerstand of steun telt",
          "Het dichtste niveau boven de instap wordt het doel. Ligt dat dichterbij dan de stop "
          "ver is (minder dan 1R), dan slaat de bot de trade over.")

    a2.axhline(t["target"], color=BREAK, linewidth=1.6, zorder=2)
    tag(a2, f"grote dagtop {px(t['target'])} (wo 6 mei 2026)", (x[3], t["target"]), 40, 16, ha="left")
    last = _ts(int(day.close_ns[idx[-1]]))
    extra = draw_trade(a2, t, last, two_step=True)
    limits(a2, day, idx, extra)
    style(a2, "Dezelfde dagkaart — met alleen de grote dagtop als doel: long op de retest, "
              "eerste helft winst op de weerstand",
          trade_info(t, True))
    save(fig, Path(a.out), "f_BTC_retest_9-sep-2026_weekzones_vs_dagtop",
         ["band", "break_any", "zone", "level", "entry", "exit", "target", "stop", "stop2"])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--data-dir", default="data/binance")
    r.add_argument("--out", required=True)
    r.add_argument("--stats", required=True)
    r.add_argument("--workers", type=int, default=4)
    r.add_argument("--variants", default="", help="comma list; default: all")
    r.set_defaults(func=cmd_run)
    q = sub.add_parser("report")
    q.add_argument("--trades", required=True)
    q.add_argument("--stats", required=True)
    q.set_defaults(func=cmd_report)
    g = sub.add_parser("plot")
    g.add_argument("--data-dir", default="data/binance")
    g.add_argument("--out", required=True)
    g.set_defaults(func=cmd_plot)
    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()

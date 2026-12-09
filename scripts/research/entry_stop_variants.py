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
na_tp_midden    : as nu until the first half has taken its profit at the target; from then
            on the stop of the second half follows the MIDDLE of the band of the entry
            timeframe (``tp_band_stop=0.5``), so it never stays below the indicator.
na_tp_achterkant: the same, but the far edge of that band (``tp_band_stop=1``).
trap_midden : profit ladder: 50% out at +1R, 25% at +2R, the last 25% at the target (the
            nearest support/resistance level); a ladder level beyond the target is dropped
            and the target closes what is left. Stop to the entry at +1R, then it follows the
            middle of the entry-timeframe band.
trap_ruim   : the same ladder; after +1R the stop trails wide, behind the higher-timeframe band.
..._mz      : the same with fewer weekly zones ("minder zones"): only zones made of at least
            two weekly tops/bottoms, without the extra zones from two matching weekly wicks.

"Only while it is still volatile" (user: no 5m trades in the sideways after the pump):
"5m groot 24u" trades only the first 24 hours after the move became big, "5m groot heet"
only while the last 2 hours moved at least half a daily ATR, "24u heet" both.

Setups: the band retest on 5m, 15m, 1h, 4h and 1d as it is; "1d groot doel" (daily retest
with the big daily top/bottom as target, no zone filter); and "5m groot" / "15m groot"
(lower-timeframe retest after a really big daily break, see big_break.py).

Usage:
    python scripts/research/entry_stop_variants.py run --out trades.csv
    python scripts/research/entry_stop_variants.py report --trades trades.csv
    python scripts/research/entry_stop_variants.py plot --out docs/voorbeelden
    python scripts/research/entry_stop_variants.py plot-hot --out docs/voorbeelden
    python scripts/research/entry_stop_variants.py plot-trades --setup "5m groot 24u" --out docs/voorbeelden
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
    # Only while it is still volatile (user, 2026-12-09: no 5m trades in the sideways after the pump).
    "5m groot 24u": ("5m", M, "big_24h"),
    "5m groot heet": ("5m", M, "big_hot"),
    "5m groot 24u heet": ("5m", M, "big_24h_hot"),
    "15m groot 24u": ("15m", M, "big_24h"),
    "15m groot heet": ("15m", M, "big_hot"),
    "15m groot 24u heet": ("15m", M, "big_24h_hot"),
    # 1h and 4h after a really big daily candle (see htf_all_rules.py); "vrij": the retest may
    # come any time until the band breaks the other way, as on the daily chart.
    "1h groot": ("1h", M, "intra_big"),
    "4h groot": ("4h", M, "intra_big"),
    "4h groot vrij": ("4h", replace(M, retest_window=0), "intra_big"),
}
ENTRIES = {"rand": 0.0, "midden": 0.5}
# Profit ladder (user, 2026-12-09): half the position out at +1R, a quarter at +2R, the last
# quarter at the support/resistance level; all three with limit orders.
LADDER = {"ladder_r": (1.0, 2.0), "ladder_frac": (0.5, 0.25)}


def stops(base: Params) -> dict[str, Params]:
    return {
        "nu": base,
        "volg_1R": replace(base, peak_trail_r=1.0),
        "volg_0.5R": replace(base, peak_trail_r=0.5),
        "be_2R": replace(base, be_trigger_r=2.0),
        "na_tp_midden": replace(base, tp_band_stop=0.5),
        "na_tp_achterkant": replace(base, tp_band_stop=1.0),
        "trap_midden": replace(base, **LADDER, tp_band_stop=0.5),
        "trap_ruim": replace(base, **LADDER),
        "nu_mz": replace(base, zone_touch=False),
        "trap_midden_mz": replace(base, **LADDER, tp_band_stop=0.5, zone_touch=False),
        "trap_ruim_mz": replace(base, **LADDER, zone_touch=False),
    }


def variant(setup: str, entry: str, stop: str) -> Params:
    return replace(stops(SETUPS[setup][1])[stop], entry_depth=ENTRIES[entry])


def _run_symbol(args: tuple[str, str, tuple[str, ...], tuple[str, ...], tuple[str, ...]]) -> pd.DataFrame:
    data_dir, symbol, only_entries, only_stops, only_setups = args
    sd = load_symbol(data_dir, symbol)
    ctx = day_ctx(sd.tfs["1d"])
    frames = []
    for setup, (tf, base, gate_key) in SETUPS.items():
        if only_setups and setup not in only_setups:
            continue
        gate = build_gates(sd, ctx, tf)[gate_key] if gate_key else None
        for entry in ENTRIES:
            for stop in stops(base):
                if (only_entries and entry not in only_entries) or (only_stops and stop not in only_stops):
                    continue
                df = trades_frame(run_stream(sd, tf, variant(setup, entry, stop), gate=gate)[0])
                if len(df):
                    df["setup"], df["entry_at"], df["stop"] = setup, entry, stop
                    frames.append(df)
    return pd.concat(frames, ignore_index=True)


def cmd_run(a: argparse.Namespace) -> None:
    with ProcessPoolExecutor(max_workers=a.workers) as ex:
        pick = [tuple(x.split(",")) if x else () for x in (a.entries, a.stops, a.setups)]
        res = list(ex.map(_run_symbol, [(a.data_dir, s, *pick) for s in SYMBOLS]))
    pd.concat(res, ignore_index=True).to_csv(a.out, index=False)
    print(f"wrote {a.out}")


def cmd_report(a: argparse.Namespace) -> None:
    df = pd.read_csv(a.trades, parse_dates=["entry_time", "exit_time"])
    names = [n for n in stops(M) if n in set(df["stop"])]
    for title, mask in (("BTC + ETH", df.symbol.isin(FOCUS)), ("12 other coins", ~df.symbol.isin(FOCUS))):
        print(f"\n===== {title} =====")
        for setup in SETUPS:
            if setup not in set(df.setup):
                continue
            print(f"\n{setup}")
            for entry in ENTRIES:
                for stop in names:
                    d = df[mask & (df.setup == setup) & (df.entry_at == entry) & (df["stop"] == stop)]
                    flat = (d.r_net.abs() < 0.15).mean() if len(d) else 0.0
                    if len(d):
                        print(f"  {entry:6s} {stop:16s} {line(d)}  rond nul {100 * flat:3.0f}%")
    print("\nHow trades end (BTC + ETH), share of trades per exit reason:")
    d = df[df.symbol.isin(FOCUS)]
    tab = (d.groupby(["setup", "entry_at", "stop"]).reason.value_counts(normalize=True)
           .unstack().fillna(0).mul(100).round(0))
    print(tab.to_string())
    print("\nAll 14 coins per period, setup x entry x stop (avg R, n):")
    for setup in [s for s in SETUPS if s not in ("5m", "15m", "1h")]:
        for entry in ENTRIES:
            for stop in names:
                d = df[(df.setup == setup) & (df.entry_at == entry) & (df["stop"] == stop)]
                if not len(d):
                    continue
                a_, b_ = d[d.entry_time < "2023-01-01"], d[d.entry_time >= "2023-01-01"]
                print(f"  {setup:14s} {entry:6s} {stop:16s} 2020-22 {a_.r_net.mean():+.2f} ({len(a_)})"
                      f"   2023+ {b_.r_net.mean():+.2f} ({len(b_)})")


# (file name, symbol, setup, first trade on or after this day, heading)
CASES = (
    ("g1_BTC_dagretest_sep-2026", "BTCUSDT", "1d groot doel", "2026-09-09", "BTC dagretest van september 2026"),
    ("g2_BTC_grootste_dagwinnaar", "BTCUSDT", "1d groot doel", "", "BTC: de grootste winnaar op de dagkaart"),
    ("g3_BTC_5m_jouw_foto_1", "BTCUSDT", "5m groot", "2022-02-28", "BTC 5m na de grote dagcandle van 28 feb 2022 (jouw foto 1)"),
    ("g4_BTC_5m_jan-2026", "BTCUSDT", "5m groot", "2026-01-20", "BTC 5m na de grote dagcandle van 20 jan 2026"),
    ("g5_ETH_5m_nov-2026", "ETHUSDT", "5m groot", "2026-11-04", "ETH 5m na de grote dagcandles van 4–5 nov 2026"),
)
OLD = ("rand", "nu")
ENTRY_TXT = {"rand": "instap op de rand van de band", "midden": "instap in het midden van de band"}
STOP_TXT = {
    "nu": "stop naar de instap bij +1R, daarna achter de band",
    "volg_1R": "stop volgt vanaf +1R de beste prijs op 1R afstand",
    "volg_0.5R": "stop volgt vanaf +1R de beste prijs op 0,5R afstand",
    "be_2R": "stop pas bij +2R naar de instap",
    "na_tp_midden": "na het eerste doel volgt de stop van helft 2 het midden van de band",
    "na_tp_achterkant": "na het eerste doel volgt de stop van helft 2 de achterkant van de band",
    "trap_midden": "50% uit op 1R, 25% op 2R, rest op het niveau; stop volgt na 1R het midden van de band",
    "trap_ruim": "50% uit op 1R, 25% op 2R, rest op het niveau; stop schuift na 1R ruim mee",
    "nu_mz": "zoals het was, met minder weekzones",
    "trap_midden_mz": "50% uit op 1R, 25% op 2R, rest op het niveau; stop volgt het midden van de band; minder zones",
    "trap_ruim_mz": "50% uit op 1R, 25% op 2R, rest op het niveau; stop schuift ruim mee; minder zones",
}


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
    NEW = (a.entry, a.stop)
    loaded: dict[str, object] = {}
    for name, symbol, setup, day, head in CASES:
        name = a.prefix + name[1:]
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
            OLD: f"ZOALS HET NU IS — {ENTRY_TXT[OLD[0]]}; {STOP_TXT[OLD[1]]}",
            NEW: f"JOUW VOORSTEL — {ENTRY_TXT[NEW[0]]}; {STOP_TXT[NEW[1]]}",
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


# (file name, symbol, first day of the window, heading)
HOT_CASES = (
    ("i1_BTC_5m_jouw_foto_1", "BTCUSDT", "2022-02-28", "BTC na de grote dagcandle van 28 feb 2022 (jouw foto 1)"),
    ("i2_BTC_5m_jan-2026", "BTCUSDT", "2026-01-20", "BTC na de grote dagcandle van 20 jan 2026"),
    ("i3_ETH_5m_nov-2026", "ETHUSDT", "2026-11-04", "ETH na de grote dagcandles van 4–5 nov 2026"),
)
HOT_ROWS = (
    ("5m groot", "ZOALS HET WAS — 5m-trades op de dag van de grote candle en de 5 dagen erna"),
    ("5m groot 24u", "ALLEEN DE EERSTE 24 UUR nadat de beweging groot werd"),
    ("5m groot heet", "ALLEEN ZOLANG HET NOG BEWEEGT — de laatste 2 uur bewogen minstens een halve dag-ATR"),
)


def cmd_plot_hot(a: argparse.Namespace) -> None:
    """All 5m trades after one big daily break, under the old rule and the two new ones."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np

    from scripts.plot_bandretest import BREAK, INK, MUTED, _ts
    from scripts.research.plot_setup_examples import (
        DAY,
        HOUR,
        candles,
        nl,
        style,
        time_axis,
        window,
    )

    out = Path(a.out)
    loaded: dict[str, object] = {}
    for name, symbol, day, head in HOT_CASES:
        if symbol not in loaded:
            loaded[symbol] = load_symbol(a.data_dir, symbol)
        sd = loaded[symbol]
        gates = build_gates(sd, day_ctx(sd.tfs["1d"]), "5m")
        x5, e = sd.tfs["5m"], sd.tfs["1h"]
        t0 = pd.Timestamp(day, tz="UTC")
        za, zb = t0 - 6 * HOUR, t0 + 6 * DAY + 6 * HOUR
        idx = window(e, za, zb)
        w5 = window(x5, za, zb)
        fig, axes = plt.subplots(len(HOT_ROWS), 1, figsize=(15, 6.2 * len(HOT_ROWS)), dpi=150)
        for ax, (setup, title) in zip(axes, HOT_ROWS):
            gate = gates[SETUPS[setup][2]]
            x = candles(ax, e, idx)
            lo, hi = float(e.l[idx].min()), float(e.h[idx].max())
            ax.set_ylim(lo - (hi - lo) * 0.08, hi + (hi - lo) * 0.14)
            # Shade the hours in which the bot may open a 5m trade.
            open_ = gate[w5] != 0
            edges = np.flatnonzero(np.diff(np.concatenate(([0], open_.astype(int), [0]))))
            for i0, i1 in zip(edges[::2], edges[1::2]):
                ax.axvspan(_ts(int(x5.open_ns[w5[i0]])), _ts(int(x5.close_ns[w5[i1 - 1]])),
                           color=BREAK, alpha=0.13, linewidth=0, zorder=0)
            df = trades_frame(run_stream(sd, "5m", variant(setup, "rand", a.stop), gate=gate)[0])
            df = df[(df.entry_time >= za) & (df.entry_time < zb)]
            for k, t in enumerate(df.itertuples()):
                end = min(t.exit_time, _ts(int(e.close_ns[idx[-1]])))
                win = t.r_net > 0
                ax.plot([t.entry_time, end], [t.entry, t.entry], color=INK, linewidth=1.4, zorder=6)
                ax.scatter([t.entry_time], [t.entry], marker="^" if t.dir == 1 else "v", s=90,
                           facecolor=INK if win else "white", edgecolor=INK, linewidth=1.4, zorder=7)
                ax.annotate(f"{t.r_net:+.1f}R".replace(".", ",").replace("-", "−"), (t.entry_time, t.entry),
                            xytext=(0, 12 + 13 * (k % 2)), textcoords="offset points", ha="center",
                            fontsize=9, color=INK, zorder=8,
                            bbox={"boxstyle": "round,pad=0.2", "fc": "white", "ec": MUTED, "linewidth": 0.6})
            hours = open_.sum() / 12
            tot = df.r_net.sum()
            n_txt = (f"{len(df)} trade{'s' if len(df) != 1 else ''}, samen {tot:+.1f}R".replace(".", ",")
                     if len(df) else "Geen enkele trade")
            info = (f"Paars = uren waarin de bot een 5m-trade mag openen ({nl(hours)} uur). {n_txt}.\n"
                    "Driehoek = instap (gevuld = winst, open = verlies); streep = tot de uitstap. "
                    "Blauwe band = band van de uurkaart.")
            ax.set_xlim(x[0] - (x[1] - x[0]), x[-1] + (x[1] - x[0]))
            time_axis(ax, x[0], x[-1])
            style(ax, f"{head} — uurcandles, Binance-perp\n{title}", info)
        fig.tight_layout(h_pad=2.5)
        out.mkdir(parents=True, exist_ok=True)
        fig.savefig(out / f"{name}.png", facecolor="white")
        plt.close(fig)
        print(out / f"{name}.png")


def cmd_plot_trades(a: argparse.Namespace) -> None:
    """One chart per trade: the most recent trades of a setup, whatever their result."""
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
    tf, _, gate_key = SETUPS[a.setup]
    rows = []
    loaded = {}
    for symbol in a.symbols.split(","):
        sd = loaded[symbol] = load_symbol(a.data_dir, symbol)
        gate = build_gates(sd, day_ctx(sd.tfs["1d"]), tf)[gate_key] if gate_key else None
        df = trades_frame(run_stream(sd, tf, variant(a.setup, a.entry, a.stop), gate=gate, record=True)[0])
        df["symbol"] = symbol
        rows.append(df)
    df = pd.concat(rows, ignore_index=True).sort_values("entry_time").tail(a.last)
    print(f"{a.setup}: {len(df)} trades, sum {df.r_net.sum():+.1f}R")
    for n, t in enumerate(df.to_dict("records"), start=1):
        e = loaded[t["symbol"]].tfs[tf]
        first, last_exit = t["entry_time"], t["exit_time"]
        if tf == "1d":
            za, zb = first - 45 * DAY, min(last_exit + 10 * DAY, first + 200 * DAY)
        else:
            za, zb = first - 10 * HOUR, min(last_exit + 3 * HOUR, first + 70 * HOUR)
        idx = window(e, za, zb)
        fig, ax = plt.subplots(figsize=(15, 7.4), dpi=150)
        x = candles(ax, e, idx)
        ax.plot(x, (e.upper[idx] + e.lower[idx]) / 2, color=MUTED, linewidth=1.0, linestyle=(0, (4, 2)), zorder=3)
        last = _ts(int(e.close_ns[idx[-1]]))
        mode = "ladder" if a.stop.startswith("trap") else True
        limits(ax, e, idx, draw_trade(ax, t, last, two_step=mode))
        info = trade_info(t, mode)
        if t["exit_time"] > last:
            info += " (uitstap valt buiten de grafiek)"
        ax.set_xlim(x[0] - (x[1] - x[0]), x[-1] + (x[1] - x[0]))
        time_axis(ax, x[0], x[-1])
        coin = t["symbol"].replace("USDT", "")
        side = "long" if t["dir"] == 1 else "short"
        style(ax, f"{coin} {side} — {a.title} ({'dagkaart' if tf == '1d' else tf}, Binance-perp)\n"
                  f"{ENTRY_TXT[a.entry]}; {STOP_TXT[a.stop]}", info)
        name = f"{a.prefix}{n:02d}_{coin}_{tf}_{first:%Y-%m-%d}"
        save(fig, out, name, ["band", "mid", "entry", "exit", "target"]
             + (["stop_all"] if mode == "ladder" else ["stop", "stop2"]))
        print(f"  {name}  {side:5s} {t['r_net']:+.2f}R  {t['reason']}")


def cmd_plot_zones(a: argparse.Namespace) -> None:
    """The weekly support/resistance zones the bot draws now, and with the stricter rule."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    from scripts.plot_bandretest import _ts
    from scripts.research.plot_setup_examples import DAY, ZONE, candles, style, time_axis, window
    from src.bandretest.engine import _levels

    out = Path(a.out)
    rows = (
        (M, "ZOALS HET NU IS — zones uit weektoppen/-bodems (2 aanrakingen) plus zones uit twee gelijke weeklonten"),
        (replace(M, zone_touch=False), "MINDER ZONES — alleen zones uit minstens 2 weektoppen of -bodems bij elkaar"),
    )
    for symbol in a.symbols.split(","):
        sd = load_symbol(a.data_dir, symbol)
        e = sd.tfs["1d"]
        zb = _ts(int(e.close_ns[-1])) + DAY
        idx = window(e, zb - a.days * DAY, zb)
        lo, hi = float(e.l[idx].min()), float(e.h[idx].max())
        t0, t1 = int(e.open_ns[idx[0]]), int(e.close_ns[idx[-1]])
        fig, axes = plt.subplots(2, 1, figsize=(15, 13), dpi=150)
        for ax, (p, title) in zip(axes, rows):
            x = candles(ax, e, idx)
            z = _levels(sd, p)[2]
            n_end = 0
            for zl, zh, f, u in zip(z.low, z.high, z.active_from_ns, z.active_until_ns):
                if zh < lo or zl > hi or u <= t0 or f >= t1:
                    continue
                ax.fill_between([_ts(max(int(f), t0)), _ts(min(int(u), t1))], zl, zh, color=ZONE,
                                alpha=0.22, linewidth=0, zorder=0)
                n_end += int(f <= t1 < u)
            ax.set_ylim(lo - (hi - lo) * 0.05, hi + (hi - lo) * 0.05)
            ax.set_xlim(x[0] - (x[1] - x[0]), x[-1] + (x[1] - x[0]))
            time_axis(ax, x[0], x[-1])
            coin = symbol.replace("USDT", "")
            style(ax, f"{coin} dagkaart, Binance-perp — {title}",
                  f"Roze = steun-/weerstandszone. Op de laatste dag liggen er {n_end} zones binnen dit prijsbereik. "
                  "Blauw = band van de dagkaart.")
        fig.tight_layout(h_pad=2.5)
        out.mkdir(parents=True, exist_ok=True)
        name = f"{a.prefix}_{symbol.replace('USDT', '')}_zones_nu_vs_minder.png"
        fig.savefig(out / name, facecolor="white")
        plt.close(fig)
        print(out / name)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--data-dir", default="data/binance")
    r.add_argument("--out", required=True)
    r.add_argument("--workers", type=int, default=4)
    r.add_argument("--entries", default="", help="comma list; default: all")
    r.add_argument("--stops", default="", help="comma list; default: all")
    r.add_argument("--setups", default="", help="comma list; default: all")
    r.set_defaults(func=cmd_run)
    h = sub.add_parser("plot-hot")
    h.add_argument("--data-dir", default="data/binance")
    h.add_argument("--out", required=True)
    h.add_argument("--stop", default="na_tp_midden")
    h.set_defaults(func=cmd_plot_hot)
    t = sub.add_parser("plot-trades")
    t.add_argument("--data-dir", default="data/binance")
    t.add_argument("--out", required=True)
    t.add_argument("--setup", required=True, choices=list(SETUPS))
    t.add_argument("--entry", default="rand", choices=list(ENTRIES))
    t.add_argument("--stop", default="na_tp_midden")
    t.add_argument("--symbols", default="BTCUSDT,ETHUSDT")
    t.add_argument("--last", type=int, default=6, help="the most recent N trades")
    t.add_argument("--prefix", default="j")
    t.add_argument("--title", default="band-retest")
    t.set_defaults(func=cmd_plot_trades)
    z = sub.add_parser("plot-zones")
    z.add_argument("--data-dir", default="data/binance")
    z.add_argument("--out", required=True)
    z.add_argument("--symbols", default="BTCUSDT,ETHUSDT")
    z.add_argument("--days", type=int, default=540)
    z.add_argument("--prefix", default="n")
    z.set_defaults(func=cmd_plot_zones)
    q = sub.add_parser("report")
    q.add_argument("--trades", required=True)
    q.set_defaults(func=cmd_report)
    g = sub.add_parser("plot")
    g.add_argument("--data-dir", default="data/binance")
    g.add_argument("--out", required=True)
    g.add_argument("--entry", default="midden", choices=list(ENTRIES))
    g.add_argument("--stop", default="volg_1R")
    g.add_argument("--prefix", default="g", help="first letter of the file names")
    g.set_defaults(func=cmd_plot)
    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()

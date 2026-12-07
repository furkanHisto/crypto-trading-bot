"""Example charts for the BTC setups of scripts/research/btc_setup_score.py.

Draws, for checking by eye whether the bot trades as intended:

* the two situations the user pointed at (28 Feb 2022 and 1 Oct 2021): the daily chart with
  the one-candle break and every 5m entry the bot took in the days after it, plus a close-up
  of the first of those trades;
* the most recent winning and the most recent losing 5m trade of that setup;
* the most recent daily band-retest trades.

The examples are picked by a fixed rule (first / most recent), not by how they look.

Usage:
    python scripts/research/plot_setup_examples.py OUT_DIR
"""

from __future__ import annotations

import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.lines import Line2D
from matplotlib.patches import Patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.plot_bandretest import BAND, BREAK, DOWN, GRID, INK, MUTED, STOP, UP, _step, _ts
from scripts.research.btc_setup_score import D_NOLIMIT, VOL_MULT, M, build_gates, day_ctx
from src.bandretest.engine import SymbolData, TFData, load_symbol, run_stream, trades_frame

HOUR = pd.Timedelta(hours=1)


def nl(v: float, dec: int = 0) -> str:
    return f"{v:,.{dec}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def candles(ax, t: TFData, idx: np.ndarray) -> pd.DatetimeIndex:
    """Candles and band; each candle is drawn in the middle of the period it covers."""
    x = pd.to_datetime((t.open_ns[idx] + t.close_ns[idx]) // 2, utc=True)
    width = (x[1] - x[0]) * 0.7
    ax.fill_between(x, t.lower[idx], t.upper[idx], color=BAND, alpha=0.28, linewidth=0, zorder=1)
    up = t.c[idx] >= t.o[idx]
    for mask, col in ((up, UP), (~up, DOWN)):
        ax.vlines(x[mask], t.l[idx][mask], t.h[idx][mask], color=col, linewidth=1, zorder=2)
        body = np.maximum(np.abs(t.c[idx] - t.o[idx])[mask], t.c[idx][mask] * 1e-5)
        ax.bar(x[mask], body, bottom=np.minimum(t.o[idx], t.c[idx])[mask], width=width,
               color=col, linewidth=0, zorder=3)
    return x


def style(ax, title: str) -> None:
    ax.set_title(title, loc="left", fontsize=12, color=INK, pad=10)
    ax.grid(color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(GRID)
    ax.tick_params(colors=MUTED, labelsize=9)
    ax.yaxis.set_major_formatter(lambda v, _: nl(v))


def label(ax, text: str, xy, dy: int, dx: int = 0) -> None:
    ax.annotate(text, xy, xytext=(dx, dy), textcoords="offset points", ha="center", fontsize=8.5,
                color=INK, arrowprops={"arrowstyle": "-", "color": MUTED, "linewidth": 0.6},
                bbox={"boxstyle": "round,pad=0.2", "fc": "white", "ec": GRID}, zorder=7)


def draw_trade(ax, t: pd.Series, last: pd.Timestamp, text: str, n: int = 0) -> None:
    """Entry, target, both stops as they moved, and the exits of one recorded trade."""
    d = int(t["dir"])
    end = min(t["exit_time"], last)
    first_exit = min(_ts(t["exits"][0][0]), last)
    ax.step(*_step([(a, b) for a, b, _ in t["stops"]], first_exit), where="post", color=STOP,
            linewidth=2, zorder=4)
    ax.step(*_step([(a, c) for a, _, c in t["stops"]], end), where="post", color=STOP,
            linewidth=1.6, linestyle=(0, (4, 2)), zorder=4)
    if not np.isnan(t["target"]):
        ax.hlines(t["target"], t["entry_time"], first_exit, color=INK, linewidth=1.2,
                  linestyle=(0, (1, 2)), zorder=4)
    ax.plot(t["entry_time"], t["entry"], marker="^" if d == 1 else "v", color=INK, markersize=11,
            markeredgecolor="white", markeredgewidth=1.2, zorder=6)
    for ns, px, _ in t["exits"]:
        if _ts(ns) <= last:
            ax.plot(_ts(ns), px, marker="X", color=INK, markersize=9, markeredgecolor="white",
                    markeredgewidth=1.0, zorder=6)
    off = 22 + 16 * (n % 3)
    label(ax, text, (t["entry_time"], t["entry"]), -off - 8 if d == 1 else off)


def window(t: TFData, a: pd.Timestamp, b: pd.Timestamp) -> np.ndarray:
    return np.nonzero((t.open_ns >= a.value) & (t.open_ns < b.value))[0]


def limits(ax, t: TFData, idx: np.ndarray, extra: list[float]) -> None:
    lo = min([float(t.l[idx].min())] + extra)
    hi = max([float(t.h[idx].max())] + extra)
    span = hi - lo
    ax.set_ylim(lo - span * 0.10, hi + span * 0.10)


def daily_panel(ax, sd: SymbolData, ctx, a: str, b: str, day_trades: pd.DataFrame,
                low_trades: pd.DataFrame, title: str) -> None:
    day = sd.tfs["1d"]
    ta, tb = pd.Timestamp(a, tz="UTC"), pd.Timestamp(b, tz="UTC")
    idx = window(day, ta, tb)
    x = candles(ax, day, idx)
    span = float(day.h[idx].max() - day.l[idx].min())
    for xi, i in zip(x, idx):
        if ctx.sharp[i] != 0 and ctx.tr_atr[i] >= VOL_MULT:
            y = day.h[i] + span * 0.03 if ctx.sharp[i] == 1 else day.l[i] - span * 0.03
            ax.plot(xi, y, marker="D", color=BREAK, markersize=8,
                    markeredgecolor="white", markeredgewidth=1.0, zorder=6)
    last = _ts(int(day.close_ns[idx[-1]]))
    extra: list[float] = []
    sub = day_trades[(day_trades.entry_time >= ta) & (day_trades.entry_time < tb)]
    for n, (_, t) in enumerate(sub.iterrows()):
        draw_trade(ax, t, last, f"dag-retest: {nl(t['r_net'], 1)}R", n)
        extra += [v for _, p1, p2 in t["stops"] for v in (p1, p2)]
    sub = low_trades[(low_trades.entry_time >= ta) & (low_trades.entry_time < tb)]
    for n, (_, t) in enumerate(sub.iterrows()):
        d = int(t["dir"])
        ax.plot(t["entry_time"], t["entry"], marker="^" if d == 1 else "v", color=INK,
                markersize=8, markeredgecolor="white", markeredgewidth=1.0, zorder=6)
        off = 16 + 17 * (n % 4)
        label(ax, f"{nl(t['r_net'], 1)}R", (t["entry_time"], t["entry"]),
              -off - 6 if d == 1 else off, dx=(-14, 14)[n % 2])
    limits(ax, day, idx, extra)
    ax.set_xlim(x[0] - 24 * HOUR, last + 24 * HOUR)
    style(ax, title)


def zoom_panel(ax, sd: SymbolData, tf: str, t: pd.Series, title: str,
               before_h: int = 8, max_h: int = 62) -> None:
    e = sd.tfs[tf]
    a = t["entry_time"] - before_h * HOUR
    b = min(t["exit_time"] + 2 * HOUR, t["entry_time"] + max_h * HOUR)
    idx = window(e, a, b)
    x = candles(ax, e, idx)
    span = float(e.h[idx].max() - e.l[idx].min())
    for xi, i in zip(x, idx):  # the breakout this trade belongs to
        if e.close_ns[i] == t["break_ns"]:
            y = e.h[i] + span * 0.04 if t["dir"] == 1 else e.l[i] - span * 0.04
            ax.plot(xi, y, marker="D", color=BREAK, markersize=8, markeredgecolor="white",
                    markeredgewidth=1.0, zorder=6)
    last = _ts(int(e.close_ns[idx[-1]]))
    draw_trade(ax, t, last, f"instap {nl(t['entry'])}: {nl(t['r_net'], 1)}R")
    extra = [v for _, p1, p2 in t["stops"] for v in (p1, p2)]
    if not np.isnan(t["target"]):
        extra.append(float(t["target"]))
    limits(ax, e, idx, extra)
    ax.set_xlim(x[0] - (x[1] - x[0]), last + (x[1] - x[0]))
    style(ax, title)


def legend(fig, daily: bool, zoom: bool) -> None:
    h = [Patch(color=BAND, alpha=0.28, label="Band (EMA 34 / SMA 21) van de getoonde timeframe")]
    if daily:
        h.append(Line2D([], [], marker="D", color=BREAK, linestyle="", markersize=8,
                        label=("Boven: d" if zoom else "D")
                        + "agcandle gaat in één keer door de band en is groot (≥ 1,5 ATR)"))
    if zoom:
        h.append(Line2D([], [], marker="D", color=BREAK, linestyle="", markersize=8,
                        label="Onder: de 5m-doorbraak waar de trade bij hoort (hele candle voorbij de band)"
                        if daily else "De 5m-doorbraak waar de trade bij hoort (hele candle voorbij de band)"))
    h += [
        Line2D([], [], marker="^", color=INK, linestyle="", markersize=9, label="Instap long"),
        Line2D([], [], marker="v", color=INK, linestyle="", markersize=9, label="Instap short"),
        Line2D([], [], marker="X", color=INK, linestyle="", markersize=8, label="Uitstap (per helft)"),
        Line2D([], [], color=STOP, linewidth=2, label="Stop-loss eerste helft"),
        Line2D([], [], color=STOP, linewidth=1.6, linestyle=(0, (4, 2)),
               label="Stop-loss tweede helft (ruimer)"),
        Line2D([], [], color=INK, linewidth=1.2, linestyle=(0, (1, 2)),
               label="Doel (eerstvolgende bekende zone)"),
    ]
    fig.legend(handles=h, loc="lower center", ncol=3, frameon=False, fontsize=9, labelcolor=INK)


def reason_nl(t: pd.Series) -> str:
    return {"SL": "stop-loss geraakt", "BE": "stop op instapprijs geraakt", "TP": "doel geraakt",
            "TRAIL": "meeschuivende stop geraakt", "TRAIL2": "meeschuivende stop geraakt",
            "END": "nog open aan het eind van de data"}.get(str(t["reason"]), str(t["reason"]))


def main() -> None:
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    sd = load_symbol("data/binance", "BTCUSDT")
    ctx = day_ctx(sd.tfs["1d"])
    gate = build_gates(sd, ctx, "5m")["intra_hv"]
    tr5, _ = run_stream(sd, "5m", M, gate=gate, record=True)
    low = trades_frame(tr5)
    trd, _ = run_stream(sd, "1d", D_NOLIMIT, record=True)
    dayt = trades_frame(trd)

    def kind(t: pd.Series) -> str:
        return "long" if t["dir"] == 1 else "short"

    # 1 and 2: the two situations the user pointed at.
    for name, a, b, day0, what in (
        ("1_situatie_28-feb-2022", "2022-01-25", "2022-03-25", "2022-02-28",
         "28 feb 2022 (jouw foto 1)"),
        ("2_situatie_1-okt-2021", "2021-09-01", "2021-11-05", "2021-10-01",
         "1 okt 2021 (jouw foto 2)"),
    ):
        fig, (a1, a2) = plt.subplots(2, 1, figsize=(15, 12.5), dpi=150)
        daily_panel(a1, sd, ctx, a, b, dayt, low,
                    f"BTC dagkaart rond {what}. Driehoekjes = instappen van de bot op 5 minuten na "
                    "een grote doorbraak in één dagcandle; label = resultaat in R na kosten")
        first = low[low.entry_time >= pd.Timestamp(day0, tz="UTC")].iloc[0]
        zoom_panel(a2, sd, "5m", first,
                   f"Ingezoomd op 5 minuten: de eerste instap na die doorbraak ({kind(first)}, "
                   f"{first['entry_time']:%d-%m-%Y %H:%M} UTC). Einde: {reason_nl(first)}")
        legend(fig, daily=True, zoom=True)
        fig.tight_layout(rect=(0, 0.06, 1, 1))
        fig.savefig(out / f"{name}.png")
        plt.close(fig)

    # 3: most recent winner and most recent loser of the 5m setup.
    win, lose = low[low.r_net > 0.5].iloc[-1], low[low.r_net < -0.5].iloc[-1]
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(15, 12.5), dpi=150)
    for ax, t, word in ((a1, win, "Goed"), (a2, lose, "Slecht")):
        zoom_panel(ax, sd, "5m", t,
                   f"{word}: laatste {'winnende' if word == 'Goed' else 'verliezende'} 5m-trade na "
                   f"een grote dagdoorbraak ({kind(t)}, {t['entry_time']:%d-%m-%Y %H:%M} UTC). "
                   f"Einde: {reason_nl(t)}")
    legend(fig, daily=False, zoom=True)
    fig.tight_layout(rect=(0, 0.06, 1, 1))
    fig.savefig(out / "3_goed_en_slecht_5m.png")
    plt.close(fig)

    # 4: the most recent daily band-retest trades.
    fig, ax = plt.subplots(figsize=(15, 7.5), dpi=150)
    daily_panel(ax, sd, ctx, "2026-09-15", "2026-11-12", dayt, low.iloc[0:0],
                "BTC dagkaart, sep-nov 2026: de laatste trades van de bot op de retest van de dagband "
                "(zonder limiet van 12 candles); label = resultaat in R na kosten")
    legend(fig, daily=True, zoom=False)
    fig.tight_layout(rect=(0, 0.10, 1, 1))
    fig.savefig(out / "4_dag-retest_laatste_trades.png")
    plt.close(fig)

    cols = ["entry_time", "dir", "entry", "sl", "target", "target_kind", "exit_time", "reason", "r_net"]
    print(pd.concat([win.to_frame().T, lose.to_frame().T])[cols].to_string())
    print(dayt[dayt.entry_time >= "2026-08-25"][cols].to_string())


if __name__ == "__main__":
    main()

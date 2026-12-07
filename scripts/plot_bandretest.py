"""Draw candles, the band and the bot's band-retest trades for one symbol and period.

Usage:
    python scripts/plot_bandretest.py ETHUSDT 1h 2026-12-02 2026-12-06 out.png [breakout_mode]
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.bandretest.engine import Params, load_symbol, run_stream, trades_frame

INK, MUTED, GRID = "#191919", "#666666", "#e6e6e6"
UP, DOWN, BAND, STOP = "#00b894", "#ec4647", "#257de0", "#f47230"
BREAK = "#7b4fd6"
RULE = {"close": "", "full_candle": " (doorbraak = hele candle)",
        "full_body": " (doorbraak = hele body)"}
BREAK_LABEL = {
    "close": "Doorbraak: candle sluit aan de andere kant van de band",
    "full_candle": "Doorbraak: hele candle (met wicks) voorbij de band",
    "full_body": "Doorbraak: hele body van de candle voorbij de band",
}


def main() -> None:
    symbol, tf, start, end, out = sys.argv[1:6]
    mode = sys.argv[6] if len(sys.argv) > 6 else "close"
    sd = load_symbol("data/binance", symbol)
    e = sd.tfs[tf]
    trades, stats = run_stream(sd, tf, Params(breakout_mode=mode))
    df = trades_frame(trades)
    t0, t1 = pd.Timestamp(start, tz="UTC").value, pd.Timestamp(end, tz="UTC").value
    m = (e.open_ns >= t0) & (e.open_ns < t1)
    idx = np.nonzero(m)[0]
    x = pd.to_datetime(e.open_ns[idx], utc=True)
    width = (x[1] - x[0]) * 0.7

    fig, ax = plt.subplots(figsize=(15, 7.5), dpi=150)
    ax.fill_between(x, e.lower[idx], e.upper[idx], color=BAND, alpha=0.28, linewidth=0, zorder=1)
    for xi, i in zip(x, idx):
        col = UP if e.c[i] >= e.o[i] else DOWN
        ax.vlines(xi, e.l[i], e.h[i], color=col, linewidth=1, zorder=2)
        ax.bar(xi, abs(e.c[i] - e.o[i]) or e.c[i] * 1e-5, bottom=min(e.o[i], e.c[i]),
               width=width, color=col, linewidth=0, zorder=3)

    span = float(np.nanmax(e.h[idx]) - np.nanmin(e.l[idx]))
    brk = np.zeros(len(e.c), dtype=int)
    for j, b in stats["breakouts"]:
        brk[j] = b
    for xi, i in zip(x, idx):
        if brk[i] != 0:
            y = e.h[i] + span * 0.025 if brk[i] == 1 else e.l[i] - span * 0.025
            ax.plot(xi, y, marker="D", color=BREAK, markersize=7, markeredgecolor="white",
                    markeredgewidth=1.0, zorder=6)

    sub = df[(df["entry_ns"] >= t0) & (df["entry_ns"] < t1)] if not df.empty else df
    for n, (_, t) in enumerate(sub.iterrows(), start=1):
        d = int(t["dir"])
        ax.hlines(t["sl"], t["entry_time"], t["exit_time"], color=STOP, linewidth=2, zorder=4)
        ax.plot(t["entry_time"], t["entry"], marker="^" if d == 1 else "v", color=INK,
                markersize=11, markeredgecolor="white", markeredgewidth=1.2, zorder=6)
        ax.plot(t["exit_time"], t["exit_price"], marker="X", color=INK, markersize=9,
                markeredgecolor="white", markeredgewidth=1.0, zorder=6)
        ax.plot([t["entry_time"], t["exit_time"]], [t["entry"], t["exit_price"]],
                color=INK, linewidth=1, linestyle=":", zorder=5)
        # Short labels, staggered over four heights so neighbouring trades stay readable.
        off = 20 + 15 * (n % 4)
        ax.annotate(f"{n}: {t['r_net']:+.1f}R", (t["entry_time"], t["entry"]),
                    xytext=(0, -off - 8 if d == 1 else off), textcoords="offset points",
                    ha="center", fontsize=8.5, color=INK,
                    arrowprops={"arrowstyle": "-", "color": MUTED, "linewidth": 0.6},
                    bbox={"boxstyle": "round,pad=0.2", "fc": "white", "ec": GRID}, zorder=7)

    ax.set_ylim(np.nanmin(e.l[idx]) - span * 0.06, np.nanmax(e.h[idx]) + span * 0.06)
    ax.set_title(f"{symbol} {tf} (Binance-perp): trades van de bot{RULE[mode]}, {start} t/m {end}. "
                 "Label = nummer en resultaat in R na kosten",
                 loc="left", fontsize=13, color=INK, pad=12)
    ax.grid(color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(GRID)
    ax.tick_params(colors=MUTED, labelsize=9)
    ax.legend(
        handles=[
            Patch(color=BAND, alpha=0.28, label="Band (EMA 34 / SMA 21)"),
            Line2D([], [], marker="D", color=BREAK, linestyle="", markersize=7,
                   label=BREAK_LABEL[mode]),
            Line2D([], [], marker="^", color=INK, linestyle="", markersize=9, label="Instap long"),
            Line2D([], [], marker="v", color=INK, linestyle="", markersize=9, label="Instap short"),
            Line2D([], [], marker="X", color=INK, linestyle="", markersize=8, label="Uitstap"),
            Line2D([], [], color=STOP, linewidth=2, label="Stop-loss bij instap"),
        ],
        loc="upper right", frameon=False, fontsize=9, labelcolor=INK,
    )
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(out)
    cols = ["entry_time", "dir", "entry", "sl", "sl_pct", "target", "exit_time", "reason", "r_net"]
    print(sub[cols].to_string() if not sub.empty else "geen trades")


if __name__ == "__main__":
    main()

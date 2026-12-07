"""Blind test: would you take or skip this band-retest trade?

Draws a fixed random sample of the bot's 1h trades as charts that stop at the moment of
entry. Coin, date and price are hidden (prices are shown as % from the entry price), so
the outcome cannot be recalled. The key with the outcomes is written to a separate file
that is not shown to the person doing the test.

The sample is deterministic (fixed seed, fixed data), so the key can be rebuilt later.

Round 1 shows the 1h and 4h chart in one picture. Round 2 uses other trades and shows
15m, 1h, 4h, 1d and 1w separately, each with the candle that is still forming at the
moment of entry (built from 5m candles up to the fill).

Usage:
    python scripts/research/blind_test.py make  --out <dir> [--round 2]
    python scripts/research/blind_test.py score --out <dir> NSNNS...  # N = nemen, S = skippen
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.run_bandretest_backtest import VARIANTS
from src.bandretest.engine import load_symbol, run_stream, trades_frame

SYMBOLS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "ZECUSDT", "ADAUSDT",
    "DOGEUSDT", "LINKUSDT", "LTCUSDT", "AVAXUSDT", "DOTUSDT", "BCHUSDT", "TRXUSDT",
]  # fmt: skip
VARIANT, TF, CONTEXT_TF = "fc_two_step_touch_flip_sl2%", "1h", "4h"
SEED, N_CHARTS = 20261207, 100
BARS = {TF: 150, CONTEXT_TF: 120}
INK, MUTED, GRID = "#191919", "#666666", "#e6e6e6"
UP, DOWN, BAND, STOP = "#00b894", "#ec4647", "#257de0", "#f47230"


def _trades(symbol: str) -> pd.DataFrame:
    sd = load_symbol("data/binance", symbol)
    trades, _ = run_stream(sd, TF, VARIANTS[VARIANT])
    df = trades_frame(trades)
    df["symbol"] = symbol
    return df


def sample(round_no: int = 1) -> pd.DataFrame:
    with ProcessPoolExecutor(max_workers=4) as pool:
        df = pd.concat(list(pool.map(_trades, SYMBOLS)), ignore_index=True)
    df = df[df["reason"] != "EOD"].sort_values(["entry_ns", "symbol"]).reset_index(drop=True)
    pick = np.random.default_rng(SEED).choice(len(df), size=N_CHARTS, replace=False)
    if round_no == 2:  # other trades than round 1
        rest = np.setdiff1d(np.arange(len(df)), pick)
        pick = np.random.default_rng(SEED + 1).choice(rest, size=N_CHARTS, replace=False)
    out = df.iloc[pick].reset_index(drop=True)
    out.insert(0, "chart", np.arange(1, N_CHARTS + 1))
    return out


# Round 2: timeframe -> (candles shown, candles per tick, tick label unit, unit size in candles, title)
ROUND2 = {
    "15m": (150, 48, "u", 4, "15 minuten, laatste 37 uur"),
    "1h": (150, 24, "d", 24, "1 uur, laatste 6 dagen"),
    "4h": (120, 30, "d", 6, "4 uur, laatste 20 dagen"),
    "1d": (120, 30, "d", 1, "Daily, laatste 4 maanden"),
    "1w": (80, 13, "w", 1, "Weekly, laatste anderhalf jaar"),
}


def _pct_label(v: float) -> str:
    if abs(v) < 1e-6:
        return "0%"
    return f"{v:+.4g}%".replace("-", "−").replace(".", ",")


LOG_TICKS = [-95, -90, -80, -65, -50, -30, 0, 50, 100, 200, 400, 900, 1900, 3900]


def draw_tf(row: pd.Series, sd, tf: str, path: Path) -> None:
    """One timeframe up to the fill, including the candle that is still forming."""
    n, per_tick, unit, per_unit, title = ROUND2[tf]
    e, x5 = sd.tfs[tf], sd.tfs["5m"]
    d, entry, sl, t_fill = (
        int(row["dir"]),
        float(row["entry"]),
        float(row["sl"]),
        int(row["entry_ns"]),
    )
    last = int(np.searchsorted(e.close_ns, t_fill, "right") - 1)
    idx = np.arange(max(0, last - n + 1), last + 1)
    x = idx - last
    pct = lambda v: 100 * (np.asarray(v) / entry - 1)
    # Forming candle: 5m candles from the close of the last closed candle up to the fill.
    a = int(np.searchsorted(x5.open_ns, e.close_ns[last], "left"))
    b = int(np.searchsorted(x5.open_ns, t_fill, "left"))
    f_open = float(x5.o[a]) if a <= b else entry
    f_high = max([entry, f_open, *x5.h[a:b].tolist()])
    f_low = min([entry, f_open, *x5.l[a:b].tolist()])
    o = np.append(pct(e.o[idx]), pct(f_open))
    h = np.append(pct(e.h[idx]), pct(f_high))
    lo = np.append(pct(e.l[idx]), pct(f_low))
    c = np.append(pct(e.c[idx]), 0.0)
    xs = np.append(x, 1)
    # Wide price ranges (daily, weekly) are drawn on a log scale so recent candles stay readable.
    log = tf in ("1d", "1w") and (100 + h.max()) / (100 + lo.min()) > 2.5

    def sc(v):
        v = np.asarray(v, dtype=float)
        return 1 + v / 100 if log else v

    o, h, lo, c = sc(o), sc(h), sc(lo), sc(c)
    band_lo, band_up, zero = sc(pct(e.lower[idx])), sc(pct(e.upper[idx])), float(sc(0.0))

    fig, ax = plt.subplots(figsize=(9, 5.6), dpi=100)
    if log:
        ax.set_yscale("log")
    ax.fill_between(x, band_lo, band_up, color=BAND, alpha=0.22, lw=0)
    ax.plot(x, band_up, color=BAND, lw=0.9)
    ax.plot(x, band_lo, color=BAND, lw=0.9)
    up = c >= o
    for m, col in ((up, UP), (~up, DOWN)):
        ax.vlines(xs[m], lo[m], h[m], color=col, lw=0.8)
        body = np.where(np.abs(c[m] - o[m]) < 1e-9, 0.0002 if log else 0.02, c[m] - o[m])
        ax.bar(xs[m], body, bottom=o[m], width=0.7, color=col, lw=0)
    if log:
        lo_, hi_ = ax.get_ylim()
        ax.set_yticks([1 + t / 100 for t in LOG_TICKS if lo_ <= 1 + t / 100 <= hi_])
        ax.minorticks_off()
    right = n * 0.17
    ax.set_xlim(x[0] - 1, right)
    ticks = np.arange(0, x[0] - 1, -per_tick)
    ax.set_xticks(ticks)
    ax.set_xticklabels(["instap" if t == 0 else f"−{abs(t) // per_unit}{unit}" for t in ticks])
    ax.hlines([zero], 2, right, color=INK, lw=1, ls=(0, (4, 3)))
    ax.plot(
        [5],
        [zero],
        marker="^" if d == 1 else "v",
        ms=13,
        color=UP if d == 1 else DOWN,
        mec="white",
        mew=1.5,
    )
    name = "LONG" if d == 1 else "SHORT"
    ax.annotate(f"{name} instap", (right, zero), xytext=(-2, 5), textcoords="offset points",
                ha="right", va="bottom", fontsize=10, color=INK, weight="bold")  # fmt: skip
    if tf in ("15m", "1h", "4h"):
        stop_pct = 100 * (sl / entry - 1)
        ax.hlines([stop_pct], 2, right, color=STOP, lw=1, ls=(0, (4, 3)))
        ax.annotate(f"stop {stop_pct:+.1f}%".replace("-", "−").replace(".", ","), (right, stop_pct),
                    xytext=(-2, 5), textcoords="offset points", ha="right", va="bottom", fontsize=9.5, color=INK)  # fmt: skip
        lo_, hi_ = ax.get_ylim()
        ax.set_ylim(min(lo_, stop_pct - 0.8), max(hi_, stop_pct + 0.8))
    ax.set_title(title, loc="left", fontsize=11, color=INK, pad=6)
    ax.grid(axis="y", color=GRID, lw=0.8)
    ax.set_axisbelow(True)
    for sp in ("top", "right", "left"):
        ax.spines[sp].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.tick_params(colors=MUTED, length=0, labelsize=9)
    ax.yaxis.set_major_formatter(lambda v, _: _pct_label((v - 1) * 100 if log else v))
    fig.savefig(path, bbox_inches="tight", pad_inches=0.15, facecolor="white")
    plt.close(fig)


def _panel(
    ax, e, last: int, n: int, entry: float, title: str, per_day: int, tick_days: int
) -> None:
    idx = np.arange(max(0, last - n + 1), last + 1)
    x = idx - last  # 0 = last closed candle before the entry
    pct = lambda v: 100 * (v / entry - 1)
    o, h, lo, c = pct(e.o[idx]), pct(e.h[idx]), pct(e.l[idx]), pct(e.c[idx])
    up = c >= o
    ax.fill_between(x, pct(e.lower[idx]), pct(e.upper[idx]), color=BAND, alpha=0.22, lw=0)
    ax.plot(x, pct(e.upper[idx]), color=BAND, lw=0.9)
    ax.plot(x, pct(e.lower[idx]), color=BAND, lw=0.9)
    for m, col in ((up, UP), (~up, DOWN)):
        ax.vlines(x[m], lo[m], h[m], color=col, lw=0.8)
        body = np.where(np.abs(c[m] - o[m]) < 1e-9, 0.02, c[m] - o[m])
        ax.bar(x[m], body, bottom=o[m], width=0.7, color=col, lw=0)
    ax.set_xlim(x[0] - 1, n * 0.17)
    ticks = np.arange(0, x[0] - 1, -per_day * tick_days)
    ax.set_xticks(ticks)
    ax.set_xticklabels(["instap" if t == 0 else f"−{abs(t) // per_day}d" for t in ticks])
    ax.set_title(title, loc="left", fontsize=11, color=INK, pad=6)
    ax.grid(axis="y", color=GRID, lw=0.8)
    ax.set_axisbelow(True)
    for sp in ("top", "right", "left"):
        ax.spines[sp].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.tick_params(colors=MUTED, length=0, labelsize=9)
    ax.yaxis.set_major_formatter(lambda v, _: _pct_label(v))


def draw(row: pd.Series, sd, path: Path) -> None:
    fig, axes = plt.subplots(
        2, 1, figsize=(9, 9.6), dpi=110, gridspec_kw={"height_ratios": [3, 2], "hspace": 0.22}
    )
    d, entry, sl = int(row["dir"]), float(row["entry"]), float(row["sl"])
    for ax, tf, title, per_day, tick_days in (
        (axes[0], TF, "1 uur, laatste 6 dagen", 24, 1),
        (axes[1], CONTEXT_TF, "4 uur, laatste 20 dagen", 6, 5),
    ):
        e = sd.tfs[tf]
        last = int(np.searchsorted(e.close_ns, int(row["entry_ns"]), "right") - 1)
        _panel(ax, e, last, BARS[tf], entry, title, per_day, tick_days)
        if tf == TF and last + 1 < len(e.o):
            # The candle in which the order fills: only its open and the fill are known.
            o_next = 100 * (e.o[last + 1] / entry - 1)
            ax.bar([1], [0 - o_next], bottom=[o_next], width=0.7, color="#9a9a9a", lw=0)
    ax = axes[0]
    stop_pct = 100 * (sl / entry - 1)
    right = ax.get_xlim()[1]
    ax.hlines([0], 1, right, color=INK, lw=1, ls=(0, (4, 3)))
    ax.hlines([stop_pct], 1, right, color=STOP, lw=1, ls=(0, (4, 3)))
    ax.plot(
        [4.5],
        [0],
        marker="^" if d == 1 else "v",
        ms=13,
        color=UP if d == 1 else DOWN,
        mec="white",
        mew=1.5,
    )
    name = "LONG" if d == 1 else "SHORT"
    ax.annotate(f"{name} instap", (right, 0), xytext=(-2, 5), textcoords="offset points",
                ha="right", va="bottom", fontsize=10, color=INK, weight="bold")  # fmt: skip
    ax.annotate(f"stop {stop_pct:+.1f}%".replace("-", "−").replace(".", ","), (right, stop_pct), xytext=(-2, 5),
                textcoords="offset points", ha="right", va="bottom", fontsize=9.5, color=INK)  # fmt: skip
    lo_, hi_ = ax.get_ylim()
    ax.set_ylim(min(lo_, stop_pct - 0.8), max(hi_, stop_pct + 0.8))
    fig.savefig(path, bbox_inches="tight", pad_inches=0.15, facecolor="white")
    plt.close(fig)


def make(out: Path, round_no: int = 1) -> None:
    out.mkdir(parents=True, exist_ok=True)
    s = sample(round_no)
    for symbol, g in s.groupby("symbol"):
        sd = load_symbol("data/binance", symbol)
        for _, row in g.iterrows():
            if round_no == 1:
                draw(row, sd, out / f"c{int(row['chart']):03d}.png")
            else:
                for tf in ROUND2:
                    draw_tf(row, sd, tf, out / f"c{int(row['chart']):03d}_{tf}.png")
    cols = ["chart", "symbol", "entry_time", "dir", "entry", "sl", "reason", "r_net"]
    s[cols].to_csv(out / "key.csv", index=False)
    name = "blind_test_page.html" if round_no == 1 else "blind_test_page2.html"
    page = Path(__file__).with_name(name)
    (out / "index.html").write_text(page.read_text().replace("__N__", str(len(s))))
    if round_no == 2:  # ten charts per data file, one record per line
        for blk in range(0, len(s), 10):
            recs = []
            for n in range(blk + 1, min(blk + 10, len(s)) + 1):
                img = {
                    tf: base64.b64encode((out / f"c{n:03d}_{tf}.png").read_bytes()).decode()
                    for tf in ROUND2
                }
                recs.append(json.dumps({"n": n, "img": img}))
            (out / f"d{blk // 10}.json").write_text("[\n" + ",\n".join(recs) + "\n]\n")
    print(f"{len(s)} grafieken en key.csv in {out}")


def score(out: Path, answers: str) -> None:
    key = pd.read_csv(out / "key.csv")
    a = [ch for ch in answers.upper() if ch in "NS"]
    k = key.iloc[: len(a)].copy()
    k["keuze"] = ["nemen" if ch == "N" else "skippen" for ch in a]
    k["winst"] = k["r_net"] > 0
    tab = k.groupby("keuze")["r_net"].agg(aantal="count", gemiddeld_R="mean", totaal_R="sum")
    tab["winst%"] = 100 * k.groupby("keuze")["winst"].mean()
    tab["marge_R"] = 1.96 * k.groupby("keuze")["r_net"].std(ddof=1) / np.sqrt(tab["aantal"])
    print(tab.round(2).to_string())
    print(f"Alle {len(k)} trades: {k['r_net'].mean():+.2f} R gemiddeld")
    k.to_csv(out / "scored.csv", index=False)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["make", "score"])
    ap.add_argument("answers", nargs="?", default="")
    ap.add_argument("--out", required=True)
    ap.add_argument("--round", type=int, choices=[1, 2], default=1)
    a = ap.parse_args()
    make(Path(a.out), a.round) if a.cmd == "make" else score(Path(a.out), a.answers)


if __name__ == "__main__":
    main()

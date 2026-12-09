"""Example charts for BTC and ETH, to check by eye whether the bot trades as intended.

Every figure has a wide chart on top (where are we) and a close-up below (the trade itself).
Under each title stand the exact times and prices, so the trade can be looked up on
TradingView (symbol BTCUSDT.P / ETHUSDT.P on Binance, time zone UTC).

Figures (picked by a fixed rule: the situation the user pointed at, or the most recent):

* a_/b_ : a large daily candle through the band in one go, entry on 5 minutes;
* c_    : first return to a local top or bottom of the daily chart (trade against the move,
          as written in the strategy; the result of going with the break is given as text);
* d_    : a trade whose target was a weekly support/resistance zone.

Usage:
    python scripts/research/plot_setup_examples.py OUT_DIR
"""

from __future__ import annotations

import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.lines import Line2D
from matplotlib.patches import Patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.plot_bandretest import BAND, BREAK, DOWN, GRID, INK, MUTED, STOP, UP, _step, _ts
from scripts.research.btc_setup_score import (
    M,
    _swing_trades,
    build_gates,
    day_ctx,
)
from src.bandretest.engine import SymbolData, TFData, _levels, load_symbol, run_stream, trades_frame

HOUR, DAY = pd.Timedelta(hours=1), pd.Timedelta(days=1)
ZONE = "#d6408a"  # weekly support/resistance zone
LOCAL = ZoneInfo("Europe/Brussels")
DAYS = ["ma", "di", "wo", "do", "vr", "za", "zo"]
MONTHS = ["jan", "feb", "mrt", "apr", "mei", "jun", "jul", "aug", "sep", "okt", "nov", "dec"]


def nl(v: float, dec: int = 0) -> str:
    return f"{v:,.{dec}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def px(v: float) -> str:
    return nl(v, 0 if v >= 10000 else 1)


def day_txt(t: pd.Timestamp, year: bool = True) -> str:
    return f"{DAYS[t.weekday()]} {t.day} {MONTHS[t.month - 1]}" + (f" {t.year}" if year else "")


def when(t: pd.Timestamp) -> str:
    """Date and time in UTC, with Belgian/Dutch clock time in brackets."""
    return f"{day_txt(t)} {t:%H:%M} UTC ({t.tz_convert(LOCAL):%H:%M} BE/NL)"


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


def style(ax, title: str, info: str = "") -> None:
    ax.set_title(title + ("\n" + info if info else ""), loc="left", fontsize=11.5, color=INK,
                 pad=10, linespacing=1.5)
    ax.grid(color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(GRID)
    ax.tick_params(colors=MUTED, labelsize=9)
    ax.yaxis.set_major_formatter(lambda v, _: nl(v))


def time_axis(ax, a: pd.Timestamp, b: pd.Timestamp) -> None:
    """Ticks that can be read back on TradingView: dates, and clock times in UTC."""
    span = b - a
    if span <= 6 * DAY:  # intraday: clock times, the date under every midnight
        step = 3 if span <= 36 * HOUR else 6 if span <= 84 * HOUR else 12
        ax.xaxis.set_major_locator(mdates.HourLocator(byhour=range(0, 24, step), tz="UTC"))

        def fmt(v: float, _: int) -> str:
            t = pd.Timestamp(mdates.num2date(v))
            return f"{t:%H:%M}" + (f"\n{day_txt(t, year=False)}" if t.hour == 0 else "")

        ax.xaxis.set_major_formatter(fmt)
        ax.set_xlabel("Tijd in UTC", fontsize=9, color=MUTED)
    elif span <= 24 * DAY:  # a few days of hourly candles: every day named
        ax.xaxis.set_major_locator(mdates.DayLocator(interval=1 if span <= 12 * DAY else 2, tz="UTC"))
        ax.xaxis.set_major_formatter(
            lambda v, _: "00:00\n" + day_txt(pd.Timestamp(mdates.num2date(v)), year=False))
        ax.set_xlabel(f"Tijd in UTC; jaar {a.year}", fontsize=9, color=MUTED)
    elif span <= 260 * DAY:  # daily chart: every Monday, a small tick per day
        every = 1 if span <= 80 * DAY else 2 if span <= 150 * DAY else 4
        ax.xaxis.set_major_locator(mdates.WeekdayLocator(byweekday=mdates.MO, interval=every, tz="UTC"))
        ax.xaxis.set_minor_locator(mdates.DayLocator(tz="UTC"))
        ax.xaxis.set_major_formatter(
            lambda v, _: day_txt(pd.Timestamp(mdates.num2date(v)), year=False))
        ax.tick_params(axis="x", which="minor", length=3, color=GRID)
        ax.set_xlabel(f"Elk streepje is één dag; jaar {a.year}" + (f"–{b.year}" if b.year != a.year else ""),
                      fontsize=9, color=MUTED)
    else:  # weekly chart
        ax.xaxis.set_major_locator(mdates.MonthLocator(interval=3, tz="UTC"))
        ax.xaxis.set_major_formatter(
            lambda v, _: f"{MONTHS[mdates.num2date(v).month - 1]} {mdates.num2date(v).year}")


def tag(ax, text: str, xy, dx: int, dy: int, ha: str = "center") -> None:
    ax.annotate(text, xy, xytext=(dx, dy), textcoords="offset points", ha=ha, fontsize=8.5,
                color=INK, arrowprops={"arrowstyle": "-", "color": MUTED, "linewidth": 0.6},
                bbox={"boxstyle": "round,pad=0.2", "fc": "white", "ec": GRID}, zorder=8)


def span_day(ax, day0: pd.Timestamp, text: str, color: str = BREAK) -> None:
    """Shade one UTC day from top to bottom and name it at the top of the chart."""
    ax.axvspan(day0, day0 + DAY, color=color, alpha=0.13, linewidth=0, zorder=0)
    ax.annotate(text, (day0 + DAY / 2, 1.0), xycoords=("data", "axes fraction"), xytext=(0, -4),
                textcoords="offset points", ha="center", va="top", fontsize=9, color=INK,
                bbox={"boxstyle": "round,pad=0.25", "fc": "white", "ec": color}, zorder=8)


def window(t: TFData, a: pd.Timestamp, b: pd.Timestamp) -> np.ndarray:
    return np.nonzero((t.open_ns >= a.value) & (t.open_ns < b.value))[0]


def limits(ax, t: TFData, idx: np.ndarray, extra: list[float]) -> None:
    lo = min([float(t.l[idx].min())] + extra)
    hi = max([float(t.h[idx].max())] + extra)
    ax.set_ylim(lo - (hi - lo) * 0.08, hi + (hi - lo) * 0.16)


def exit_parts(t: dict, two_step: bool | str) -> list[tuple[str, int, float]]:
    """(name, time, price) per exit; two halves that leave together are one exit."""
    ex = t["exits"]
    if two_step == "ladder":  # profit ladder: name each part by its share of the position
        return [(f"{round(fr * 100)}%", ns, p) for ns, p, fr in ex]
    if not two_step or (len(ex) == 2 and ex[0][0] == ex[1][0]):
        return [("hele positie", ex[-1][0], ex[-1][1])]
    return [(f"helft {n}", ns, p) for n, (ns, p, _) in enumerate(ex, start=1)]


def stamp(t: pd.Timestamp) -> str:
    return f"{day_txt(t, year=False)} {t:%H:%M} UTC"


def draw_trade(ax, t: dict, last: pd.Timestamp, two_step: bool | str, detail: bool = True) -> list[float]:
    """Entry, target, the stop(s) as they moved and the exits, each with its own label.

    ``detail=False`` draws only the entry and the exits (for the overview chart).
    """
    d = int(t["dir"])
    entry_t, end = t["entry_time"], min(t["exit_time"], last)
    ladder = two_step == "ladder"  # one stop for the whole position, several profit-takes
    first_exit = min(_ts(t["exits"][0][0]), last) if two_step and not ladder else end
    if detail:
        xs, ys = _step([(a, b) for a, b, _ in t["stops"]], first_exit)
        ax.step(xs, ys, where="post", color=STOP, linewidth=2, zorder=4)
        tag(ax, "stop helft 1" if two_step and not ladder else "stop", (xs[0], ys[0]), 8, -16 * d, ha="left")
        if two_step and not ladder:
            xs2, ys2 = _step([(a, c) for a, _, c in t["stops"]], end)
            ax.step(xs2, ys2, where="post", color=STOP, linewidth=1.6, linestyle=(0, (4, 2)), zorder=4)
            tag(ax, "stop helft 2", (xs2[-1], ys2[-1]), -8, -18 * d, ha="right")
        if not np.isnan(t["target"]):
            ax.hlines(t["target"], entry_t, first_exit, color=INK, linewidth=1.2,
                      linestyle=(0, (1, 2)), zorder=4)
            tag(ax, f"doel {px(t['target'])}", (entry_t, t["target"]), -8, 14 * d, ha="right")
    ax.plot(entry_t, t["entry"], marker="^" if d == 1 else "v", color=INK, markersize=12,
            markeredgecolor="white", markeredgewidth=1.2, zorder=7)
    ax.axvline(entry_t, color=INK, linewidth=0.8, linestyle=(0, (2, 3)), zorder=1)
    tag(ax, f"instap {'long' if d == 1 else 'short'} {px(t['entry'])}\n{stamp(entry_t)}",
        (entry_t, t["entry"]), -60, -40 * d)
    for i, (name, ns, p_out) in enumerate(exit_parts(t, two_step)):
        if _ts(ns) <= last:
            ax.plot(_ts(ns), p_out, marker="X", color=INK, markersize=10, markeredgecolor="white",
                    markeredgewidth=1.0, zorder=7)
            # Ladder: the profit-takes can lie minutes apart, so each label gets its own corner.
            dx, dy = ((-75, 44), (70, 74), (80, -46))[i % 3] if ladder else (60, 34)
            tag(ax, f"{name} uit {px(p_out)}\n{stamp(_ts(ns))}", (_ts(ns), p_out), dx, dy * d)
    if not detail:
        return []
    out = [v for _, a, b in t["stops"] for v in (a, b)]
    return out + ([float(t["target"])] if not np.isnan(t["target"]) else [])


def trade_info(t: dict, two_step: bool | str) -> str:
    parts = [f"Instap {'long' if t['dir'] == 1 else 'short'}: {when(t['entry_time'])} op {px(t['entry'])}",
             f"stop {px(t['sl'])}"]
    if not np.isnan(t["target"]):
        parts.append(f"doel {px(t['target'])}")
    outs = [f"{name} uit: {stamp(_ts(ns))} op {px(p)}" for name, ns, p in exit_parts(t, two_step)]
    return " · ".join(parts) + "\n" + " · ".join(outs) + f" · resultaat {nl(t['r_net'], 1)} R na kosten"


def legend(fig, items: list[str]) -> None:
    lib = {
        "band": Patch(color=BAND, alpha=0.28, label="Band (EMA 34 / SMA 21) van de getoonde timeframe"),
        "dayband": Patch(color=MUTED, alpha=0.18, label="Band van de dagkaart (onder: ter vergelijking)"),
        "break": Patch(color=BREAK, alpha=0.13, label="Doorbraakdag: grote dagcandle gaat in één keer door de band"),
        "break_any": Patch(color=BREAK, alpha=0.13, label="Doorbraakdag: dagcandle sluit aan de andere kant van de band"),
        "zone": Patch(color=ZONE, alpha=0.22, label="Weekzone (steun/weerstand uit de weekkaart)"),
        "level": Line2D([], [], color=BREAK, linewidth=1.6, label="Niveau van de lokale top of bodem"),
        "entry": Line2D([], [], marker="^", color=INK, linestyle="", markersize=9, label="Instap (▲ long, ▼ short)"),
        "exit": Line2D([], [], marker="X", color=INK, linestyle="", markersize=8, label="Uitstap"),
        "stop": Line2D([], [], color=STOP, linewidth=2, label="Stop-loss (helft 1)"),
        "stop_all": Line2D([], [], color=STOP, linewidth=2, label="Stop-loss (hele positie)"),
        "stop1": Line2D([], [], color=STOP, linewidth=2, label="Stop-loss"),
        "stop2": Line2D([], [], color=STOP, linewidth=1.6, linestyle=(0, (4, 2)), label="Stop-loss helft 2 (aparte, ruimere stop)"),
        "target": Line2D([], [], color=INK, linewidth=1.2, linestyle=(0, (1, 2)), label="Doel"),
        "mid": Line2D([], [], color=MUTED, linewidth=1.0, linestyle=(0, (4, 2)), label="Midden van de band"),
    }
    fig.legend(handles=[lib[i] for i in items], loc="lower center", ncol=3, frameon=False,
               fontsize=9, labelcolor=INK)


def save(fig, out: Path, name: str, items: list[str]) -> None:
    legend(fig, items)
    fig.tight_layout(rect=(0, 0.07, 1, 1))
    fig.savefig(out / f"{name}.png")
    plt.close(fig)
    print("  ", name)


def zoom_range(entry: pd.Timestamp, exit_: pd.Timestamp, anchor: pd.Timestamp | None,
               before_h: int = 10, max_h: int = 62) -> tuple[pd.Timestamp, pd.Timestamp]:
    a = entry - before_h * HOUR
    if anchor is not None and entry - anchor <= 40 * HOUR:
        a = anchor  # start at 00:00 of the breakout day, so the same day is visible in both charts
    return a, min(exit_ + 3 * HOUR, entry + max_h * HOUR)


# ------------------------------------------------------------------ a/b: daily break -> 5m entry


def fig_break(sd: SymbolData, ctx, t: dict, out: Path, name: str, head: str) -> None:
    day, e = sd.tfs["1d"], sd.tfs["5m"]
    d = int(t["dir"])
    li = int(np.searchsorted(day.close_ns, t["entry_ns"], side="right") - 1)
    bi = li + 1 if ctx.raw[li] == -d else int(ctx.last_sharp[li])  # the breakout day
    day0 = _ts(int(day.open_ns[bi]))
    near = t["entry_time"] - day0 <= 40 * HOUR  # breakout day and trade fit in one 5m chart
    if near:
        fig, (a1, a3, a2) = plt.subplots(3, 1, figsize=(15, 19), dpi=150)
    else:
        fig, (a1, a2) = plt.subplots(2, 1, figsize=(15, 13), dpi=150)

    idx = window(day, day0 - 30 * DAY, day0 + 26 * DAY)
    x = candles(a1, day, idx)
    span_day(a1, day0, f"doorbraakdag\n{day_txt(day0)}")
    a1.plot(t["entry_time"], t["entry"], marker="^" if d == 1 else "v", color=INK, markersize=11,
            markeredgecolor="white", markeredgewidth=1.2, zorder=7)
    tag(a1, f"instap op 5m\n{day_txt(t['entry_time'], year=False)} {t['entry_time']:%H:%M} UTC",
        (t["entry_time"], t["entry"]), 60, -30 * d, ha="left")
    limits(a1, day, idx, [])
    a1.set_xlim(x[0] - DAY, x[-1] + DAY)
    time_axis(a1, x[0], x[-1])
    style(a1, f"{head}: dagkaart {sd.symbol} (Binance-perp). De gekleurde strook is de dag waarop de "
              "candle in één keer door de band ging")

    if near:  # the breakout day and the day(s) after it on 5 minutes
        za, zb = zoom_range(t["entry_time"], t["exit_time"], day0)
        idx = window(e, za, zb)
        x = candles(a3, e, idx)
        last = _ts(int(e.close_ns[idx[-1]]))
        span_day(a3, day0, f"zelfde doorbraakdag: {day_txt(day0, year=False)} (00:00–24:00 UTC)")
        # Band of the daily chart as it stood after each closed day, for comparison.
        for k in range(int(np.searchsorted(day.close_ns, za.value, side="right") - 1), len(day.c)):
            s0, s1 = _ts(int(day.close_ns[k])), _ts(int(day.close_ns[k])) + DAY
            if s0 >= zb:
                break
            a3.fill_between([max(s0, za), min(s1, zb)], day.lower[k], day.upper[k], color=MUTED,
                            alpha=0.18, linewidth=0, zorder=0)
        draw_trade(a3, t, last, two_step=True, detail=False)
        limits(a3, e, idx, [])
        a3.set_xlim(za - HOUR / 2, last + HOUR / 2)
        time_axis(a3, za, zb)
        style(a3, "Dezelfde dag op 5 minuten: de prijs gaat door de band van de dagkaart (grijze strook); "
                  "daarna de instap op de retest van de 5m-band")

    za, zb = zoom_range(t["entry_time"], t["exit_time"], None, before_h=6)
    idx = window(e, za, zb)
    x = candles(a2, e, idx)
    last = _ts(int(e.close_ns[idx[-1]]))
    extra = draw_trade(a2, t, last, two_step=True)
    limits(a2, e, idx, extra)
    a2.set_xlim(za - HOUR / 4, last + HOUR / 4)
    time_axis(a2, za, zb)
    style(a2, "De trade zelf op 5 minuten. De positie wordt in twee helften gesloten; elke helft "
              "heeft een eigen stop",
          trade_info(t, True)
          + ("" if near else f"\nDoorbraakdag: {day_txt(day0)} (zie de strook in de dagkaart)"))
    save(fig, out, name, ["band", "break", "dayband", "entry", "exit", "target", "stop", "stop2"])


# ------------------------------------------------------------------ c: local top / bottom


def fig_swing(sd: SymbolData, ctx, fade: pd.Series, brk: pd.Series, out: Path, name: str) -> None:
    day, e = sd.tfs["1d"], sd.tfs["15m"]
    is_high, level = bool(fade["is_high"]), float(fade["level"])
    word = "top" if is_high else "bodem"
    conf = _ts(int(fade["confirmed_ns"]))
    ci = int(np.searchsorted(day.close_ns, conf.value))
    arr = day.h if is_high else day.l
    si = max(i for i in range(max(0, ci - 200), ci + 1) if arr[i] == level)  # candle of the swing
    swing_day = _ts(int(day.open_ns[si]))
    entry_t = fade["entry_time"]
    exit_t = _ts(int(fade["exit_ns_t2"]))
    t = {"dir": int(fade["dir"]), "entry_time": entry_t, "entry": float(fade["entry"]),
         "sl": float(fade["sl"]), "target": float(fade["tp_t2"]), "exit_time": exit_t,
         "stops": [(entry_t.value, float(fade["sl"]), float(fade["sl"]))],
         "exits": [(int(fade["exit_ns_t2"]), float(fade["exit_px_t2"]), 1.0)],
         "r_net": float(fade["r_t2"])}
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(15, 13), dpi=150)

    idx = window(day, swing_day - 25 * DAY, max(entry_t, exit_t) + 12 * DAY)
    x = candles(a1, day, idx)
    a1.hlines(level, swing_day + DAY / 2, entry_t, color=BREAK, linewidth=1.6, zorder=5)
    a1.plot(swing_day + DAY / 2, level, marker="D", color=BREAK, markersize=9,
            markeredgecolor="white", markeredgewidth=1.0, zorder=7)
    up = 1 if is_high else -1
    tag(a1, f"lokale {word} {px(level)}\n{day_txt(swing_day)}", (swing_day + DAY / 2, level), 0, 30 * up)
    tag(a1, f"bevestigd op dagslot\n{day_txt(conf - DAY, year=False)}", (conf - DAY / 2, level), 0, -34 * up)
    a1.plot(entry_t, level, marker="^" if t["dir"] == 1 else "v", color=INK, markersize=11,
            markeredgecolor="white", markeredgewidth=1.2, zorder=7)
    tag(a1, f"prijs terug op het niveau\n{day_txt(entry_t, year=False)} {entry_t:%H:%M} UTC",
        (entry_t, level), 0, 34 * up)
    limits(a1, day, idx, [])
    a1.set_xlim(x[0] - DAY, x[-1] + DAY)
    time_axis(a1, x[0], x[-1])
    style(a1, f"Lokale {word} op de dagkaart van {sd.symbol} (Binance-perp): de lijn is het niveau, "
              "de proef hieronder wacht\nop de eerste terugkeer. LET OP: dit is een TEST, geen trade van jouw strategie")

    za, zb = zoom_range(entry_t, exit_t, None, before_h=30, max_h=110)
    idx = window(e, za, zb)
    x = candles(a2, e, idx)
    last = _ts(int(e.close_ns[idx[-1]]))
    a2.axhline(level, color=BREAK, linewidth=1.6, zorder=4)
    extra = draw_trade(a2, t, last, two_step=False)
    limits(a2, e, idx, extra)
    a2.set_xlim(za - HOUR, last + HOUR)
    time_axis(a2, za, zb)
    style(a2, f"TEST op 15 minuten (de bot handelt dit niet): instap tegen de beweging in op het niveau "
              f"({'short op de top' if is_high else 'long op de bodem'}), stop 0,5 ATR, doel 2R",
          trade_info(t, False) + f"\nMeegaan met de doorbraak op hetzelfde moment gaf "
          f"{nl(float(brk['r_t2']), 1)} R")
    save(fig, out, name, ["band", "level", "entry", "exit", "target", "stop1"])


# ------------------------------------------------------------------ d: weekly zone as target


def fig_zone(sd: SymbolData, tf: str, t: dict, zone: tuple[float, float], out: Path, name: str) -> None:
    week, e = sd.tfs["1w"], sd.tfs[tf]
    entry_t = t["entry_time"]
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(15, 13), dpi=150)
    idx = window(week, entry_t - 560 * DAY, entry_t + 120 * DAY)
    x = candles(a1, week, idx)
    a1.axhspan(zone[0], zone[1], color=ZONE, alpha=0.22, linewidth=0, zorder=1)
    a1.plot(entry_t, t["entry"], marker="^" if t["dir"] == 1 else "v", color=INK, markersize=11,
            markeredgecolor="white", markeredgewidth=1.2, zorder=7)
    tag(a1, f"trade op {tf}\n{day_txt(entry_t)}", (entry_t, t["entry"]), 0, -34 * int(t["dir"]))
    limits(a1, week, idx, list(zone))
    a1.set_xlim(x[0] - 7 * DAY, x[-1] + 7 * DAY)
    time_axis(a1, x[0], x[-1])
    style(a1, f"Weekkaart {sd.symbol} (Binance-perp): de roze strook is de weekzone "
              f"{px(zone[0])}–{px(zone[1])} die de bot uit eerdere weektoppen en -bodems heeft afgeleid")

    za, zb = entry_t - 60 * HOUR, min(t["exit_time"] + 12 * HOUR, entry_t + 16 * DAY)
    idx = window(e, za, zb)
    x = candles(a2, e, idx)
    last = _ts(int(e.close_ns[idx[-1]]))
    a2.axhspan(zone[0], zone[1], color=ZONE, alpha=0.22, linewidth=0, zorder=1)
    extra = draw_trade(a2, t, last, two_step=True)
    limits(a2, e, idx, extra + list(zone))
    a2.set_xlim(za - 2 * HOUR, last + 2 * HOUR)
    time_axis(a2, za, zb)
    style(a2, f"Ingezoomd op {tf}: de trade met de rand van de weekzone als doel",
          trade_info(t, True))
    save(fig, out, name, ["band", "zone", "entry", "exit", "target", "stop", "stop2"])


def main() -> None:
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("[abcd]*_*.png"):  # only this script's own figures
        old.unlink()
    for symbol in ("BTCUSDT", "ETHUSDT"):
        coin = symbol[:3]
        print(symbol)
        sd = load_symbol("data/binance", symbol)
        ctx = day_ctx(sd.tfs["1d"])
        gate = build_gates(sd, ctx, "5m")["intra_big"]
        low = trades_frame(run_stream(sd, "5m", M, gate=gate, record=True)[0])

        def first_after(day: str, low: pd.DataFrame = low) -> dict:
            return low[low.entry_time >= pd.Timestamp(day, tz="UTC")].iloc[0].to_dict()

        if symbol == "BTCUSDT":
            fig_break(sd, ctx, first_after("2022-02-28"), out, "a1_BTC_jouw_foto_1_28-feb-2022",
                      "Jouw foto 1")
            fig_break(sd, ctx, first_after("2021-10-01"), out, "a2_BTC_jouw_foto_2_1-okt-2021",
                      "Jouw foto 2")
        fig_break(sd, ctx, low[low.r_net > 0.5].iloc[-1].to_dict(), out,
                  f"b1_{coin}_laatste_winnende_5m", "Laatste winnende trade")
        fig_break(sd, ctx, low[low.r_net < -0.5].iloc[-1].to_dict(), out,
                  f"b2_{coin}_laatste_verliezende_5m", "Laatste verliezende trade")

        sw = _swing_trades(("data/binance", symbol))
        sw = sw[(sw.levels == "zigzag 2 ATR") & (sw.stop == "0.5 ATR")]
        # Levels that were touched again within 150 days, so swing and return fit in one chart.
        sw = sw[sw.entry_time.astype("int64") - sw.confirmed_ns <= 150 * DAY.value]
        for is_high, word in ((True, "top"), (False, "bodem")):
            fade = sw[(sw["mode"] == "fade") & (sw.is_high == is_high)].sort_values("entry_time").iloc[-1]
            brk = sw[(sw["mode"] == "break") & (sw.level == fade.level)
                     & (sw.entry_time == fade.entry_time)].iloc[0]
            fig_swing(sd, ctx, fade, brk, out, f"c_{coin}_laatste_lokale_{word}")

        h1 = trades_frame(run_stream(sd, "1h", M, record=True)[0])
        zt = h1[h1.target_kind == "zone_1w"]
        hit = zt[[abs(ex[0][1] - tg) < 1e-6 * tg for ex, tg in zip(zt.exits, zt.target)]]
        t = hit.iloc[-1].to_dict()
        zlo, zhi = _levels(sd, M)[2].active(int(t["entry_ns"]))
        k = int(np.argmin(np.abs((zlo if t["dir"] == 1 else zhi) - t["target"])))
        fig_zone(sd, "1h", t, (float(zlo[k]), float(zhi[k])), out, f"d_{coin}_weekzone_als_doel_1h")
        print(f"   weekzone als doel op 1h: {len(zt)} trades, {len(hit)} keer bereikt, "
              f"gemiddeld {zt.r_net.mean():+.2f} R")


if __name__ == "__main__":
    main()

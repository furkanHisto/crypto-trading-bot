"""Test of the "daily first" band strategy (docs/STRATEGIE.md, section "Dagkaart eerst").

The written strategy has six parts. Each is tested on its own:

  daily   Band-retest with the daily chart as entry timeframe (breakout through the daily
          band, entry on the retest), with a few stop/exit choices and a raw grid of fixed
          stop and target distances.
  sharp   "The daily crosses the band in one or two candles -> look for the entry on a lower
          timeframe": lower-timeframe band-retest trades in the first days after such a
          crossing, in its direction, against all other trades.
  chop    "Daily sideways inside the band -> no trade": the daily trades split by how
          sideways the daily chart was at the entry.
  pivots  "Open a position when a local top or bottom is reached again": fade the first
          return to an unbroken daily or weekly top/bottom, fixed stop and targets.

Usage:
    python scripts/research/daily_band_strategy.py daily --out trades_daily.csv
    python scripts/research/daily_band_strategy.py chop --trades trades_daily.csv
    python scripts/research/daily_band_strategy.py sharp --trades a.csv b.csv
    python scripts/research/daily_band_strategy.py pivots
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

from src.bandretest.data import load_funding, load_klines
from src.bandretest.engine import (
    Params,
    SymbolData,
    build_tf,
    load_symbol,
    resample,
    resample_weekly,
    run_stream,
    trades_frame,
)
from src.bandretest.levels import find_pivots

FIRST6 = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "ZECUSDT"]
OTHER8 = ["ADAUSDT", "DOGEUSDT", "LINKUSDT", "LTCUSDT", "AVAXUSDT", "DOTUSDT", "BCHUSDT", "TRXUSDT"]
SYMBOLS = FIRST6 + OTHER8
EXCLUDE = {"XAUUSDT", "XAGUSDT"}


def universe(data_dir: str, name: str) -> list[str]:
    """ "14": the coins with 5m history. "65": every other coin in the data folder (15m history)."""
    if name == "14":
        return SYMBOLS
    return sorted(
        d.name
        for d in Path(data_dir).iterdir()
        if d.name not in EXCLUDE and d.name not in SYMBOLS and (d / "15m.parquet").exists()
    )


def load_coarse(data_dir: str, symbol: str) -> SymbolData:
    """Like ``load_symbol`` for coins that only have 15m and 1d history.

    Orders are resolved on 15m candles instead of 5m (they sit in the "5m" slot the engine
    reads), 1h and 4h are built from the 15m candles. Coarser, so slightly more pessimistic.
    """
    m15 = load_klines(Path(data_dir), symbol, "15m")
    d1 = load_klines(Path(data_dir), symbol, "1d")
    tfs = {"5m": build_tf(m15, "15m"), "15m": build_tf(m15, "15m")}
    for tf in ("1h", "4h"):
        tfs[tf] = build_tf(resample(m15, tf), tf)
    tfs["1d"] = build_tf(d1, "1d")
    tfs["1w"] = build_tf(resample_weekly(d1), "1w")
    f = load_funding(Path(data_dir), symbol)
    fund_ns = f["time"].to_numpy(dtype=np.int64) * 1_000_000
    fund_cum = np.concatenate([[0.0], np.cumsum(f["rate"].to_numpy(dtype=np.float64))])
    return SymbolData(symbol=symbol, tfs=tfs, fund_ns=fund_ns, fund_cum=fund_cum)


# Daily entry: stop behind the far side of the daily band, at least 2% and at most 10% away.
# The filter "no trade inside the band of the higher timeframe" is off: the written strategy
# does not have it for the weekly band.
D = replace(
    Params(),
    breakout_mode="close",
    sl_min_pct=0.02,
    sl_max_pct=0.10,
    htf_inside_filter=False,
    zone_touch=True,
    two_step=True,
)
RAW = replace(
    D, two_step=False, zone_filter=False, min_rr=0.0, be_trigger_r=1e9, tp_fixed_only=True
)
DAILY_VARIANTS: dict[str, Params] = {
    "d_close": D,
    "d_close_flip": replace(D, zone_flip_filter=True),
    "d_fullcandle": replace(D, breakout_mode="full_candle"),
    "d_fullcandle_flip": replace(D, breakout_mode="full_candle", zone_flip_filter=True),
    "d_close_r2": replace(D, min_retest_no=2),
    "d_close_sl5%": replace(D, sl_min_pct=0.05, sl_max_pct=0.05),
    "d_close_simple": replace(D, two_step=False),
    **{f"raw_band_t{r:g}": replace(RAW, tp_r_cap=r) for r in (1.0, 2.0, 3.0)},
    **{
        f"raw_s{s:g}_t{r:g}": replace(RAW, sl_min_pct=s / 100, sl_max_pct=s / 100, tp_r_cap=r)
        for s in (3.0, 5.0)
        for r in (1.0, 2.0, 3.0)
    },
}


def clustered(d: pd.DataFrame, col: str = "r_net", draws: int = 5000) -> tuple[float, float]:
    """95% interval of the mean when whole entry months are resampled together."""
    m = d.groupby(d["entry_time"].dt.tz_localize(None).dt.to_period("M"))[col].agg(["sum", "count"])
    m = m.reindex(pd.period_range(m.index.min(), m.index.max(), freq="M"), fill_value=0)
    tot, cnt = m["sum"].to_numpy(), m["count"].to_numpy()
    pick = np.random.default_rng(1).integers(0, len(tot), (draws, len(tot)))
    means = tot[pick].sum(axis=1) / np.maximum(cnt[pick].sum(axis=1), 1)
    lo, hi = np.percentile(means, [2.5, 97.5])
    return float(lo), float(hi)


def line(d: pd.DataFrame, col: str = "r_net") -> str:
    if len(d) == 0:
        return "n=0"
    r = d[col]
    txt = f"n={len(d):5d}  win {100 * (r > 0).mean():3.0f}%  avg {r.mean():+.3f}R  sum {r.sum():+7.1f}R"
    if len(d) >= 30:
        lo, hi = clustered(d, col)
        txt += f"  95% {lo:+.2f}..{hi:+.2f}"
    return txt


def _run_daily(args: tuple[str, str, dict[str, Params], tuple[str, ...]]) -> pd.DataFrame:
    data_dir, symbol, variants, tfs = args
    has_5m = (Path(data_dir) / symbol / "5m.parquet").exists()
    sd = load_symbol(data_dir, symbol) if has_5m else load_coarse(data_dir, symbol)
    frames = []
    for name, p in variants.items():
        for tf in tfs:
            df = trades_frame(run_stream(sd, tf, p)[0])
            if not df.empty:
                df["variant"] = name
                frames.append(df)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def run_variants(
    data_dir: str, variants: dict[str, Params], tfs: tuple[str, ...], symbols: list[str] = SYMBOLS
) -> pd.DataFrame:
    with ProcessPoolExecutor(max_workers=4) as pool:
        frames = list(pool.map(_run_daily, [(data_dir, s, variants, tfs) for s in symbols]))
    return pd.concat(frames, ignore_index=True).sort_values("entry_ns").reset_index(drop=True)


def cmd_daily(a: argparse.Namespace) -> None:
    symbols = universe(a.data_dir, a.universe)
    df = run_variants(a.data_dir, DAILY_VARIANTS, ("1d",), symbols)
    if a.out:
        df.to_csv(a.out, index=False)
    print(
        f"Daily entry, {len(symbols)} coins, 2020-2026. R = result as a multiple of the risk per trade.\n"
    )
    for name in DAILY_VARIANTS:
        d = df[df["variant"] == name]
        print(
            f"{name:20s} {line(d)}  stop {100 * d['sl_pct'].mean():.1f}%  cost {d['cost_r'].mean():.3f}R"
        )
    for name in ("d_close", "d_fullcandle", "raw_band_t2", "raw_band_t3"):
        d = df[df["variant"] == name]
        yr = d["entry_time"].dt.year
        top = d["r_net"].nlargest(5).sum()
        print(f"\n{name}: the 5 best trades made {top:+.0f}R of {d['r_net'].sum():+.0f}R in total")
        print(f"\n--- {name}: breakdown ---")
        for label, sub in (
            ("6 first coins", d[d["symbol"].isin(FIRST6)]),
            ("8 other coins", d[d["symbol"].isin(OTHER8)]),
            ("2020-2021", d[yr <= 2021]),
            ("2022-2026", d[yr >= 2022]),
            ("2020-2022", d[yr <= 2022]),
            ("2023-2024", d[(yr >= 2023) & (yr <= 2024)]),
            ("2025-2026", d[yr >= 2025]),
            ("long", d[d["dir"] == 1]),
            ("short", d[d["dir"] == -1]),
            ("retest 1", d[d["retest_no"] == 1]),
            ("retest 2+", d[d["retest_no"] >= 2]),
        ):
            print(f"  {label:14s} {line(sub)}")
        print("  per exit reason:")
        print(d.groupby("reason")["r_net"].agg(["count", "mean", "sum"]).round(2).to_string())


def daily_context(data_dir: str, symbol: str) -> pd.DataFrame:
    """Per closed daily candle: how sideways the daily chart is, and band-crossing events."""
    d1 = load_klines(Path(data_dir), symbol, "1d")
    t = build_tf(d1, "1d")
    c, up, lo = t.c, t.upper, t.lower
    raw = np.where(c > up, 1, np.where(c < lo, -1, 0))
    s = pd.Series(raw)
    side = s.replace(0, np.nan).ffill().fillna(0)
    out = pd.DataFrame({"close_ns": t.close_ns})
    out["in_band20"] = (s == 0).rolling(20).mean()  # share of the last 20 closes inside the band
    out["flips40"] = (side != side.shift()).rolling(40).sum()  # band side changes in 40 days
    mid = pd.Series((up + lo) / 2)
    out["slope10"] = (mid / mid.shift(10) - 1).abs()  # how far the band itself moved in 10 days
    net = (pd.Series(c) - pd.Series(c).shift(20)).abs()
    path = pd.Series(c).diff().abs().rolling(20).sum()
    out["eff20"] = net / path  # 1 = straight line, 0 = pure back and forth
    # Sharp crossing: closed beyond the band today, closed on the other side 1 or 2 days ago.
    prev1, prev2 = s.shift(1), s.shift(2)
    out["sharp"] = np.where(
        (s == 1) & ((prev1 == -1) | (prev2 == -1)),
        1,
        np.where((s == -1) & ((prev1 == 1) | (prev2 == 1)), -1, 0),
    )
    out["side"] = side.to_numpy()
    return out


def cmd_chop(a: argparse.Namespace) -> None:
    df = pd.read_csv(a.trades, parse_dates=["entry_time"])
    df = df[df["variant"] == a.variant].copy()
    rows = []
    for sym, g in df.groupby("symbol"):
        ctx = daily_context(a.data_dir, sym)
        idx = (
            np.searchsorted(ctx["close_ns"].to_numpy(), g["entry_ns"].to_numpy(), side="right") - 1
        )
        rows.append(
            pd.concat([g.reset_index(drop=True), ctx.iloc[idx].reset_index(drop=True)], axis=1)
        )
    df = pd.concat(rows, ignore_index=True)
    print(f"Variant {a.variant}: daily trades split by how sideways the daily chart was at entry\n")
    for m, sideways_high in (
        ("in_band20", True),
        ("flips40", True),
        ("slope10", False),
        ("eff20", False),
    ):
        q = df[m].quantile([1 / 3, 2 / 3]).to_numpy()
        bucket = np.where(df[m] <= q[0], 0, np.where(df[m] <= q[1], 1, 2))
        names = ["low", "mid", "high"]
        print(
            f"{m} (sideways = {'high' if sideways_high else 'low'}); limits {q[0]:.3f} / {q[1]:.3f}"
        )
        for b in range(3):
            print(f"   {names[b]:5s} {line(df[bucket == b])}")


def cmd_sharp(a: argparse.Namespace) -> None:
    df = pd.concat(
        [pd.read_csv(f, parse_dates=["entry_time"]).assign(src=Path(f).stem) for f in a.trades],
        ignore_index=True,
    )
    if a.variant:
        df = df[df["variant"] == a.variant]
    day_ns = 86_400_000_000_000
    parts = []
    for sym, g in df.groupby("symbol"):
        ctx = daily_context(a.data_dir, sym)
        ev = ctx[ctx["sharp"] != 0]
        ev_ns, ev_dir = ev["close_ns"].to_numpy(), ev["sharp"].to_numpy()
        e = g["entry_ns"].to_numpy()
        k = np.searchsorted(ev_ns, e, side="right") - 1
        age = np.where(k >= 0, (e - ev_ns[np.maximum(k, 0)]) / day_ns, np.inf)
        same = np.where(k >= 0, ev_dir[np.maximum(k, 0)] == g["dir"].to_numpy(), False)
        i = np.searchsorted(ctx["close_ns"].to_numpy(), e, side="right") - 1
        g = g.assign(age=age, same=same, side1d=ctx["side"].to_numpy()[np.maximum(i, 0)])
        parts.append(g)
    df = pd.concat(parts, ignore_index=True)
    print(
        "Lower-timeframe trades after a sharp daily crossing (band crossed in 1-2 daily candles)\n"
    )
    for tf in sorted(df["tf"].unique(), key=lambda s: ("5m", "15m", "1h", "4h").index(s)):
        d = df[df["tf"] == tf]
        print(f"=== entry timeframe {tf} ===")
        print(f"  all trades                         {line(d)}")
        print(f"  with the daily band side           {line(d[d['side1d'] == d['dir']])}")
        for days in (3, 7):
            w = d[(d["age"] <= days) & d["same"]]
            print(f"  <= {days} days after sharp, same way    {line(w)}")
        print(f"  <= 7 days after sharp, against     {line(d[(d['age'] <= 7) & ~d['same']])}")
        print(f"  no sharp crossing in last 7 days   {line(d[d['age'] > 7])}")
        if df["src"].nunique() > 1:
            for src, g in d.groupby("src", sort=False):
                w = g[(g["age"] <= 7) & g["same"]]
                print(
                    f"    {src:22s} <= 7 days, same way: {line(w)}   | rest: {g[~((g['age'] <= 7) & g['same'])]['r_net'].mean():+.3f}R"
                )


def _first(arr: np.ndarray, at_least: bool, level: float, start: int, n: int) -> int:
    """First index in ``[start, n)`` where ``arr >= level`` (or ``<=``); ``n`` if there is none."""
    size = 2000
    while start < n:
        end = min(n, start + size)
        m = arr[start:end] >= level if at_least else arr[start:end] <= level
        if m.any():
            return start + int(np.argmax(m))
        start, size = end, size * 2
    return n


def _pivot_trades(args: tuple[str, str, str]) -> pd.DataFrame:
    """Trade the first return to an unbroken daily/weekly top or bottom; resolve on 5m candles
    (15m for coins without 5m history).

    mode "fade": limit order at the level against the move (short at a top, long at a bottom).
    mode "break": stop order at the level with the move (long through a top, short through a
    bottom); the entry pays the taker fee and slippage.

    Stop before target when both fall in one 5m candle; no target on the fill candle. On the
    fill candle the stop of a fade counts when the candle reaches it. For a break the candle
    comes from the stop side, so there the stop only counts when the candle closes beyond it.
    """
    data_dir, symbol, mode = args
    sign = -1 if mode == "fade" else 1
    entry_cost = 0.0002 if mode == "fade" else 0.0009
    exec_tf = "5m" if (Path(data_dir) / symbol / "5m.parquet").exists() else "15m"
    d1 = load_klines(Path(data_dir), symbol, "1d")
    f = load_funding(Path(data_dir), symbol)
    fund_ns = f["time"].to_numpy(dtype=np.int64) * 1_000_000
    fund_cum = np.concatenate([[0.0], np.cumsum(f["rate"].to_numpy(dtype=np.float64))])
    day = build_tf(d1, "1d")
    week = build_tf(resample_weekly(d1), "1w")
    x = build_tf(load_klines(Path(data_dir), symbol, exec_tf), exec_tf)
    nx = len(x.c)
    tr = np.maximum(
        day.h - day.l,
        np.maximum(np.abs(day.h - np.roll(day.c, 1)), np.abs(day.l - np.roll(day.c, 1))),
    )
    tr[0] = day.h[0] - day.l[0]
    atr = pd.Series(tr).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
    rows = []
    for name, t, n in (("1d", day, 5), ("1w", week, 3)):
        piv = find_pivots(t.h, t.l, t.c, t.close_ns, n, n)
        for price, is_high, t0, t1 in zip(
            piv.price, piv.is_high, piv.active_from_ns, piv.active_until_ns
        ):
            a = int(np.searchsorted(x.open_ns, t0, side="left"))
            b = int(np.searchsorted(x.open_ns, t1, side="left"))
            q0 = _first(x.h, True, price, a, b) if is_high else _first(x.l, False, price, a, b)
            if q0 >= b:
                continue
            d = sign if is_high else -sign
            di = np.searchsorted(day.close_ns, x.open_ns[q0], side="right") - 1
            wi = np.searchsorted(week.close_ns, x.open_ns[q0], side="right") - 1
            # A daily ATR under 0.5% of the price is a dead stretch (delisted, later relisted).
            if di < 20 or atr[di] < 0.005 * price:
                continue
            fill = float(price)
            if mode == "fade":  # a gap through the level fills at the open (better; kept as is)
                fill = max(fill, x.o[q0]) if d == -1 else min(fill, x.o[q0])
            else:  # stop order: a gap through the level fills at the open (worse)
                fill = max(fill, x.o[q0]) if d == 1 else min(fill, x.o[q0])
            for stop_mult in (0.5, 1.0):
                dist = stop_mult * atr[di]
                sl = fill - d * dist
                if mode == "fade":
                    hit0 = (x.l[q0] <= sl) if d == 1 else (x.h[q0] >= sl)
                else:
                    hit0 = (x.c[q0] <= sl) if d == 1 else (x.c[q0] >= sl)
                stop_arr, tp_arr = (x.l, x.h) if d == 1 else (x.h, x.l)
                qs = q0 if hit0 else _first(stop_arr, d == -1, sl, q0 + 1, nx)
                res = {}
                for r_mult in (1.0, 2.0, 3.0):
                    tp = fill + d * r_mult * dist
                    end = min(nx, qs + 1)
                    qt = _first(tp_arr, d == 1, tp, q0 + 1, end)
                    if qt < min(qs, end):
                        out_px, out_q, taker = tp, qt, False
                    elif qs < nx:
                        out_px, out_q, taker = sl, qs, True
                    else:
                        out_px, out_q, taker = float(x.c[-1]), nx - 1, True
                    cost = fill * entry_cost + out_px * (0.0009 if taker else 0.0002)
                    fa = np.searchsorted(fund_ns, x.open_ns[q0], side="right")
                    fb = np.searchsorted(fund_ns, x.close_ns[out_q], side="right")
                    funding = -d * fill * float(fund_cum[fb] - fund_cum[fa])
                    res[f"r_t{r_mult:g}"] = (d * (out_px - fill) - cost + funding) / dist
                rows.append(
                    {
                        "symbol": symbol,
                        "level_tf": name,
                        "dir": d,
                        "stop_atr": stop_mult,
                        "entry_time": pd.Timestamp(int(x.open_ns[q0]), tz="UTC"),
                        "sl_pct": dist / fill,
                        "side_1w": int(week.side[wi]) if wi >= 0 else 0,
                        "side_1d": int(day.side[di]),
                        **res,
                    }
                )
    return pd.DataFrame(rows)


def cmd_pivots(a: argparse.Namespace) -> None:
    with ProcessPoolExecutor(max_workers=4) as pool:
        df = pd.concat(
            pool.map(
                _pivot_trades, [(a.data_dir, s, a.mode) for s in universe(a.data_dir, a.universe)]
            ),
            ignore_index=True,
        )
    print(f"{df['symbol'].nunique()} coins")
    if a.out:
        df.to_csv(a.out, index=False)
    if a.mode == "fade":
        print(
            "Fade the first return to an unbroken local top/bottom (short at a top, long at a bottom)."
        )
        print("Limit order at the level, stop 0.5 or 1 daily ATR beyond it.")
    else:
        print(
            "Trade the break of an unbroken local top/bottom (long through a top, short through a"
        )
        print("bottom). Stop order at the level, stop 0.5 or 1 daily ATR behind it.")
    print("Fixed target, 5m candles, stop before target, fees, slippage and funding included.")
    print("Break-even win rates before costs: target 1R 50%, 2R 33%, 3R 25%.\n")
    for (tf, sm), d in df.groupby(["level_tf", "stop_atr"]):
        print(f"=== {tf} tops/bottoms, stop {sm:g} ATR (avg {100 * d['sl_pct'].mean():.1f}%) ===")
        for col in ("r_t1", "r_t2", "r_t3"):
            print(f"  target {col[3:]}R  all            {line(d, col)}")
        col = "r_t2"
        with_w = d[d["side_1w"] == d["dir"]]
        against_w = d[d["side_1w"] == -d["dir"]]
        print(f"  target 2R  with weekly    {line(with_w, col)}")
        print(f"  target 2R  against weekly {line(against_w, col)}")
        print(f"  target 2R  long           {line(d[d['dir'] == 1], col)}")
        print(f"  target 2R  short          {line(d[d['dir'] == -1], col)}")
        if a.universe == "14":
            print(f"  target 2R  6 first coins  {line(d[d['symbol'].isin(FIRST6)], col)}")
            print(f"  target 2R  8 other coins  {line(d[d['symbol'].isin(OTHER8)], col)}")
        yr = d["entry_time"].dt.year
        print(f"  target 2R  2020-2022      {line(d[yr <= 2022], col)}")
        print(f"  target 2R  2023-2026      {line(d[yr >= 2023], col)}")
        print(f"  target 3R  2020-2022      {line(d[yr <= 2022], 'r_t3')}")
        print(f"  target 3R  2023-2026      {line(d[yr >= 2023], 'r_t3')}")


def cmd_lower(a: argparse.Namespace) -> None:
    """Lower-timeframe entries (5m included) with the main settings, for the 'sharp' test."""
    main = replace(
        Params(),
        breakout_mode="full_candle",
        sl_min_pct=0.02,
        sl_max_pct=0.02,
        two_step=True,
        zone_touch=True,
        zone_flip_filter=True,
    )
    variants = {
        "main_sl2%": main,
        "main_sl0.5-1%": replace(main, sl_min_pct=0.005, sl_max_pct=0.01),
    }
    df = run_variants(a.data_dir, variants, tuple(a.tfs))
    df.to_csv(a.out, index=False)
    for name in variants:
        for tf in a.tfs:
            d = df[(df["variant"] == name) & (df["tf"] == tf)]
            print(f"{name:14s} {tf:4s} {line(d)}  cost {d['cost_r'].mean():.3f}R")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data/binance")
    ap.add_argument(
        "--universe",
        choices=["14", "65"],
        default="14",
        help="14 = coins with 5m history; 65 = the other coins (15m history)",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("daily")
    s.add_argument("--out", default=None)
    s = sub.add_parser("chop")
    s.add_argument("--trades", required=True)
    s.add_argument("--variant", default="d_close")
    s = sub.add_parser("sharp")
    s.add_argument("--trades", nargs="+", required=True)
    s.add_argument("--variant", default=None)
    s = sub.add_parser("pivots")
    s.add_argument("--mode", choices=["fade", "break"], default="fade")
    s.add_argument("--out", default=None)
    s = sub.add_parser("lower")
    s.add_argument("--tfs", nargs="+", default=["5m"])
    s.add_argument("--out", required=True)
    a = ap.parse_args()
    pd.set_option("display.width", 200)
    {
        "daily": cmd_daily,
        "chop": cmd_chop,
        "sharp": cmd_sharp,
        "pivots": cmd_pivots,
        "lower": cmd_lower,
    }[a.cmd](a)


if __name__ == "__main__":
    main()

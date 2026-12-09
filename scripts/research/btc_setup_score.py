"""Daily-first setups with a confluence score (second test round of 2026-12-07).

What the user asked to test, on BTC (the other 13 coins with 5m history serve as a control):

1. Daily band retest without the 12-candle limit: the setup stays alive until the daily band
   breaks the other way.
2. A daily candle that goes through the whole band in one candle ("one-candle break"): no
   trade on the daily retest, but band-retest entries on 5m, 15m and 1h in the direction of
   the break. Two ways to start looking: after the daily candle has closed, or during the day
   itself from the moment price is through the (live) band. "High volatility" = the break
   candle's range is at least ``VOL_MULT`` times the 14-day ATR.
3. Local tops and bottoms on the daily chart, found by the size of the move (zigzag) instead
   of by a fixed number of candles, traded three ways: fade at first touch, fade after a
   daily candle rejected the level, and break.
4. A confluence score per trade: one point per criterion that agrees with the trade, all
   known at entry, all equally weighted and fixed before looking at the results.

Usage:
    python scripts/research/btc_setup_score.py run --symbols BTCUSDT --out trades.csv
    python scripts/research/btc_setup_score.py report --trades trades.csv
    python scripts/research/btc_setup_score.py swings --symbols BTCUSDT --out swings.csv
    python scripts/research/btc_setup_score.py swings-report --trades swings.csv
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.research.daily_band_strategy import SYMBOLS, D, _first, line
from src.bandretest.engine import (
    Params,
    SymbolData,
    TFData,
    load_symbol,
    run_stream,
    trades_frame,
)
from src.bandretest.levels import PivotSet, find_pivots, find_swings, wilder_atr
from src.indicators.mwhalekiller import ta_ema_pine, ta_sma_pine

DATA_DIR = "data/binance"
DAY_NS = 86_400_000_000_000
WINDOW_DAYS = 5  # how long after a one-candle break the lower timeframes may enter
VOL_MULT = 1.5  # "high volatility": true range of the break candle >= this many ATR(14)
# A "really big" break candle (rule added after the user judged the 1.5 ATR days too small):
# the body is at least as large as the top 5% of daily bodies of the past year AND at least
# 1.5 times the 14-day ATR. Both limits are known before the day starts.
BIG_QUANTILE = 0.95
BIG_LOOKBACK = 365
BIG_ATR = 1.5
# "Only while it is still volatile": how long after the move became big the lower timeframes
# may enter, and what counts as "the market is still moving now". A normal 2-hour range is
# roughly 0.3 daily ATR (square root of 2/24), so 0.5 ATR is clearly more than normal.
HOUR_NS = 3_600_000_000_000
BIG_HOURS = 24
HOT_BARS = 24  # closed 5m candles: the last 2 hours
HOT_MULT = 0.5
LOWER_TFS = ("5m", "15m", "1h")

# Lower timeframes: the version checked out-of-sample (fixed 2% stop, exit in two steps).
M = replace(
    Params(),
    breakout_mode="full_candle",
    sl_min_pct=0.02,
    sl_max_pct=0.02,
    two_step=True,
    zone_touch=True,
    zone_flip_filter=True,
)
D_NOLIMIT = replace(D, retest_window=0)

CRITERIA = {
    "c_day": "dagband aan de goede kant",
    "c_week": "weekband aan de goede kant",
    "c_sharp": "doorbraak in 1 dagcandle (max 5 dagen oud)",
    "c_vol": "die doorbraakcandle was groot (>= 1,5 ATR)",
    "c_swing": "dagtop of -bodem vlak achter de instap",
    "c_room": "minstens 2R ruimte tot de eerste zone",
    "c_wfree": "weekband niet in de weg",
    "c_trend": "dagkaart niet zijwaarts",
}


def atr14(t: TFData) -> np.ndarray:
    """Wilder ATR(14); value ``i`` uses candles up to and including ``i``."""
    return wilder_atr(t.h, t.l, t.c, 14)


@dataclass
class DayCtx:
    """Per closed daily candle, everything the setups and the score need."""

    raw: np.ndarray  # +1 closed above the band, -1 below, 0 inside
    side: np.ndarray  # last close outside the band
    sharp: np.ndarray  # +1/-1: closed beyond the band, the candle before on the other side
    last_sharp: np.ndarray  # index of the latest one-candle break up to this candle, -1 if none
    tr_atr: np.ndarray  # true range of the candle / ATR(14) of the candle before
    big: np.ndarray  # the candle's body reached ``big_move`` of the day before
    big_move: np.ndarray  # price move that makes the NEXT day's candle "really big"
    atr: np.ndarray
    flips40: np.ndarray  # band side changes in the last 40 days
    ema: np.ndarray
    sma: np.ndarray


def day_ctx(day: TFData) -> DayCtx:
    c = pd.Series(day.c)
    raw = np.where(day.c > day.upper, 1, np.where(day.c < day.lower, -1, 0))
    prev = np.roll(raw, 1)
    prev[0] = 0
    sharp = np.where((raw != 0) & (prev == -raw), raw, 0)
    idx = np.where(sharp != 0, np.arange(len(raw)), -1)
    last_sharp = np.maximum.accumulate(idx)
    atr = atr14(day)
    pc = np.roll(day.c, 1)
    tr = np.maximum(day.h - day.l, np.maximum(np.abs(day.h - pc), np.abs(day.l - pc)))
    tr_atr = tr / np.roll(atr, 1)
    tr_atr[:15] = np.nan
    body = np.abs(day.c - day.o)
    q = (pd.Series(body / day.o).rolling(BIG_LOOKBACK, min_periods=120).quantile(BIG_QUANTILE)).to_numpy()
    big_move = np.maximum(q * day.c, BIG_ATR * atr)  # NaN during warm-up: never big
    big = body >= np.roll(big_move, 1)
    big[0] = False
    side = pd.Series(day.side)
    flips40 = (side != side.shift()).rolling(40).sum().to_numpy()
    return DayCtx(
        raw=raw,
        side=day.side.astype(int),
        sharp=sharp,
        last_sharp=last_sharp,
        tr_atr=tr_atr,
        big=big,
        big_move=big_move,
        atr=atr,
        flips40=flips40,
        ema=ta_ema_pine(c, 34).to_numpy(),
        sma=ta_sma_pine(c, 21).to_numpy(),
    )


def build_gates(sd: SymbolData, ctx: DayCtx, tf: str) -> dict[str, np.ndarray]:
    """Allowed direction per entry candle of ``tf`` for the one-candle-break setup.

    close_any  : from the close of the break candle for ``WINDOW_DAYS`` days, while the last
                 daily close outside the band is still on the break side.
    close_hv   : same, only when the break candle's true range was >= VOL_MULT ATR.
    intra_any  : close_any, plus the break day itself from the first 5m close beyond the live
                 daily band (yesterday closed on the other side).
    intra_hv   : close_hv, plus the break day from the first 5m close beyond the live band
                 at which the day's range so far is >= VOL_MULT ATR.
    close_big  : close_any, only when the break candle was "really big" (see BIG_QUANTILE).
    intra_big  : close_big, plus the break day from the first 5m close beyond the live band
                 at which the move since yesterday's close is already that big.
    big_24h    : only the first ``BIG_HOURS`` hours after that first 5m close (the moment the
                 move became "really big"); once a daily candle has closed since, its close
                 must still be on the break side. No trades in the quiet days after.
    big_hot    : intra_big, only while the market is still moving now: the range of the last
                 ``HOT_BARS`` closed 5m candles is >= ``HOT_MULT`` daily ATR.
    big_24h_hot: big_24h and that same "still moving" condition.
    """
    day, x, e = sd.tfs["1d"], sd.tfs["5m"], sd.tfs[tf]
    t = e.open_ns
    li = np.searchsorted(day.close_ns, t, side="right") - 1  # last closed daily candle
    lic = np.clip(li, 0, None)
    ls = ctx.last_sharp[lic]
    lsc = np.clip(ls, 0, None)
    d_sharp = ctx.sharp[lsc]
    recent = (li >= 0) & (ls >= 0) & (t - day.close_ns[lsc] < WINDOW_DAYS * DAY_NS)
    close_any = np.where(recent & (ctx.side[lic] == d_sharp), d_sharp, 0)
    close_hv = np.where(ctx.tr_atr[lsc] >= VOL_MULT, close_any, 0)
    close_big = np.where(ctx.big[lsc], close_any, 0)

    # Live daily band on every 5m close: yesterday's EMA/SMA updated with the current price.
    xl = np.searchsorted(day.close_ns, x.open_ns, side="right") - 1
    ok = xl >= 40
    xlc = np.clip(xl, 20, None)
    p = x.c
    live_e = ctx.ema[xlc] + (2.0 / 35.0) * (p - ctx.ema[xlc])
    live_s = ctx.sma[xlc] + (p - day.c[xlc - 20]) / 21.0
    up, lo = np.maximum(live_e, live_s), np.minimum(live_e, live_s)
    prev = ctx.raw[xlc]
    through = ok & (((prev == -1) & (p > up)) | ((prev == 1) & (p < lo)))
    g = pd.Series(xl)
    prev_c = day.c[xlc]
    run_hi = np.maximum(pd.Series(x.h).groupby(g).cummax().to_numpy(), prev_c)
    run_lo = np.minimum(pd.Series(x.l).groupby(g).cummin().to_numpy(), prev_c)
    big = (run_hi - run_lo) >= VOL_MULT * ctx.atr[xlc]
    open_any = pd.Series(through).groupby(g).cummax().to_numpy()
    open_hv = pd.Series(through & big).groupby(g).cummax().to_numpy()
    moved = (p - prev_c) * -prev >= ctx.big_move[xlc]  # NaN limit -> False
    open_big = pd.Series(through & moved).groupby(g).cummax().to_numpy()

    q = np.searchsorted(x.close_ns, t, side="right") - 1  # last 5m candle closed at the open
    qc = np.clip(q, 0, None)
    same_day = (q >= 0) & (xl[qc] == li)
    d_day = -ctx.raw[lic]
    intra_any = np.where(same_day & open_any[qc], d_day, 0)
    intra_hv = np.where(same_day & open_hv[qc], d_day, 0)
    intra_big = np.where(same_day & open_big[qc], d_day, 0)
    intra_big = np.where(intra_big != 0, intra_big, close_big)

    # The moment the move became big: the first such 5m close of a day, carried forward.
    trig = through & moved
    first = trig & (pd.Series(trig).groupby(g).cumsum().to_numpy() == 1)
    lf = np.maximum.accumulate(np.where(first, np.arange(len(p)), -1))[qc]
    lfc = np.clip(lf, 0, None)
    d_trig = -prev[lfc]
    fresh = (q >= 0) & (lf >= 0) & (t - x.close_ns[lfc] < BIG_HOURS * HOUR_NS)
    held = (li == xl[lfc]) | (ctx.side[lic] == d_trig)
    big_24h = np.where(fresh & held, d_trig, 0)
    rng = (pd.Series(x.h).rolling(HOT_BARS).max() - pd.Series(x.l).rolling(HOT_BARS).min()).to_numpy()
    hot = (q >= 0) & (rng[qc] >= HOT_MULT * ctx.atr[lic])  # NaN -> False
    return {
        "close_any": close_any,
        "close_hv": close_hv,
        "intra_any": np.where(intra_any != 0, intra_any, close_any),
        "intra_hv": np.where(intra_hv != 0, intra_hv, close_hv),
        "close_big": close_big,
        "intra_big": intra_big,
        "big_24h": big_24h,
        "big_hot": np.where(hot, intra_big, 0),
        "big_24h_hot": np.where(hot, big_24h, 0),
    }


def daily_swings(day: TFData, ctx: DayCtx, k: float = 2.0, *, expire: bool = True) -> PivotSet:
    return find_swings(day.h, day.l, day.c, day.close_ns, ctx.atr, k, expire_on_break=expire)


def tag(df: pd.DataFrame, sd: SymbolData, ctx: DayCtx) -> pd.DataFrame:
    """Add the score criteria (all known at entry) and the type of daily break to each trade."""
    day, week = sd.tfs["1d"], sd.tfs["1w"]
    sw = daily_swings(day, ctx, 2.0, expire=False)
    t = df["entry_ns"].to_numpy(dtype=np.int64)
    d = df["dir"].to_numpy(dtype=int)
    fill = df["entry"].to_numpy(dtype=float)
    dist = fill * df["sl_pct"].to_numpy(dtype=float)
    li = np.clip(np.searchsorted(day.close_ns, t, side="right") - 1, 0, None)
    wi = np.searchsorted(week.close_ns, t, side="right") - 1
    wic = np.clip(wi, 0, None)
    ls = ctx.last_sharp[li]
    lsc = np.clip(ls, 0, None)
    recent = (ls >= 0) & (t - day.close_ns[lsc] < WINDOW_DAYS * DAY_NS) & (ctx.sharp[lsc] == d)
    out = df.copy()
    out["c_day"] = ctx.side[li] == d
    out["c_week"] = (wi >= 0) & (week.side[wic] == d)
    out["c_sharp"] = recent
    out["c_vol"] = recent & (ctx.tr_atr[lsc] >= VOL_MULT)
    swing = np.zeros(len(df), dtype=bool)
    for i in range(len(df)):
        m = (sw.active_from_ns <= t[i]) & (sw.active_from_ns > t[i] - 365 * DAY_NS)
        back = (fill[i] - sw.price[m]) * d[i]  # > 0: the level lies behind the entry
        swing[i] = bool(((back >= 0) & (back <= 1.5 * dist[i])).any())
    out["c_swing"] = swing
    out["c_room"] = df["target_r"].isna() | (df["target_r"] >= 2.0)
    w_lo, w_up = week.lower[wic], week.upper[wic]
    inside = (w_lo <= fill) & (fill <= w_up)
    edge = np.where(d == 1, w_lo, w_up)
    ahead = ((edge - fill) * d > 0) & ((edge - fill) * d <= 2.0 * dist)
    out["c_wfree"] = (wi >= 0) & ~inside & ~ahead & ~np.isnan(w_lo)
    out["c_trend"] = ctx.flips40[li] <= 2
    out["score"] = out[list(CRITERIA)].sum(axis=1)
    # The daily break this trade belongs to (daily entries only).
    bi = np.clip(np.searchsorted(day.close_ns, df["break_ns"].to_numpy(dtype=np.int64)), 0, len(day.c) - 1)
    is_day = (df["tf"] == "1d").to_numpy()
    out["break_sharp"] = np.where(is_day, ctx.sharp[bi] == d, False)
    out["break_tr_atr"] = np.where(is_day, ctx.tr_atr[bi], np.nan)
    out["bars_since_break"] = np.where(is_day, (t - df["break_ns"].to_numpy(dtype=np.int64)) // DAY_NS + 1, -1)
    out["sharp_tr_atr"] = np.where(recent, ctx.tr_atr[lsc], np.nan)
    return out


def _run_symbol(args: tuple[str, str]) -> pd.DataFrame:
    data_dir, symbol = args
    sd = load_symbol(data_dir, symbol)
    ctx = day_ctx(sd.tfs["1d"])
    runs: list[tuple[str, str, Params, np.ndarray | None]] = [
        ("1d", "d_w12", D, None),
        ("1d", "d_nolimit", D_NOLIMIT, None),
        ("4h", "base", M, None),
    ]
    for tf in LOWER_TFS:
        runs.append((tf, "base", M, None))
        for name, gate in build_gates(sd, ctx, tf).items():
            runs.append((tf, name, M, gate))
    frames = []
    for tf, name, p, gate in runs:
        df = trades_frame(run_stream(sd, tf, p, gate=gate)[0])
        if not df.empty:
            df["variant"] = name
            frames.append(tag(df, sd, ctx))
    return pd.concat(frames, ignore_index=True)


def cmd_run(a: argparse.Namespace) -> None:
    symbols = SYMBOLS if a.symbols == "all" else a.symbols.split(",")
    with ProcessPoolExecutor(max_workers=4) as pool:
        frames = list(pool.map(_run_symbol, [(a.data, s) for s in symbols]))
    df = pd.concat(frames, ignore_index=True).sort_values("entry_ns").reset_index(drop=True)
    df.to_csv(a.out, index=False)
    print(f"{len(df)} trades -> {a.out}")


def _load(path: str) -> pd.DataFrame:
    df = pd.read_csv(path)
    df["entry_time"] = pd.to_datetime(df["entry_time"], utc=True)
    df["exit_time"] = pd.to_datetime(df["exit_time"], utc=True)
    return df


def _score_table(d: pd.DataFrame) -> None:
    for s, g in d.groupby("score"):
        print(f"  score {s}: {line(g)}")
    lo_half, hi_half = d[d["score"] <= d["score"].median()], d[d["score"] > d["score"].median()]
    print(f"  lage helft : {line(lo_half)}")
    print(f"  hoge helft : {line(hi_half)}")
    rho = d[["score", "r_net"]].corr(method="spearman").iloc[0, 1]
    print(f"  samenhang score-resultaat (Spearman): {rho:+.3f}")
    for c, label in CRITERIA.items():
        yes, no = d[d[c]], d[~d[c]]
        if len(yes) and len(no):
            print(
                f"  {label:44s} ja n={len(yes):5d} win {100 * (yes.r_net > 0).mean():3.0f}% "
                f"{yes.r_net.mean():+.3f}R | nee n={len(no):5d} win "
                f"{100 * (no.r_net > 0).mean():3.0f}% {no.r_net.mean():+.3f}R"
            )


def cmd_report(a: argparse.Namespace) -> None:
    df = _load(a.trades)
    groups = {"BTC": df[df["symbol"] == "BTCUSDT"], "13 andere munten": df[df["symbol"] != "BTCUSDT"]}
    for gname, g in groups.items():
        if g.empty:
            continue
        print(f"\n================ {gname} ================")
        print("\n1. Dagband-retest (instap op de dagkaart)")
        for v in ("d_w12", "d_nolimit"):
            print(f"  {v:10s} {line(g[(g.tf == '1d') & (g.variant == v)])}")
        dn = g[(g.tf == "1d") & (g.variant == "d_nolimit")]
        print(f"  na doorbraak in 1 candle : {line(dn[dn.break_sharp])}")
        print(f"  na gewone doorbraak      : {line(dn[~dn.break_sharp])}")
        print(f"  retest binnen 12 candles : {line(dn[dn.bars_since_break <= 12])}")
        print(f"  retest later dan 12      : {line(dn[dn.bars_since_break > 12])}")
        print("\n2. Doorbraak in 1 dagcandle -> instap op lagere timeframe")
        for tf in LOWER_TFS:
            for v in ("base", "close_any", "close_hv", "intra_any", "intra_hv"):
                print(f"  {tf:3s} {v:10s} {line(g[(g.tf == tf) & (g.variant == v)])}")
            ca = g[(g.tf == tf) & (g.variant == "close_any")]
            print(f"  {tf:3s} lage vol.  {line(ca[ca.sharp_tr_atr < VOL_MULT])}")
        print("\n3. Score (alle band-retest-trades: 5m, 15m, 1h, 4h, 1d zonder limiet)")
        pool = g[(g.variant == "base") | ((g.tf == "1d") & (g.variant == "d_nolimit"))]
        for label, sub in (
            ("alle timeframes", pool),
            ("5m/15m/1h", pool[pool.tf.isin(LOWER_TFS)]),
            ("4h/1d", pool[pool.tf.isin(("4h", "1d"))]),
        ):
            print(f" {label}: {line(sub)}")
            _score_table(sub)


# --------------------------------------------------------------------------- local tops/bottoms


def _resolve(x: TFData, q0: int, d: int, fill: float, dist: float, hit0: bool,
             entry_cost: float, fund_ns: np.ndarray, fund_cum: np.ndarray) -> dict[str, float]:
    """Result in R for targets of 1, 2 and 3 R; stop before target inside one candle."""
    nx = len(x.c)
    sl = fill - d * dist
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
        if r_mult == 2.0:
            res["sl"], res["tp_t2"] = sl, tp
            res["exit_ns_t2"], res["exit_px_t2"] = int(x.close_ns[out_q]), float(out_px)
    return res


def _swing_trades(args: tuple[str, str]) -> pd.DataFrame:
    """First return to a daily top/bottom, for three ways of finding them and three entries.

    fade    : limit order at the level against the move; stop 0.5 or 1 ATR beyond it.
    confirm : wait for the first daily candle that touches the level; trade against the move
              at the next daily open only if that candle closed back on the near side. Stop
              0.1 ATR beyond that candle's extreme (at least 0.25 ATR, skipped above 2 ATR).
    break   : stop order at the level with the move; stop 0.5 or 1 ATR behind it.
    """
    data_dir, symbol = args
    sd = load_symbol(data_dir, symbol)
    day, x = sd.tfs["1d"], sd.tfs["5m"]
    ctx = day_ctx(day)
    atr = ctx.atr
    sets = {
        "5 candles": find_pivots(day.h, day.l, day.c, day.close_ns, 5, 5),
        "zigzag 2 ATR": daily_swings(day, ctx, 2.0),
        "zigzag 3 ATR": daily_swings(day, ctx, 3.0),
    }
    rows = []
    for sname, piv in sets.items():
        for price, is_high, t0, t1 in zip(piv.price, piv.is_high, piv.active_from_ns, piv.active_until_ns):
            a = int(np.searchsorted(x.open_ns, t0, side="left"))
            b = int(np.searchsorted(x.open_ns, t1, side="left"))
            q0 = _first(x.h, True, price, a, b) if is_high else _first(x.l, False, price, a, b)
            if q0 >= b:
                continue
            di = int(np.searchsorted(day.close_ns, x.open_ns[q0], side="right") - 1)
            if di < 20 or np.isnan(atr[di]) or atr[di] < 0.005 * price:
                continue
            base = {"symbol": symbol, "levels": sname, "level": float(price), "is_high": bool(is_high),
                    "side_1d": int(ctx.side[di]), "confirmed_ns": int(t0)}
            for mode, sign, cost in (("fade", -1, 0.0002), ("break", 1, 0.0009)):
                d = sign if is_high else -sign
                fill = float(price)
                if mode == "fade":
                    fill = max(fill, x.o[q0]) if d == -1 else min(fill, x.o[q0])
                else:
                    fill = max(fill, x.o[q0]) if d == 1 else min(fill, x.o[q0])
                for stop_mult in (0.5, 1.0):
                    dist = stop_mult * atr[di]
                    sl = fill - d * dist
                    if mode == "fade":
                        hit0 = (x.l[q0] <= sl) if d == 1 else (x.h[q0] >= sl)
                    else:
                        hit0 = (x.c[q0] <= sl) if d == 1 else (x.c[q0] >= sl)
                    rows.append({**base, "mode": mode, "dir": d, "stop": f"{stop_mult:g} ATR",
                                 "entry_time": pd.Timestamp(int(x.open_ns[q0]), tz="UTC"),
                                 "entry": fill, "sl_pct": dist / fill,
                                 **_resolve(x, q0, d, fill, dist, hit0, cost, sd.fund_ns, sd.fund_cum)})
            # confirm: the daily candle that holds the first touch is candle di + 1
            dj = di + 1
            if dj >= len(day.c) - 1:
                continue
            rejected = day.c[dj] < price if is_high else day.c[dj] > price
            if not rejected:
                continue
            d = -1 if is_high else 1
            q1 = int(np.searchsorted(x.open_ns, day.close_ns[dj], side="left"))
            if q1 >= len(x.c):
                continue
            fill = float(x.o[q1])
            extreme = day.h[dj] if is_high else day.l[dj]
            dist = max((extreme - fill) * -d + 0.1 * atr[dj], 0.25 * atr[dj])
            if dist > 2.0 * atr[dj]:
                continue
            sl = fill - d * dist
            hit0 = (x.l[q1] <= sl) if d == 1 else (x.h[q1] >= sl)
            rows.append({**base, "mode": "confirm", "dir": d, "stop": "achter de candle",
                         "entry_time": pd.Timestamp(int(x.open_ns[q1]), tz="UTC"),
                         "entry": fill, "sl_pct": dist / fill,
                         **_resolve(x, q1, d, fill, dist, hit0, 0.0009, sd.fund_ns, sd.fund_cum)})
    return pd.DataFrame(rows)


def cmd_swings(a: argparse.Namespace) -> None:
    symbols = SYMBOLS if a.symbols == "all" else a.symbols.split(",")
    with ProcessPoolExecutor(max_workers=4) as pool:
        frames = list(pool.map(_swing_trades, [(a.data, s) for s in symbols]))
    df = pd.concat(frames, ignore_index=True).sort_values("entry_time").reset_index(drop=True)
    df.to_csv(a.out, index=False)
    print(f"{len(df)} trades -> {a.out}")


def cmd_swings_report(a: argparse.Namespace) -> None:
    df = pd.read_csv(a.trades)
    df["entry_time"] = pd.to_datetime(df["entry_time"], utc=True)
    for gname, g in (("BTC", df[df.symbol == "BTCUSDT"]), ("13 andere munten", df[df.symbol != "BTCUSDT"])):
        if g.empty:
            continue
        print(f"\n================ {gname} ================")
        for levels in ("5 candles", "zigzag 2 ATR", "zigzag 3 ATR"):
            for mode, stop in (("fade", "0.5 ATR"), ("fade", "1 ATR"), ("confirm", "achter de candle"),
                               ("break", "0.5 ATR"), ("break", "1 ATR")):
                s = g[(g.levels == levels) & (g["mode"] == mode) & (g.stop == stop)]
                for col in ("r_t2",):
                    print(f"  {levels:13s} {mode:8s} stop {stop:17s} doel 2R: {line(s, col)}")
            s = g[(g.levels == levels) & (g["mode"] == "confirm")]
            print(f"  {levels:13s} confirm  doel 1R: {line(s, 'r_t1')}")
            print(f"  {levels:13s} confirm  doel 3R: {line(s, 'r_t3')}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=DATA_DIR)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--symbols", default="BTCUSDT")
    r.add_argument("--out", required=True)
    r.set_defaults(fn=cmd_run)
    rep = sub.add_parser("report")
    rep.add_argument("--trades", required=True)
    rep.set_defaults(fn=cmd_report)
    s = sub.add_parser("swings")
    s.add_argument("--symbols", default="BTCUSDT")
    s.add_argument("--out", required=True)
    s.set_defaults(fn=cmd_swings)
    sr = sub.add_parser("swings-report")
    sr.add_argument("--trades", required=True)
    sr.set_defaults(fn=cmd_swings_report)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()

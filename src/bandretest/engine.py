"""Band-retest strategy: breakout through the MWhalekiller band, then entry on the retest.

Rules (see docs/STRATEGIE.md for the plain-language version):

1. Breakout  - a candle closes fully on the other side of the band. No entry on that candle.
2. Retest    - price comes back and touches the band: trade in the breakout direction.
               The first retest must come within ``retest_window`` candles, later retests
               within ``retest_window`` candles of the previous one. A new retest needs at
               least one candle in between that did not touch the band.
3. Invalid   - a candle closes fully on the opposite side: that is a new breakout the other way.
4. Stop      - just beyond the far side of the band, never further than ``sl_max_pct`` from entry.
5. Target    - nearest obstacle: band edge of a higher timeframe, unbroken local top/bottom
               (4h, 1d) or a weekly zone. No obstacle -> no fixed target, trailing stop only.
6. Stop mgmt - at +1R the stop moves to break-even, then trails the far side of the band.
7. Filters   - no trade while price sits inside the band of the higher timeframe; no longs
               right under a weekly zone, no shorts right above one.

Causality: every decision uses only candles that are already closed. A limit order for
candle ``j`` rests at the band value of candle ``j - 1``. Orders are resolved on 5m candles
with pessimistic ordering: stop-loss before take-profit, and on the fill candle of a limit
entry only the stop-loss can trigger.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from src.bandretest.data import load_funding, load_klines, tf_to_ns
from src.bandretest.levels import PivotSet, ZoneSet, find_pivots, weekly_zones
from src.indicators.mwhalekiller import compute_mwhalekiller

ENTRY_TFS = ("15m", "1h", "4h")
EXEC_TF = "5m"
TARGET_TFS = {"15m": ("1h", "4h", "1d"), "1h": ("4h", "1d"), "4h": ("1d",)}
_UNCONFIRMED = 3  # side marker: closed on the other side, no whole candle there yet
_INSIDE = 2  # side marker: last close was inside the band (inside_close_voids)
FILTER_TF = {"15m": "4h", "1h": "4h", "4h": "1d"}
CONFLUENCE_TF = {"15m": "1h", "1h": "4h", "4h": "1d"}


@dataclass(frozen=True)
class Params:
    # "touch": limit order at the band edge, filled the moment price touches it.
    # "close": a candle touches the band, then a candle closes outside it on the breakout
    #          side within ``confirm_max_bars`` candles (0 = the touching candle itself);
    #          market entry at the open of the next candle.
    # "close_in": only a candle that CLOSES inside the band counts as a retest (a wick alone
    #          does not); market entry at the open of the next candle.
    entry_mode: str = "touch"
    sl_buffer_pct: float = 0.001  # stop this far beyond the far side of the band
    sl_max_pct: float = 0.01  # stop never further than this from entry
    sl_min_pct: float = 0.0  # stop never closer than this to entry (0 = off)
    retest_window: int = 12
    max_retests: int = 3  # 0 = unlimited
    # True: price must first leave the band (one candle that does not touch it) after the
    # breakout before a touch counts as the first retest.
    first_retest_needs_gap: bool = False
    # What counts as a breakout:
    # "close": a candle closes on the other side of the band (it may cross it in one go).
    # "full_candle": a candle lies entirely beyond the band, wicks included. A candle that
    #          crosses the band is not a breakout; the first whole candle after it is.
    # "full_body": same, but only the body (open and close) must lie beyond the band.
    # In the two "full" modes a close on the wrong side of the band ends the setup.
    breakout_mode: str = "close"
    # Chop guard: a breakout only counts if price had been on the other side of the band
    # for at least this many candles since the previous breakout (0 = off).
    min_bars_prev_side: int = 0
    # True: a candle that closes inside the band ends the setup. The next candle that closes
    # outside the band, on either side, then counts as a new breakout.
    inside_close_voids: bool = False
    min_rr: float = 1.0  # skip when target is closer than this many R (0 = off)
    tp_mode: str = "full"  # "full" | "half_trail"
    # Fixed take-profit: the target is never further than this many R from the entry
    # (0 = off, the nearest obstacle is the only target).
    tp_r_cap: float = 0.0
    # Close half the position at this many R and move the stop to the entry; the other
    # half runs on to the target or the trailing stop (0 = off). Use with tp_mode "full".
    partial_r: float = 0.0
    be_trigger_r: float = 1.0
    trail_band: bool = True
    htf_inside_filter: bool = True
    zone_filter: bool = True
    zone_near_pct: float = 0.02
    zone_half_width_pct: float = 0.005
    zone_cluster_pct: float = 0.02  # weekly tops/bottoms this close together form one zone
    zone_min_touches: int = 2
    confirm_max_bars: int = 3  # close mode: bars allowed between touch and confirming close
    # Local top/bottom detection (bars on each side)
    pivot_4h: int = 10
    pivot_1d: int = 5
    pivot_1w: int = 3
    # Costs (BloFin VIP0 futures: maker 0.02%, taker 0.06%) + slippage on market/stop fills
    maker_fee: float = 0.0002
    taker_fee: float = 0.0006
    slippage: float = 0.0003


@dataclass
class TFData:
    tf: str
    open_ns: np.ndarray
    close_ns: np.ndarray
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    upper: np.ndarray
    lower: np.ndarray
    side: np.ndarray  # last full close side: +1 above band, -1 below, 0 unknown


@dataclass
class SymbolData:
    symbol: str
    tfs: dict[str, TFData]
    fund_ns: np.ndarray
    fund_cum: np.ndarray
    _levels: dict = field(default_factory=dict)

    def funding_sum(self, t0_ns: int, t1_ns: int) -> float:
        """Sum of funding rates with timestamp in ``(t0, t1]``."""
        if self.fund_ns.size == 0:
            return 0.0
        a = np.searchsorted(self.fund_ns, t0_ns, side="right")
        b = np.searchsorted(self.fund_ns, t1_ns, side="right")
        return float(self.fund_cum[b] - self.fund_cum[a])


def resample_weekly(d1: pd.DataFrame) -> pd.DataFrame:
    """Build Monday-00:00-UTC weekly candles from daily candles (complete weeks only)."""
    day = d1["open_time"].to_numpy(dtype=np.int64) // 86_400_000
    week = (day + 3) // 7  # 1970-01-05 was a Monday
    g = d1.assign(_w=week).groupby("_w", sort=True)
    out = pd.DataFrame(
        {
            "open_time": (g["_w"].first().to_numpy() * 7 - 3) * 86_400_000,
            "open": g["open"].first().to_numpy(),
            "high": g["high"].max().to_numpy(),
            "low": g["low"].min().to_numpy(),
            "close": g["close"].last().to_numpy(),
            "volume": g["volume"].sum().to_numpy(),
            "_n": g["open"].count().to_numpy(),
        }
    )
    return out[out["_n"] == 7].drop(columns="_n").reset_index(drop=True)


def build_tf(df: pd.DataFrame, tf: str) -> TFData:
    open_ns = df["open_time"].to_numpy(dtype=np.int64) * 1_000_000
    feat = compute_mwhalekiller(df[["close"]])
    upper = feat["band_upper"].to_numpy(dtype=np.float64)
    lower = feat["band_lower"].to_numpy(dtype=np.float64)
    c = df["close"].to_numpy(dtype=np.float64)
    raw = np.where(c > upper, 1, np.where(c < lower, -1, 0)).astype(np.int8)
    side = pd.Series(raw).replace(0, np.nan).ffill().fillna(0).to_numpy(dtype=np.int8)
    return TFData(
        tf=tf,
        open_ns=open_ns,
        close_ns=open_ns + tf_to_ns(tf),
        o=df["open"].to_numpy(dtype=np.float64),
        h=df["high"].to_numpy(dtype=np.float64),
        l=df["low"].to_numpy(dtype=np.float64),
        c=c,
        upper=upper,
        lower=lower,
        side=side,
    )


def load_symbol(data_dir: str | Path, symbol: str) -> SymbolData:
    tfs: dict[str, TFData] = {}
    for tf in ("5m", "15m", "1h", "4h", "1d"):
        tfs[tf] = build_tf(load_klines(Path(data_dir), symbol, tf), tf)
    tfs["1w"] = build_tf(resample_weekly(load_klines(Path(data_dir), symbol, "1d")), "1w")
    f = load_funding(Path(data_dir), symbol)
    fund_ns = f["time"].to_numpy(dtype=np.int64) * 1_000_000
    fund_cum = np.concatenate([[0.0], np.cumsum(f["rate"].to_numpy(dtype=np.float64))])
    return SymbolData(symbol=symbol, tfs=tfs, fund_ns=fund_ns, fund_cum=fund_cum)


def resample(df: pd.DataFrame, tf: str) -> pd.DataFrame:
    """Aggregate lower-timeframe candles into ``tf`` candles aligned to the UTC epoch."""
    ms = tf_to_ns(tf) // 1_000_000
    bucket = df["open_time"].to_numpy(dtype=np.int64) // ms
    g = df.assign(_b=bucket).groupby("_b", sort=True)
    return pd.DataFrame(
        {
            "open_time": g["_b"].first().to_numpy() * ms,
            "open": g["open"].first().to_numpy(),
            "high": g["high"].max().to_numpy(),
            "low": g["low"].min().to_numpy(),
            "close": g["close"].last().to_numpy(),
            "volume": g["volume"].sum().to_numpy(),
        }
    )


def symbol_from_5m(symbol: str, df5: pd.DataFrame, funding: pd.DataFrame | None = None) -> SymbolData:
    """Build every timeframe from 5m candles (used by tests and by live/paper runners)."""
    tfs = {"5m": build_tf(df5.reset_index(drop=True), "5m")}
    for tf in ("15m", "1h", "4h", "1d"):
        tfs[tf] = build_tf(resample(df5, tf), tf)
    tfs["1w"] = build_tf(resample_weekly(resample(df5, "1d")), "1w")
    if funding is None or funding.empty:
        fund_ns, fund_cum = np.array([], dtype=np.int64), np.array([0.0])
    else:
        fund_ns = funding["time"].to_numpy(dtype=np.int64) * 1_000_000
        fund_cum = np.concatenate([[0.0], np.cumsum(funding["rate"].to_numpy(dtype=np.float64))])
    return SymbolData(symbol=symbol, tfs=tfs, fund_ns=fund_ns, fund_cum=fund_cum)


def _levels(sd: SymbolData, p: Params) -> tuple[PivotSet, PivotSet, ZoneSet]:
    key = (p.pivot_4h, p.pivot_1d, p.pivot_1w, p.zone_half_width_pct,
           p.zone_cluster_pct, p.zone_min_touches)
    if key not in sd._levels:
        h4, d1, w1 = sd.tfs["4h"], sd.tfs["1d"], sd.tfs["1w"]
        piv4 = find_pivots(h4.h, h4.l, h4.c, h4.close_ns, p.pivot_4h, p.pivot_4h)
        piv1 = find_pivots(d1.h, d1.l, d1.c, d1.close_ns, p.pivot_1d, p.pivot_1d)
        pivw = find_pivots(
            w1.h, w1.l, w1.c, w1.close_ns, p.pivot_1w, p.pivot_1w, expire_on_break=False
        )
        zones = weekly_zones(
            pivw, p.zone_half_width_pct, p.zone_cluster_pct, p.zone_min_touches
        )
        sd._levels[key] = (piv4, piv1, zones)
    return sd._levels[key]


def _last_closed_idx(htf: TFData, t_ns: np.ndarray) -> np.ndarray:
    """Index of the last HTF candle closed at or before each ``t_ns`` (-1 if none)."""
    return np.searchsorted(htf.close_ns, t_ns, side="right") - 1


def run_stream(
    sd: SymbolData,
    tf: str,
    p: Params,
    manual_zones: ZoneSet | None = None,
) -> tuple[list[dict], dict]:
    """Run the strategy on one symbol and one entry timeframe.

    Returns ``(trades, stats)``: one dict per trade, plus counters of skipped retests.
    """
    e = sd.tfs[tf]
    x = sd.tfs[EXEC_TF]
    n = len(e.c)
    piv4, piv1, wzones = _levels(sd, p)

    # Python lists are much faster than NumPy scalars inside the bar loops.
    eh, el, ec = e.h.tolist(), e.l.tolist(), e.c.tolist()
    eo = e.o.tolist()
    eup, elo = e.upper.tolist(), e.lower.tolist()
    e_open_ns = e.open_ns.tolist()
    xo, xh, xl, xc = x.o.tolist(), x.h.tolist(), x.l.tolist(), x.c.tolist()
    x_open_ns = x.open_ns.tolist()
    x_ns = tf_to_ns(EXEC_TF)
    s5 = np.searchsorted(x.open_ns, e.open_ns, side="left").tolist()
    e5 = np.searchsorted(x.open_ns, e.close_ns, side="left").tolist()

    # HTF lookups at each entry candle's open (= everything closed up to that moment).
    htf_idx = {
        h: _last_closed_idx(sd.tfs[h], e.open_ns).tolist()
        for h in set(TARGET_TFS[tf]) | {FILTER_TF[tf], CONFLUENCE_TF[tf]}
    }

    trades: list[dict] = []
    stats = {"breakouts": [], "retests": 0, "skip_busy": 0, "skip_filter_htf": 0, "skip_zone": 0,
             "skip_rr": 0, "skip_sl": 0, "skip_nodata": 0}

    def decide(j_dec: int, d: int, fill: float, band_far: float):
        """Apply stop, filters and target at decision candle ``j_dec``. None -> skip."""
        sl = band_far * (1.0 - d * p.sl_buffer_pct)
        cap = fill * (1.0 - d * p.sl_max_pct)
        sl = max(sl, cap) if d == 1 else min(sl, cap)
        dist = (fill - sl) * d
        if dist < fill * p.sl_min_pct:
            sl = fill * (1.0 - d * p.sl_min_pct)
            dist = (fill - sl) * d
        if dist <= fill * 1e-5:
            stats["skip_sl"] += 1
            return None
        t_ns = e_open_ns[j_dec]

        if p.htf_inside_filter:
            h = sd.tfs[FILTER_TF[tf]]
            hi = htf_idx[FILTER_TF[tf]][j_dec]
            if hi >= 0 and h.lower[hi] <= fill <= h.upper[hi]:
                stats["skip_filter_htf"] += 1
                return None

        zlo, zhi = wzones.active(t_ns)
        if manual_zones is not None and manual_zones.low.size:
            mlo, mhi = manual_zones.active(t_ns)
            zlo, zhi = np.concatenate([zlo, mlo]), np.concatenate([zhi, mhi])
        if p.zone_filter and zlo.size:
            rel = ((zlo + zhi) * 0.5 - fill) / fill * d  # >0: zone ahead of the trade
            if ((rel >= 0.0) & (rel <= p.zone_near_pct)).any():
                stats["skip_zone"] += 1
                return None

        # Nearest obstacle in the trade direction.
        best, kind = np.inf, ""
        for hname in TARGET_TFS[tf]:
            hi = htf_idx[hname][j_dec]
            if hi < 0:
                continue
            h = sd.tfs[hname]
            edge = h.lower[hi] if d == 1 else h.upper[hi]
            if not np.isnan(edge) and (edge - fill) * d > 0 and (edge - fill) * d < best:
                best, kind = (edge - fill) * d, f"band_{hname}"
        for piv, name in ((piv4, "top_4h"), (piv1, "top_1d")):
            pr, is_high = piv.active(t_ns)
            sel = pr[is_high] if d == 1 else pr[~is_high]
            if sel.size:
                dd = (sel - fill) * d
                dd = dd[dd > 0]
                if dd.size and dd.min() < best:
                    best, kind = float(dd.min()), name
        if zlo.size:
            edge = zlo if d == 1 else zhi
            dd = (edge - fill) * d
            dd = dd[dd > 0]
            if dd.size and dd.min() < best:
                best, kind = float(dd.min()), "zone_1w"
        target = fill + d * best if np.isfinite(best) else None
        if target is not None and p.min_rr > 0 and best / dist < p.min_rr:
            stats["skip_rr"] += 1
            return None

        if p.tp_r_cap > 0 and (target is None or best > p.tp_r_cap * dist):
            target, kind = fill + d * p.tp_r_cap * dist, "fixed_r"

        ch = sd.tfs[CONFLUENCE_TF[tf]]
        ci = htf_idx[CONFLUENCE_TF[tf]][j_dec]
        confluence = bool(
            ci >= 0
            and ch.side[ci] == d
            and ch.lower[ci] <= fill <= ch.upper[ci] * 1.002
            if d == 1
            else ci >= 0 and ch.side[ci] == d and ch.lower[ci] * 0.998 <= fill <= ch.upper[ci]
        )
        return sl, dist, target, kind, confluence

    def simulate(j: int, q0: int, d: int, fill: float, sl: float, dist: float,
                 target: float | None, intrabar: bool) -> dict:
        """Walk 5m candles from fill candle ``q0`` (inside entry candle ``j``) until flat."""
        stop, stop_kind = sl, "SL"
        be_done = False
        remaining = 1.0
        parts: list[tuple[float, float, bool]] = []  # (fraction, raw price, is_taker)
        half_ns = None
        partial_px = fill + d * p.partial_r * dist if p.partial_r > 0 else None
        reason, exit_q = "EOD", len(xo) - 1
        done = False
        k = j
        while k < n and not done:
            start = q0 if k == j else s5[k]
            for q in range(start, e5[k]):
                first = intrabar and k == j and q == q0
                hit_sl = xl[q] <= stop if d == 1 else xh[q] >= stop
                if hit_sl:
                    if first or q == q0:
                        px = stop
                    else:
                        px = min(xo[q], stop) if d == 1 else max(xo[q], stop)
                    parts.append((remaining, px, True))
                    reason, exit_q, done = stop_kind, q, True
                    break
                if first:
                    continue
                if partial_px is not None and (
                    xh[q] >= partial_px if d == 1 else xl[q] <= partial_px
                ):
                    parts.append((0.5, partial_px, False))
                    remaining, partial_px = 0.5, None
                    half_ns = x_open_ns[q] + x_ns
                    be_done = True
                    if (fill - stop) * d > 0:
                        stop, stop_kind = fill, "BE"
                if target is not None and (xh[q] >= target if d == 1 else xl[q] <= target):
                    if p.tp_mode == "full":
                        parts.append((remaining, target, False))
                        reason, exit_q, done = "TP", q, True
                        break
                    parts.append((0.5, target, False))
                    remaining, target = 0.5, None
                    half_ns = x_open_ns[q] + x_ns
                    if (fill - stop) * d > 0:
                        stop, stop_kind = fill, "BE"
                    be_done = True
                if not be_done and (
                    xh[q] >= fill + p.be_trigger_r * dist
                    if d == 1
                    else xl[q] <= fill - p.be_trigger_r * dist
                ):
                    be_done = True
                    if (fill - stop) * d > 0:
                        stop, stop_kind = fill, "BE"
            if done:
                break
            if be_done and p.trail_band:
                far = elo[k] if d == 1 else eup[k]
                new = far * (1.0 - d * p.sl_buffer_pct)
                if (new - stop) * d > 0:
                    stop, stop_kind = new, "TRAIL"
            k += 1
        if not done:
            parts.append((remaining, xc[exit_q], True))

        entry_ns = x_open_ns[q0]
        exit_ns = x_open_ns[exit_q] + x_ns
        entry_taker = not intrabar
        gross = sum(fr * d * (px - fill) for fr, px, _ in parts)
        slip = sum(fr * px * p.slippage for fr, px, tk in parts if tk)
        fees = sum(fr * px * (p.taker_fee if tk else p.maker_fee) for fr, px, tk in parts)
        if entry_taker:
            slip += fill * p.slippage
            fees += fill * p.taker_fee
        else:
            fees += fill * p.maker_fee
        if half_ns is None:
            fsum = sd.funding_sum(entry_ns, exit_ns)
        else:
            fsum = sd.funding_sum(entry_ns, half_ns) + 0.5 * sd.funding_sum(half_ns, exit_ns)
        funding = -d * fill * fsum
        return {
            "exit_ns": exit_ns,
            "reason": reason,
            "exit_price": parts[-1][1],
            "r_gross": gross / dist,
            "r_net": (gross - slip - fees + funding) / dist,
            "cost_r": (slip + fees) / dist,
            "funding_r": funding / dist,
        }

    def open_trade(j: int, q0: int, d: int, fill: float, band_far: float, j_dec: int,
                   retest_no: int, intrabar: bool) -> int | None:
        dec = decide(j_dec, d, fill, band_far)
        if dec is None:
            return None
        sl, dist, target, kind, confluence = dec
        res = simulate(j, q0, d, fill, sl, dist, target, intrabar)
        trades.append(
            {
                "symbol": sd.symbol,
                "tf": tf,
                "dir": d,
                "entry_ns": x_open_ns[q0],
                "entry": fill,
                "sl": sl,
                "sl_pct": dist / fill,
                "target": target if target is not None else np.nan,
                "target_kind": kind,
                "target_r": (abs(target - fill) / dist) if target is not None else np.nan,
                "retest_no": retest_no,
                "confluence": confluence,
                **res,
            }
        )
        return res["exit_ns"]

    side_prev = 0
    side_since = 0  # candle index of the previous breakout
    setup_dir = 0
    setup_last = 0
    retests = 0
    armed = False
    pending = False
    pending_idx = 0
    busy_until = 0

    for j in range(1, n):
        up_prev, lo_prev = eup[j - 1], elo[j - 1]
        if math.isnan(up_prev):  # warm-up
            continue

        if setup_dir != 0 and (j - setup_last) > p.retest_window:
            setup_dir, pending = 0, False

        if setup_dir != 0 and p.entry_mode != "close_in":
            d = setup_dir
            lim = up_prev if d == 1 else lo_prev
            touched = el[j] <= lim if d == 1 else eh[j] >= lim
            if touched:
                if armed:
                    armed = False
                    retests += 1
                    setup_last = j
                    stats["retests"] += 1
                    if p.max_retests == 0 or retests <= p.max_retests:
                        if p.entry_mode == "touch":
                            q0 = -1
                            for q in range(s5[j], e5[j]):
                                if (xl[q] <= lim) if d == 1 else (xh[q] >= lim):
                                    q0 = q
                                    break
                            if q0 < 0:
                                stats["skip_nodata"] += 1
                            elif x_open_ns[q0] < busy_until:
                                stats["skip_busy"] += 1
                            else:
                                fill = min(xo[q0], lim) if d == 1 else max(xo[q0], lim)
                                far = lo_prev if d == 1 else up_prev
                                ex = open_trade(j, q0, d, fill, far, j, retests, True)
                                if ex is not None:
                                    busy_until = ex
                        else:
                            pending, pending_idx = True, j
            else:
                armed = True

        cj, upj, loj = ec[j], eup[j], elo[j]

        if pending and setup_dir != 0:
            d = setup_dir
            if (cj > upj) if d == 1 else (cj < loj):
                pending = False
                if j + 1 < n and s5[j + 1] < e5[j + 1]:
                    q0 = s5[j + 1]
                    if x_open_ns[q0] < busy_until:
                        stats["skip_busy"] += 1
                    else:
                        far = loj if d == 1 else upj
                        ex = open_trade(j + 1, q0, d, xo[q0], far, j + 1, retests, False)
                        if ex is not None:
                            busy_until = ex
            elif j - pending_idx >= p.confirm_max_bars:
                pending = False

        s = 1 if cj > upj else (-1 if cj < loj else 0)

        if setup_dir != 0 and p.entry_mode == "close_in":
            d = setup_dir
            if s == 0:
                if armed:
                    armed = False
                    retests += 1
                    setup_last = j
                    stats["retests"] += 1
                    if (p.max_retests == 0 or retests <= p.max_retests) and (
                        j + 1 < n and s5[j + 1] < e5[j + 1]
                    ):
                        q0 = s5[j + 1]
                        if x_open_ns[q0] < busy_until:
                            stats["skip_busy"] += 1
                        else:
                            far = loj if d == 1 else upj
                            ex = open_trade(j + 1, q0, d, xo[q0], far, j + 1, retests, False)
                            if ex is not None:
                                busy_until = ex
            elif s == d:
                armed = True

        if s == 0 and p.inside_close_voids and p.entry_mode != "close_in" and side_prev != 0:
            # Setup ends; the next close outside the band (either side) is a new breakout.
            setup_dir, pending, side_prev = 0, False, _INSIDE

        if p.breakout_mode == "close":
            b = s
        else:
            # A close on the wrong side ends the setup, but is not yet a breakout that way.
            if s != 0 and s == -side_prev:
                setup_dir, pending, side_prev = 0, False, _UNCONFIRMED
            if p.breakout_mode == "full_candle":
                top, bottom = eh[j], el[j]
            else:
                top, bottom = max(eo[j], cj), min(eo[j], cj)
            b = 1 if bottom > upj else (-1 if top < loj else 0)

        if b != 0 and b != side_prev:
            if side_prev != 0 and (j - side_since) >= p.min_bars_prev_side:
                setup_dir, setup_last, retests, pending = b, j, 0, False
                armed = not p.first_retest_needs_gap
                stats["breakouts"].append((j, b))
            else:
                setup_dir, pending = 0, False
            side_prev, side_since = b, j

    return trades, stats


def trades_frame(trades: list[dict]) -> pd.DataFrame:
    if not trades:
        return pd.DataFrame()
    df = pd.DataFrame(trades)
    df["entry_time"] = pd.to_datetime(df["entry_ns"], utc=True)
    df["exit_time"] = pd.to_datetime(df["exit_ns"], utc=True)
    return df.sort_values("entry_ns").reset_index(drop=True)

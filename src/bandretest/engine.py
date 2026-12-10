"""Band-retest strategy: breakout through the MWhalekiller band, then entry on the retest.

Rules (see docs/STRATEGIE.md for the plain-language version):

1. Breakout  - a candle closes fully on the other side of the band. No entry on that candle.
2. Retest    - price comes back and touches the band: trade in the breakout direction.
               The first retest must come within ``retest_window`` candles (0 = no limit), later
               retests within ``retest_window`` candles of the previous one. A new retest needs at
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
from src.bandretest.levels import (
    PivotSet,
    ZoneSet,
    concat_zones,
    find_pivots,
    find_swings,
    weekly_touch_zones,
    weekly_zones,
    wilder_atr,
)
from src.indicators.mwhalekiller import compute_mwhalekiller

ENTRY_TFS = ("15m", "1h", "4h")  # default set; "5m" and "1d" are also accepted by run_stream
EXEC_TF = "5m"
LONG_BIT, SHORT_BIT = 1, 2  # bits of run_stream's ``veto`` and ``counter`` masks
TARGET_TFS = {
    "5m": ("15m", "1h", "4h", "1d"),
    "15m": ("1h", "4h", "1d"),
    "1h": ("4h", "1d"),
    "4h": ("1d",),
    "1d": ("1w",),
}
_UNCONFIRMED = 3  # side marker: closed on the other side, no whole candle there yet
_INSIDE = 2  # side marker: last close was inside the band (inside_close_voids)
FILTER_TF = {"5m": "1h", "15m": "4h", "1h": "4h", "4h": "1d", "1d": "1w"}
CONFLUENCE_TF = {"5m": "15m", "15m": "1h", "1h": "4h", "4h": "1d", "1d": "1w"}


@dataclass(frozen=True)
class Params:
    # "touch": limit order at the band edge, filled the moment price touches it.
    # "close": a candle touches the band, then a candle closes outside it on the breakout
    #          side within ``confirm_max_bars`` candles (0 = the touching candle itself);
    #          market entry at the open of the next candle.
    # "close_in": only a candle that CLOSES inside the band counts as a retest (a wick alone
    #          does not); market entry at the open of the next candle.
    entry_mode: str = "touch"
    # How deep into the band price must come back before the retest counts and the order
    # fills, as a share of the band's width: 0 = the near edge (first touch), 0.5 = the
    # middle of the band, 1 = the far edge. The band is the one of the last closed candle.
    entry_depth: float = 0.0
    sl_buffer_pct: float = 0.001  # stop this far beyond the far side of the band
    sl_max_pct: float = 0.01  # stop never further than this from entry
    sl_min_pct: float = 0.0  # stop never closer than this to entry (0 = off)
    # Stop from volatility instead of from the band: the stop sits ``sl_atr_mult`` x ATR
    # (Wilder, ``sl_atr_period`` candles of the entry timeframe, value of the last closed
    # candle) from the entry. ``sl_min_pct``/``sl_max_pct`` still bound it. 0 = off.
    sl_atr_mult: float = 0.0
    sl_atr_period: int = 14
    retest_window: int = 12  # 0 = no limit: the setup lasts until the band breaks the other way
    max_retests: int = 3  # 0 = unlimited
    # First retest that may be traded. 2 = wait until the first retest has held (price
    # touched the band, did not close through it and moved away again) and enter on the next.
    min_retest_no: int = 1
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
    # True: the target is always exactly ``tp_r_cap`` R away; obstacles are ignored.
    tp_fixed_only: bool = False
    # Close half the position at this many R and move the stop to the entry; the other
    # half runs on to the target or the trailing stop (0 = off). Use with tp_mode "full".
    partial_r: float = 0.0
    # Stop in two steps. Half the position ("first half") leaves at the target or at the
    # tight trailing stop behind the entry-timeframe band. The other half ("runner") has no
    # target and gets a wider trailing stop: behind the band of the higher timeframe (4h for
    # 15m/1h, 1d for 4h), or the entry-timeframe band where that is the looser of the two.
    # Both halves share the initial stop and move to the entry at ``be_trigger_r``.
    two_step: bool = False
    two_step_tp: bool = True  # False: the first half has no target either, only the trail
    # Runner of the two-step exit. "wide": trail behind the higher-timeframe band (above).
    # "tight": trail behind the entry-timeframe band, like the first half, but without target.
    runner_trail: str = "wide"
    # Once the first half has left at the target, the runner's stop is at least this share of
    # the way from the entry to that target (0 = off: it stays at the entry until the trail
    # passes it).
    runner_lock: float = 0.0
    # Once the first half has left at the target, the runner's stop follows the band of the
    # ENTRY timeframe at this depth: 0 = the near edge, 0.5 = the middle of the band, 1 = the
    # far edge (-1 = off). Set from the band of the last closed candle at the moment the
    # target is hit, then after every closed candle; it never moves backwards.
    tp_band_stop: float = -1.0
    # Profit ladder (empty = off). ``ladder_r`` are profit levels in R, ``ladder_frac`` the share
    # of the ORIGINAL position closed at each with a limit order (maker fee, no slippage). What
    # is left closes at the target (the nearest obstacle); a ladder level that lies beyond the
    # target is dropped, so the target then closes everything that is left. Without a target
    # the rest runs on the stop. One stop for the whole position: to the entry at the first
    # ladder level (or ``be_trigger_r``), then it follows the middle/edge of the entry-timeframe
    # band when ``tp_band_stop`` >= 0, else the wide trail of the two-step runner
    # (``runner_trail``). Example: ladder_r=(1, 2), ladder_frac=(0.5, 0.25).
    ladder_r: tuple[float, ...] = ()
    ladder_frac: tuple[float, ...] = ()
    # Trades that run_stream's ``counter`` argument marks as counter-trend (for instance
    # against the EMA-200 regime). With the two-step exit such a trade has no runner: the
    # whole position leaves at the target or at the tight trail, and without a target it is
    # skipped. Its result is to be weighted with this factor (column ``risk_mult``).
    counter_risk_mult: float = 1.0
    # "band": the exits above. "structural": break-even after a close at ``st_be_r`` R
    # (entry plus a fee buffer), half out at ``st_partial_r`` R, then the stop trails behind
    # the last confirmed swing low/high of the entry timeframe minus/plus an ATR buffer, and
    # tightens when price runs far from its EMA ("climax"). Stops only move on closed
    # candles and only in the trade's favour. Obstacle targets are not used.
    exit_policy: str = "band"
    st_be_r: float = 1.5
    st_be_fee_buffer_pct: float = 0.001
    st_partial_r: float = 2.0
    st_atr_period: int = 14
    st_atr_buffer_mult: float = 0.5
    st_swing_bars: int = 2  # bars on each side; a swing exists once this many have closed
    st_ema_period: int = 20
    st_climax_atr_dist: float = 3.0
    st_climax_trail_atr: float = 1.5
    be_trigger_r: float = 1.0
    # Trailing stop behind the best price: once the trade has reached ``be_trigger_r``, the
    # stop of every open part follows the highest high (long) or lowest low (short) since
    # the entry at this many R distance, whenever that is tighter than its other stops. It
    # is moved after each closed 5m candle and never backwards (0 = off).
    peak_trail_r: float = 0.0
    trail_band: bool = True
    htf_inside_filter: bool = True
    zone_filter: bool = True
    zone_near_pct: float = 0.02
    # Broken support acts as resistance (and the reverse): no long inside a weekly zone or up
    # to ``zone_near_pct`` around it while the last closed 4h candle is still below that zone;
    # no short while the last closed 4h candle is still above it.
    zone_flip_filter: bool = False
    # Trend filter: only long while the last closed 1d candle sits above the 1d band (its
    # last full close was above), only short while it sits below.
    trend_filter_1d: bool = False
    zone_half_width_pct: float = 0.005
    zone_cluster_pct: float = 0.02  # weekly tops/bottoms this close together form one zone
    zone_min_touches: int = 2
    # Extra weekly zones: two weekly lows (or highs) within ``zone_touch_tol_pct`` of each
    # other, 4 to 52 weeks apart; the zone expires 26 weeks after its last touch.
    zone_touch: bool = False
    zone_touch_tol_pct: float = 0.0025
    zone_touch_min_gap: int = 4
    zone_touch_max_pair_age: int = 52
    zone_touch_life: int = 26
    # Which obstacles can be the take-profit target. "all": the nearest of the higher-timeframe
    # bands, the 4h and 1d tops/bottoms and the weekly zones. "day": only the unbroken tops and
    # bottoms of the daily chart (``pivot_1d`` candles on each side); bands, 4h swings and
    # weekly zones are ignored as targets. "swing": only the big daily tops and bottoms, the
    # ones price moved at least ``swing_atr_k`` daily ATRs away from (see ``find_swings``).
    target_levels: str = "all"
    swing_atr_k: float = 2.0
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
    touch = (p.zone_touch_tol_pct, p.zone_touch_min_gap, p.zone_touch_max_pair_age,
             p.zone_touch_life) if p.zone_touch else None
    key = (p.pivot_4h, p.pivot_1d, p.pivot_1w, p.zone_half_width_pct,
           p.zone_cluster_pct, p.zone_min_touches, touch)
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
        if p.zone_touch:
            zones = concat_zones(zones, weekly_touch_zones(
                w1.h, w1.l, w1.close_ns, p.zone_touch_tol_pct, p.zone_touch_min_gap,
                p.zone_touch_max_pair_age, p.zone_touch_life, p.zone_half_width_pct,
            ))
        sd._levels[key] = (piv4, piv1, zones)
    return sd._levels[key]


def _day_swings(sd: SymbolData, p: Params) -> PivotSet:
    key = ("swing_1d", p.swing_atr_k)
    if key not in sd._levels:
        d1 = sd.tfs["1d"]
        atr = wilder_atr(d1.h, d1.l, d1.c, 14)
        sd._levels[key] = find_swings(d1.h, d1.l, d1.c, d1.close_ns, atr, p.swing_atr_k)
    return sd._levels[key]


def _last_closed_idx(htf: TFData, t_ns: np.ndarray) -> np.ndarray:
    """Index of the last HTF candle closed at or before each ``t_ns`` (-1 if none)."""
    return np.searchsorted(htf.close_ns, t_ns, side="right") - 1


def run_stream(
    sd: SymbolData,
    tf: str,
    p: Params,
    manual_zones: ZoneSet | None = None,
    record: bool = False,
    gate: np.ndarray | None = None,
    veto: np.ndarray | None = None,
    counter: np.ndarray | None = None,
) -> tuple[list[dict], dict]:
    """Run the strategy on one symbol and one entry timeframe.

    ``gate`` (optional, one value per entry candle): the only direction that may be opened
    at that candle (+1 long, -1 short, 0 nothing). It must be known at the candle's open.

    ``veto`` and ``counter`` (optional, one bit mask per entry candle, known at its open):
    bit ``LONG_BIT`` is about longs, bit ``SHORT_BIT`` about shorts. ``veto`` forbids that
    direction at that candle; ``counter`` marks it as counter-trend (``Params.counter_risk_mult``).

    Returns ``(trades, stats)``: one dict per trade, plus counters of skipped retests.
    """
    e = sd.tfs[tf]
    x = sd.tfs[EXEC_TF]
    n = len(e.c)
    piv4, piv1, wzones = _levels(sd, p)
    swing1 = _day_swings(sd, p) if p.target_levels == "swing" else None

    # Python lists are much faster than NumPy scalars inside the bar loops.
    eh, el, ec = e.h.tolist(), e.l.tolist(), e.c.tolist()
    eo = e.o.tolist()
    eup, elo = e.upper.tolist(), e.lower.tolist()
    e_open_ns = e.open_ns.tolist()
    e_close_ns = e.close_ns.tolist()
    xo, xh, xl, xc = x.o.tolist(), x.h.tolist(), x.l.tolist(), x.c.tolist()
    x_open_ns = x.open_ns.tolist()
    x_ns = tf_to_ns(EXEC_TF)
    s5 = np.searchsorted(x.open_ns, e.open_ns, side="left").tolist()
    e5 = np.searchsorted(x.open_ns, e.close_ns, side="left").tolist()

    # HTF lookups at each entry candle's open (= everything closed up to that moment).
    htf_idx = {
        h: _last_closed_idx(sd.tfs[h], e.open_ns).tolist()
        for h in set(TARGET_TFS[tf]) | {FILTER_TF[tf], CONFLUENCE_TF[tf], "4h", "1d"}
    }

    if p.exit_policy == "structural":
        tr = np.maximum(e.h - e.l, np.maximum(np.abs(e.h - np.roll(e.c, 1)),
                                              np.abs(e.l - np.roll(e.c, 1))))
        tr[0] = e.h[0] - e.l[0]
        st_atr = pd.Series(tr).ewm(alpha=1.0 / p.st_atr_period, adjust=False).mean().tolist()
        st_ema = pd.Series(e.c).ewm(span=p.st_ema_period, adjust=False).mean().tolist()
        # Last swing low/high whose confirmation candle has closed, per entry candle.
        w = p.st_swing_bars
        st_swing_lo = [math.nan] * n
        st_swing_hi = [math.nan] * n
        last_lo = last_hi = math.nan
        for k in range(n):
            i = k - w  # candidate swing, confirmed by candle k
            if i >= w:
                if el[i] < min(el[i - w : i]) and el[i] <= min(el[i + 1 : k + 1]):
                    last_lo = el[i]
                if eh[i] > max(eh[i - w : i]) and eh[i] >= max(eh[i + 1 : k + 1]):
                    last_hi = eh[i]
            st_swing_lo[k], st_swing_hi[k] = last_lo, last_hi

    trades: list[dict] = []
    stats = {"breakouts": [], "retests": 0, "skip_busy": 0, "skip_filter_htf": 0, "skip_zone": 0, "skip_zone_flip": 0, "skip_trend": 0,
             "skip_rr": 0, "skip_sl": 0, "skip_nodata": 0, "skip_gate": 0}
    stats.update(skip_veto=0, skip_counter=0)
    gate_l = gate.tolist() if gate is not None else None
    veto_l = veto.tolist() if veto is not None else None
    counter_l = counter.tolist() if counter is not None else None
    sl_atr = wilder_atr(e.h, e.l, e.c, p.sl_atr_period).tolist() if p.sl_atr_mult > 0 else None

    def decide(j_dec: int, d: int, fill: float, band_far: float):
        """Apply stop, filters and target at decision candle ``j_dec``. None -> skip."""
        if sl_atr is not None:
            atr = sl_atr[j_dec - 1]  # the last candle closed before the decision candle
            if math.isnan(atr):
                stats["skip_nodata"] += 1
                return None
            sl = fill - d * p.sl_atr_mult * atr
        else:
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

        if p.trend_filter_1d:
            di = htf_idx["1d"][j_dec]
            if di < 0 or sd.tfs["1d"].side[di] != d:
                stats["skip_trend"] += 1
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

        if p.zone_flip_filter and zlo.size:
            if tf in ("4h", "1d"):  # the last closed candle of the entry timeframe itself
                ref = ec[j_dec - 1]
            else:
                hi4 = htf_idx["4h"][j_dec]
                ref = float(sd.tfs["4h"].c[hi4]) if hi4 >= 0 else math.nan
            near = (zlo * (1.0 - p.zone_near_pct) <= fill) & (fill <= zhi * (1.0 + p.zone_near_pct))
            wrong_side = (ref < zlo) if d == 1 else (ref > zhi)
            if (near & wrong_side).any():
                stats["skip_zone_flip"] += 1
                return None

        # Nearest obstacle in the trade direction.
        best, kind = np.inf, ""
        day_only = p.target_levels != "all"
        for hname in () if day_only else TARGET_TFS[tf]:
            hi = htf_idx[hname][j_dec]
            if hi < 0:
                continue
            h = sd.tfs[hname]
            edge = h.lower[hi] if d == 1 else h.upper[hi]
            if not np.isnan(edge) and (edge - fill) * d > 0 and (edge - fill) * d < best:
                best, kind = (edge - fill) * d, f"band_{hname}"
        # A daily entry looks at daily tops/bottoms only; 4h swings are too close for it.
        if swing1 is not None:
            pivots = ((swing1, "swing_1d"),)
        elif tf == "1d" or day_only:
            pivots = ((piv1, "top_1d"),)
        else:
            pivots = ((piv4, "top_4h"), (piv1, "top_1d"))
        for piv, name in pivots:
            pr, is_high = piv.active(t_ns)
            sel = pr[is_high] if d == 1 else pr[~is_high]
            if sel.size:
                dd = (sel - fill) * d
                dd = dd[dd > 0]
                if dd.size and dd.min() < best:
                    best, kind = float(dd.min()), name
        if zlo.size and not day_only:
            edge = zlo if d == 1 else zhi
            dd = (edge - fill) * d
            dd = dd[dd > 0]
            if dd.size and dd.min() < best:
                best, kind = float(dd.min()), "zone_1w"
        target = fill + d * best if np.isfinite(best) else None
        if target is not None and p.min_rr > 0 and best / dist < p.min_rr:
            stats["skip_rr"] += 1
            return None

        if p.tp_r_cap > 0 and (p.tp_fixed_only or target is None or best > p.tp_r_cap * dist):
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

    def settle(q0: int, d: int, fill: float, dist: float, intrabar: bool,
               parts: list[tuple[float, float, bool, int]], reason: str, exit_q: int,
               stops: list[tuple[int, float, float]]) -> dict:
        """Turn the partial exits ``(fraction, price, is_taker, time)`` into one result."""
        entry_ns = x_open_ns[q0]
        exit_ns = x_open_ns[exit_q] + x_ns
        gross = sum(fr * d * (px - fill) for fr, px, _, _ in parts)
        slip = sum(fr * px * p.slippage for fr, px, tk, _ in parts if tk)
        fees = sum(fr * px * (p.taker_fee if tk else p.maker_fee) for fr, px, tk, _ in parts)
        if intrabar:
            fees += fill * p.maker_fee
        else:
            slip += fill * p.slippage
            fees += fill * p.taker_fee
        funding = -d * fill * sum(fr * sd.funding_sum(entry_ns, t) for fr, _, _, t in parts)
        res = {
            "exit_ns": exit_ns,
            "reason": reason,
            "exit_price": parts[-1][1],
            "r_gross": gross / dist,
            "r_net": (gross - slip - fees + funding) / dist,
            "cost_r": (slip + fees) / dist,
            "funding_r": funding / dist,
        }
        if record:
            res["exits"] = [(t, px, fr) for fr, px, _, t in parts]
            res["stops"] = stops
        return res

    def simulate(j: int, q0: int, d: int, fill: float, sl: float, dist: float,
                 target: float | None, intrabar: bool, runner: bool = True) -> dict:
        """Walk 5m candles from fill candle ``q0`` (inside entry candle ``j``) until flat."""
        if p.exit_policy == "structural":
            return simulate_structural(j, q0, d, fill, sl, dist, intrabar)
        if p.ladder_r:
            return simulate_ladder(j, q0, d, fill, sl, dist, target, intrabar)
        if p.two_step:
            return simulate_two_step(j, q0, d, fill, sl, dist, target, intrabar, runner)
        stop, stop_kind = sl, "SL"
        be_done = False
        best = fill
        remaining = 1.0
        parts: list[tuple[float, float, bool, int]] = []
        stops = [(x_open_ns[q0], sl, sl)]
        partial_px = fill + d * p.partial_r * dist if p.partial_r > 0 else None
        reason, exit_q = "EOD", len(xo) - 1
        done = False
        k = j
        while k < n and not done:
            start = q0 if k == j else s5[k]
            for q in range(start, e5[k]):
                first = intrabar and k == j and q == q0
                t_q = x_open_ns[q] + x_ns
                hit_sl = xl[q] <= stop if d == 1 else xh[q] >= stop
                if hit_sl:
                    if first or q == q0:
                        px = stop
                    else:
                        px = min(xo[q], stop) if d == 1 else max(xo[q], stop)
                    parts.append((remaining, px, True, t_q))
                    reason, exit_q, done = stop_kind, q, True
                    break
                if first:
                    continue
                to_be = False
                if partial_px is not None and (
                    xh[q] >= partial_px if d == 1 else xl[q] <= partial_px
                ):
                    parts.append((0.5, partial_px, False, t_q))
                    remaining, partial_px = 0.5, None
                    to_be = True
                if target is not None and (xh[q] >= target if d == 1 else xl[q] <= target):
                    if p.tp_mode == "full":
                        parts.append((remaining, target, False, t_q))
                        reason, exit_q, done = "TP", q, True
                        break
                    parts.append((0.5, target, False, t_q))
                    remaining, target = 0.5, None
                    to_be = True
                if not be_done and (
                    xh[q] >= fill + p.be_trigger_r * dist
                    if d == 1
                    else xl[q] <= fill - p.be_trigger_r * dist
                ):
                    to_be = True
                if to_be:
                    be_done = True
                    if (fill - stop) * d > 0:
                        stop, stop_kind = fill, "BE"
                        stops.append((t_q, stop, stop))
                if p.peak_trail_r > 0:
                    best = max(best, xh[q]) if d == 1 else min(best, xl[q])
                    peak = best - d * p.peak_trail_r * dist
                    if be_done and (peak - stop) * d > 0:
                        stop, stop_kind = peak, "PEAK"
                        stops.append((t_q, stop, stop))
            if done:
                break
            if be_done and p.trail_band:
                far = elo[k] if d == 1 else eup[k]
                new = far * (1.0 - d * p.sl_buffer_pct)
                if (new - stop) * d > 0:
                    stop, stop_kind = new, "TRAIL"
                    stops.append((e_close_ns[k], stop, stop))
            k += 1
        if not done:
            parts.append((remaining, xc[exit_q], True, x_open_ns[exit_q] + x_ns))
        return settle(q0, d, fill, dist, intrabar, parts, reason, exit_q, stops)

    def simulate_two_step(j: int, q0: int, d: int, fill: float, sl: float, dist: float,
                          target: float | None, intrabar: bool, runner: bool = True) -> dict:
        """Like ``simulate``, with a first half (target / tight trail) and a runner (wide trail).

        ``runner=False``: there is no runner; the whole position is the "first half".
        """
        hname = FILTER_TF[tf]
        h_far = sd.tfs[hname].lower if d == 1 else sd.tfs[hname].upper
        h_idx = htf_idx[hname]
        stop1 = stop2 = sl
        kind1 = kind2 = "SL"
        fr1, fr2 = (0.5, 0.5) if runner else (1.0, 0.0)
        be_done = False
        best = fill
        lock_px: float | None = None
        tp_hit = False

        def band_stop(i: int) -> float:
            near = eup[i] if d == 1 else elo[i]
            return near - d * p.tp_band_stop * (eup[i] - elo[i])
        if not p.two_step_tp:
            target = None
        parts: list[tuple[float, float, bool, int]] = []
        stops = [(x_open_ns[q0], sl, sl)]
        reason, exit_q = "EOD", len(xo) - 1
        k = j
        while k < n and fr1 + fr2 > 0:
            start = q0 if k == j else s5[k]
            for q in range(start, e5[k]):
                first = intrabar and k == j and q == q0
                t_q = x_open_ns[q] + x_ns
                at_fill = first or q == q0
                if fr1 > 0 and (xl[q] <= stop1 if d == 1 else xh[q] >= stop1):
                    px = stop1 if at_fill else (min(xo[q], stop1) if d == 1 else max(xo[q], stop1))
                    parts.append((fr1, px, True, t_q))
                    fr1, reason, exit_q = 0.0, kind1, q
                if fr2 > 0 and (xl[q] <= stop2 if d == 1 else xh[q] >= stop2):
                    px = stop2 if at_fill else (min(xo[q], stop2) if d == 1 else max(xo[q], stop2))
                    parts.append((fr2, px, True, t_q))
                    fr2, reason, exit_q = 0.0, kind2, q
                if fr1 + fr2 == 0:
                    break
                if first:
                    continue
                to_be = False
                if fr1 > 0 and target is not None and (
                    xh[q] >= target if d == 1 else xl[q] <= target
                ):
                    parts.append((fr1, target, False, t_q))
                    if p.runner_lock > 0:
                        lock_px = fill + p.runner_lock * (target - fill)
                    if p.tp_band_stop >= 0:
                        tp_hit, lock_px = True, band_stop(k - 1)
                    fr1, reason, exit_q, target = 0.0, "TP", q, None
                    to_be = True
                if not be_done and (
                    xh[q] >= fill + p.be_trigger_r * dist
                    if d == 1
                    else xl[q] <= fill - p.be_trigger_r * dist
                ):
                    to_be = True
                if to_be:
                    be_done = True
                    changed = False
                    if fr1 > 0 and (fill - stop1) * d > 0:
                        stop1, kind1, changed = fill, "BE", True
                    if fr2 > 0 and (fill - stop2) * d > 0:
                        stop2, kind2, changed = fill, "BE", True
                    if changed:
                        stops.append((t_q, stop1, stop2))
                if lock_px is not None and fr2 > 0:
                    if (lock_px - stop2) * d > 0:
                        stop2, kind2 = lock_px, "BAND" if tp_hit else "LOCK"
                        stops.append((t_q, stop1, stop2))
                    lock_px = None
                if p.peak_trail_r > 0:
                    best = max(best, xh[q]) if d == 1 else min(best, xl[q])
                    peak = best - d * p.peak_trail_r * dist
                    if be_done:
                        changed = False
                        if fr1 > 0 and (peak - stop1) * d > 0:
                            stop1, kind1, changed = peak, "PEAK", True
                        if fr2 > 0 and (peak - stop2) * d > 0:
                            stop2, kind2, changed = peak, "PEAK", True
                        if changed:
                            stops.append((t_q, stop1, stop2))
            if fr1 + fr2 == 0:
                break
            if be_done and p.trail_band:
                far = elo[k] if d == 1 else eup[k]
                tight = far * (1.0 - d * p.sl_buffer_pct)
                changed = False
                if fr1 > 0 and (tight - stop1) * d > 0:
                    stop1, kind1, changed = tight, "TRAIL", True
                if fr2 > 0 and k + 1 < n:
                    wide = tight
                    hi = h_idx[k + 1] if p.runner_trail == "wide" else -1
                    if hi >= 0 and not math.isnan(h_far[hi]):
                        hw = float(h_far[hi]) * (1.0 - d * p.sl_buffer_pct)
                        wide = min(tight, hw) if d == 1 else max(tight, hw)
                    if (wide - stop2) * d > 0:
                        stop2, kind2, changed = wide, "TRAIL2", True
                if changed:
                    stops.append((e_close_ns[k], stop1, stop2))
            if tp_hit and fr2 > 0 and (band_stop(k) - stop2) * d > 0:
                stop2, kind2 = band_stop(k), "BAND"
                stops.append((e_close_ns[k], stop1, stop2))
            k += 1
        if fr1 + fr2 > 0:  # data ended with (part of) the position still open
            reason, exit_q = "EOD", len(xo) - 1
            parts.append((fr1 + fr2, xc[exit_q], True, x_open_ns[exit_q] + x_ns))
        return settle(q0, d, fill, dist, intrabar, parts, reason, exit_q, stops)

    def simulate_ladder(j: int, q0: int, d: int, fill: float, sl: float, dist: float,
                        target: float | None, intrabar: bool) -> dict:
        """Profit ladder: see ``Params.ladder_r``."""
        hname = FILTER_TF[tf]
        h_far = sd.tfs[hname].lower if d == 1 else sd.tfs[hname].upper
        h_idx = htf_idx[hname]
        rungs = [(fill + d * r * dist, fr) for r, fr in zip(p.ladder_r, p.ladder_frac, strict=True)]
        if target is not None:
            rungs = [(px, fr) for px, fr in rungs if (target - px) * d > 0]
        stop, kind = sl, "SL"
        remaining = 1.0
        be_done = tp_hit = False

        def band_stop(i: int) -> float:
            near = eup[i] if d == 1 else elo[i]
            return near - d * p.tp_band_stop * (eup[i] - elo[i])

        parts: list[tuple[float, float, bool, int]] = []
        stops = [(x_open_ns[q0], sl, sl)]
        reason, exit_q = "EOD", len(xo) - 1
        done = False
        k = j
        while k < n and not done:
            start = q0 if k == j else s5[k]
            for q in range(start, e5[k]):
                first = intrabar and k == j and q == q0
                t_q = x_open_ns[q] + x_ns
                if xl[q] <= stop if d == 1 else xh[q] >= stop:
                    at_fill = first or q == q0
                    px = stop if at_fill else (min(xo[q], stop) if d == 1 else max(xo[q], stop))
                    parts.append((remaining, px, True, t_q))
                    reason, exit_q, done = kind, q, True
                    break
                if first:
                    continue
                reach = xh[q] if d == 1 else xl[q]
                to_be = new_tp = False
                while rungs and (reach - rungs[0][0]) * d >= 0:
                    px, fr = rungs.pop(0)
                    fr = min(fr, remaining)
                    parts.append((fr, px, False, t_q))
                    remaining -= fr
                    to_be = new_tp = True
                if target is not None and (reach - target) * d >= 0:
                    parts.append((remaining, target, False, t_q))
                    reason, exit_q, done = "TP", q, True
                    break
                if remaining <= 1e-12:
                    reason, exit_q, done = "TP", q, True
                    break
                if not be_done and (reach - (fill + d * p.be_trigger_r * dist)) * d >= 0:
                    to_be = True
                if to_be and not be_done:
                    be_done = True
                    if (fill - stop) * d > 0:
                        stop, kind = fill, "BE"
                        stops.append((t_q, stop, stop))
                if new_tp and not tp_hit:
                    tp_hit = True
                    if p.tp_band_stop >= 0 and (band_stop(k - 1) - stop) * d > 0:
                        stop, kind = band_stop(k - 1), "BAND"
                        stops.append((t_q, stop, stop))
            if done:
                break
            if tp_hit and p.tp_band_stop >= 0:
                if (band_stop(k) - stop) * d > 0:
                    stop, kind = band_stop(k), "BAND"
                    stops.append((e_close_ns[k], stop, stop))
            elif be_done and p.trail_band and k + 1 < n:
                far = elo[k] if d == 1 else eup[k]
                new = far * (1.0 - d * p.sl_buffer_pct)
                hi = h_idx[k + 1] if p.runner_trail == "wide" else -1
                if hi >= 0 and not math.isnan(h_far[hi]):
                    hw = float(h_far[hi]) * (1.0 - d * p.sl_buffer_pct)
                    new = min(new, hw) if d == 1 else max(new, hw)
                if (new - stop) * d > 0:
                    stop, kind = new, "TRAIL2"
                    stops.append((e_close_ns[k], stop, stop))
            k += 1
        if not done:
            parts.append((remaining, xc[exit_q], True, x_open_ns[exit_q] + x_ns))
        return settle(q0, d, fill, dist, intrabar, parts, reason, exit_q, stops)

    def simulate_structural(j: int, q0: int, d: int, fill: float, sl: float, dist: float,
                            intrabar: bool) -> dict:
        """Exit policy "structural": see ``Params.exit_policy``."""
        stop, kind = sl, "SL"
        be_done = partial = False
        remaining = 1.0
        partial_px = fill + d * p.st_partial_r * dist
        parts: list[tuple[float, float, bool, int]] = []
        stops = [(x_open_ns[q0], sl, sl)]
        reason, exit_q = "EOD", len(xo) - 1
        done = False
        k = j
        while k < n and not done:
            start = q0 if k == j else s5[k]
            for q in range(start, e5[k]):
                first = intrabar and k == j and q == q0
                t_q = x_open_ns[q] + x_ns
                if xl[q] <= stop if d == 1 else xh[q] >= stop:
                    if first or q == q0:
                        px = stop
                    else:
                        px = min(xo[q], stop) if d == 1 else max(xo[q], stop)
                    parts.append((remaining, px, True, t_q))
                    reason, exit_q, done = kind, q, True
                    break
                if first:
                    continue
                if not partial and (xh[q] >= partial_px if d == 1 else xl[q] <= partial_px):
                    parts.append((0.5, partial_px, False, t_q))
                    remaining, partial = 0.5, True
            if done:
                break
            # Stop moves are decided on the closed entry-timeframe candle only.
            c, atr = ec[k], st_atr[k]
            new, new_kind = stop, kind
            if not be_done and (c - fill) * d >= p.st_be_r * dist:
                be_done = True
                cand = fill * (1.0 + d * p.st_be_fee_buffer_pct)
                if (cand - new) * d > 0:
                    new, new_kind = cand, "BE"
            if partial:
                swing = st_swing_lo[k] if d == 1 else st_swing_hi[k]
                if not math.isnan(swing):
                    cand = swing - d * p.st_atr_buffer_mult * atr
                    if (cand - new) * d > 0:
                        new, new_kind = cand, "TRAIL"
                if (c - st_ema[k]) * d > p.st_climax_atr_dist * atr:
                    c1, c2 = st_ema[k], c - d * p.st_climax_trail_atr * atr
                    cand = max(c1, c2) if d == 1 else min(c1, c2)  # the tighter of the two
                    if (cand - new) * d > 0:
                        new, new_kind = cand, "CLIMAX"
            if new != stop:
                stop, kind = new, new_kind
                stops.append((e_close_ns[k], stop, stop))
            k += 1
        if not done:
            parts.append((remaining, xc[exit_q], True, x_open_ns[exit_q] + x_ns))
        return settle(q0, d, fill, dist, intrabar, parts, reason, exit_q, stops)

    def open_trade(j: int, q0: int, d: int, fill: float, band_far: float, j_dec: int,
                   retest_no: int, intrabar: bool) -> int | None:
        if gate_l is not None and gate_l[j_dec] != d:
            stats["skip_gate"] += 1
            return None
        bit = LONG_BIT if d == 1 else SHORT_BIT
        if veto_l is not None and veto_l[j_dec] & bit:
            stats["skip_veto"] += 1
            return None
        is_counter = counter_l is not None and bool(counter_l[j_dec] & bit)
        dec = decide(j_dec, d, fill, band_far)
        if dec is None:
            return None
        sl, dist, target, kind, confluence = dec
        if is_counter and p.two_step and target is None:
            stats["skip_counter"] += 1
            return None
        res = simulate(j, q0, d, fill, sl, dist, target, intrabar, runner=not is_counter)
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
                "break_ns": e_close_ns[setup_start],
                "confluence": confluence,
                "counter": is_counter,
                "risk_mult": p.counter_risk_mult if is_counter else 1.0,
                **res,
            }
        )
        return res["exit_ns"]

    side_prev = 0
    side_since = 0  # candle index of the previous breakout
    setup_dir = 0
    setup_start = 0  # candle of the breakout the current setup belongs to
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

        if setup_dir != 0 and p.retest_window > 0 and (j - setup_last) > p.retest_window:
            setup_dir, pending = 0, False

        if setup_dir != 0 and p.entry_mode != "close_in":
            d = setup_dir
            lim = up_prev if d == 1 else lo_prev
            if p.entry_depth > 0:
                lim -= d * p.entry_depth * (up_prev - lo_prev)
            touched = el[j] <= lim if d == 1 else eh[j] >= lim
            if touched:
                if armed:
                    armed = False
                    retests += 1
                    setup_last = j
                    stats["retests"] += 1
                    if retests >= p.min_retest_no and (
                        p.max_retests == 0 or retests <= p.max_retests
                    ):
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
                    if (
                        retests >= p.min_retest_no
                        and (p.max_retests == 0 or retests <= p.max_retests)
                        and (j + 1 < n and s5[j + 1] < e5[j + 1])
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
                setup_dir, setup_start, setup_last, retests, pending = b, j, j, 0, False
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

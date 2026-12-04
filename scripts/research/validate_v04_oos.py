"""One-shot, blind Out-of-Sample (30%) validation for the frozen v0.4 Setup B candidate.

STRICT RULES:
  - Read-only: zero edits to ``src/`` or ``config/settings.yaml``.
  - Zero parameter tuning: exact frozen logic from ``scripts/is_setup_b_audit.py``.
  - Indicators, causal swings, 1d alignment, and causal 1W macro zones (left=4, right=4)
    are computed strictly causally up to each bar (0% look-ahead).
  - ONLY trades with ``entry_time_utc > per_tf_split_time_utc`` are evaluated in OOS:
      * 1h OOS: > 2026-08-16 03:00 UTC
      * 4h OOS: > 2026-04-27 20:00 UTC
  - Evaluates exactly the 4 frozen combinations:
      1. B3 + X3 (v0.4-Macro, Fixed 2.0R All-Out — PRIMARY CANDIDATE)
      2. B2 + X3 (v0.4-Core,  Fixed 2.0R All-Out — ANTI-SNOOPING CONTROL)
      3. B3 + X1 (v0.4-Macro, 50%@1.5R + BE + Band Trail)
      4. B2 + X1 (v0.4-Core,  50%@1.5R + BE + Band Trail)

Usage:
    python scripts/research/validate_v04_oos.py
"""

from __future__ import annotations

import argparse
import math
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.backtest.metrics import (
    compute_chronological_split_time,
    compute_daily_returns_all_calendar_days,
)
from src.backtest.schemas import EquityPoint
from src.backtest.simulator import FundingSchedule, StreamInput, prepare_stream_input
from src.config import BacktestConfig, RiskConfig, load_settings, timeframe_to_ms
from src.data.storage import load_funding_rates, load_ohlcv
from src.strategy.engine import StrategyEngine
from src.strategy.schemas import Direction, SetupType, TradeSignal
from src.structure.features import compute_atr, compute_timeframe_features
from src.structure.mtf import build_mtf_frame, ensure_close_time_utc

VAL_TFS = ("1h", "4h")
TF_PRIORITY = {"4h": 0, "1h": 1}  # Higher TF wins on exact timestamp tie.
BASE_SAFETY_VETOS = frozenset({"BAND_PINCH", "MIN_SL_FLOOR", "HTF_BAND_TRAP", "CHOPPY_REGIME"})

VariantName = Literal["B2", "B3"]
ExitMode = Literal["X1", "X3"]

FROZEN_COMBOS: tuple[tuple[str, VariantName, ExitMode], ...] = (
    ("B3+X3 (v0.4-Macro, 2R)", "B3", "X3"),
    ("B2+X3 (v0.4-Core,  2R)", "B2", "X3"),
    ("B3+X1 (v0.4-Macro, X1)", "B3", "X1"),
    ("B2+X1 (v0.4-Core,  X1)", "B2", "X1"),
)

# Frozen In-Sample reference NetPF recorded in scripts/is_setup_b_audit.py (prior to OOS run).
IS_REF_NET_PF: dict[tuple[str, VariantName, ExitMode], float] = {
    ("1h", "B3", "X3"): 1.20,
    ("1h", "B2", "X3"): 0.98,
    ("1h", "B3", "X1"): 1.06,
    ("1h", "B2", "X1"): 0.86,
    ("4h", "B3", "X3"): 1.27,
    ("4h", "B2", "X3"): 1.03,
    ("4h", "B3", "X1"): 1.23,
    ("4h", "B2", "X1"): 1.13,
}


@dataclass
class StreamCache:
    symbol: str
    entry_tf: str
    open_ns: np.ndarray
    close_ns: np.ndarray
    opens: np.ndarray
    highs: np.ndarray
    lows: np.ndarray
    closes: np.ndarray
    band_lower: np.ndarray
    band_upper: np.ndarray
    funding: FundingSchedule
    n_bars: int


@dataclass(frozen=True)
class WeeklyPivot:
    kind: Literal["HIGH", "LOW"]
    pivot_idx: int
    confirmed_time_ns: int
    box_low: float
    box_high: float
    center: float
    atr_14: float


@dataclass
class WeeklySRZone:
    zone_low: float
    zone_high: float
    center: float
    touch_count: int
    last_confirmed_ns: int


@dataclass
class Candidate:
    signal: TradeSignal
    symbol: str
    entry_tf: str
    bar_idx: int
    bar_close_ns: int
    is_countertrend_1d: bool
    room_to_d1_r: float | None
    inside_1w_macro: bool


@dataclass
class OOSTrade:
    signal_id: str
    symbol: str
    entry_tf: str
    direction: str
    is_countertrend_1d: bool
    entry_bar_idx: int
    entry_time_ns: int
    exit_bar_idx: int
    exit_time_ns: int
    tp1_hit: bool
    tp1_time_ns: int | None
    tp1_realized_delta: float
    exit_reason: str
    equity_at_entry_usd: float
    initial_risk_usd: float
    gross_pnl_usd: float
    slippage_usd: float
    fees_usd: float
    funding_pnl_usd: float
    net_pnl_usd: float
    r_multiple: float
    f_expected: int
    f_matched: int
    f_missing: int
    is_eod: bool


@dataclass
class SummaryRow:
    label: str
    variant: VariantName
    exit_mode: ExitMode
    trades: int
    win_rate_pct: float
    avg_win_r: float
    avg_loss_r: float
    gross_pf: float | None
    net_pf: float | None
    net_exp_r: float
    sum_r: float
    net_usd: float
    net_pct: float
    max_dd_pct: float
    sharpe: float
    max_pos: int
    max_risk_pct: float
    fund_cov_pct: float | None
    f_matched: int
    f_expected: int
    eod_count: int
    skipped_sym: int
    trade_list: list[OOSTrade]


def _series_to_utc_ns(series: pd.Series) -> np.ndarray:
    utc_s = (
        series.dt.tz_convert("UTC")
        if isinstance(series.dtype, pd.DatetimeTZDtype)
        else pd.to_datetime(series, utc=True)
    )
    return utc_s.dt.as_unit("ns").to_numpy(dtype=np.int64, copy=False)


def _dt_to_utc_ns(dt: object) -> int:
    return int(pd.Timestamp(dt).tz_convert("UTC").as_unit("ns").value)


def _ns_to_dt(ns: int) -> datetime:
    return pd.Timestamp(ns, unit="ns", tz="UTC").to_pydatetime()


def _fmt_pf(pf: float | None) -> str:
    return "INF" if pf is None else f"{pf:.2f}"


def _fmt_cov(cov: float | None) -> str:
    return "N/A" if cov is None else f"{cov:.1f}%"


def _profit_factor(vals: list[float]) -> float | None:
    if not vals:
        return 0.0
    arr = np.asarray(vals, dtype=np.float64)
    wins = float(arr[arr > 0.0].sum())
    losses = abs(float(arr[arr < 0.0].sum()))
    if losses == 0.0:
        return None if wins > 0.0 else 0.0
    return wins / losses


def _apply_slippage(price: float, direction: Direction, is_entry: bool, slip_pct: float) -> float:
    if slip_pct == 0.0:
        return price
    is_buy = (direction is Direction.LONG and is_entry) or (
        direction is Direction.SHORT and not is_entry
    )
    return price * (1.0 + slip_pct) if is_buy else price * (1.0 - slip_pct)


# =============================================================================
# Frozen Causal 1W Macro S/R Builder (left=4, right=4, tol=0.40, max_width=0.35)
# =============================================================================


def _detect_weekly_macro_pivots(
    w_df: pd.DataFrame, *, left: int = 4, right: int = 4, atr_period: int = 14
) -> list[WeeklyPivot]:
    if w_df.empty:
        return []
    df = ensure_close_time_utc(w_df, "1w").sort_values("timestamp").reset_index(drop=True)
    atr_arr = compute_atr(df, period=atr_period).to_numpy(dtype=np.float64, copy=True)
    close_ns = _series_to_utc_ns(df["close_time_utc"])
    opens = df["open"].to_numpy(dtype=np.float64, copy=False)
    highs = df["high"].to_numpy(dtype=np.float64, copy=False)
    lows = df["low"].to_numpy(dtype=np.float64, copy=False)
    closes = df["close"].to_numpy(dtype=np.float64, copy=False)

    pivots: list[WeeklyPivot] = []
    for conf_idx in range(left + right, len(df)):
        p = conf_idx - right
        p_atr = float(atr_arr[p])
        if not np.isfinite(p_atr) or p_atr <= 0.0:
            continue
        if highs[p] > float(np.max(highs[p - left : p])) and highs[p] >= float(
            np.max(highs[p + 1 : conf_idx + 1])
        ):
            b_lo = float(max(opens[p], closes[p]))
            b_hi = float(highs[p])
            pivots.append(
                WeeklyPivot("HIGH", p, int(close_ns[conf_idx]), b_lo, b_hi, 0.5 * (b_lo + b_hi), p_atr)
            )
        if lows[p] < float(np.min(lows[p - left : p])) and lows[p] <= float(
            np.min(lows[p + 1 : conf_idx + 1])
        ):
            b_lo = float(lows[p])
            b_hi = float(min(opens[p], closes[p]))
            pivots.append(
                WeeklyPivot("LOW", p, int(close_ns[conf_idx]), b_lo, b_hi, 0.5 * (b_lo + b_hi), p_atr)
            )
    pivots.sort(key=lambda pv: (pv.confirmed_time_ns, pv.pivot_idx, pv.kind))
    return pivots


def _clamp_box(lo: float, hi: float, center: float, max_width: float) -> tuple[float, float]:
    if hi - lo <= max_width:
        return lo, hi
    half = 0.5 * max_width
    new_lo = max(lo, center - half)
    new_hi = min(hi, center + half)
    if new_hi - new_lo > max_width:
        new_lo = center - half
        new_hi = center + half
    return min(new_lo, new_hi), max(new_lo, new_hi)


def _get_causal_macro_1w_zones(
    pivots: list[WeeklyPivot],
    as_of_ns: int,
    *,
    cluster_tol_atr: float = 0.40,
    max_width_atr: float = 0.35,
) -> list[WeeklySRZone]:
    clusters: list[dict[str, object]] = []
    for pv in pivots:
        if pv.confirmed_time_ns > as_of_ns:
            break
        tol = cluster_tol_atr * pv.atr_14
        best_idx = -1
        best_dist = float("inf")
        for idx, cl in enumerate(clusters):
            dist = abs(pv.center - float(cl["center"]))  # type: ignore[arg-type]
            if dist <= tol and dist < best_dist:
                best_dist = dist
                best_idx = idx
        max_w = max_width_atr * pv.atr_14
        if best_idx < 0:
            z_lo, z_hi = _clamp_box(pv.box_low, pv.box_high, pv.center, max_w)
            clusters.append(
                {
                    "lo": z_lo,
                    "hi": z_hi,
                    "sum": pv.center,
                    "center": pv.center,
                    "cnt": 1,
                    "last": pv.confirmed_time_ns,
                }
            )
        else:
            cl = clusters[best_idx]
            cnt = int(cl["cnt"]) + 1  # type: ignore[arg-type]
            csum = float(cl["sum"]) + pv.center  # type: ignore[arg-type]
            ctr = csum / cnt
            z_lo, z_hi = _clamp_box(
                min(float(cl["lo"]), pv.box_low),  # type: ignore[arg-type]
                max(float(cl["hi"]), pv.box_high),  # type: ignore[arg-type]
                ctr,
                max_w,
            )
            cl["lo"] = z_lo
            cl["hi"] = z_hi
            cl["sum"] = csum
            cl["center"] = ctr
            cl["cnt"] = cnt
            cl["last"] = max(int(cl["last"]), pv.confirmed_time_ns)  # type: ignore[arg-type]

    zones = [
        WeeklySRZone(
            zone_low=float(cl["lo"]),  # type: ignore[arg-type]
            zone_high=float(cl["hi"]),  # type: ignore[arg-type]
            center=float(cl["center"]),  # type: ignore[arg-type]
            touch_count=int(cl["cnt"]),  # type: ignore[arg-type]
            last_confirmed_ns=int(cl["last"]),  # type: ignore[arg-type]
        )
        for cl in clusters
    ]
    for z in zones:
        assert z.last_confirmed_ns <= as_of_ns, "Macro 1W look-ahead violation!"
    return zones


# =============================================================================
# Causal Full-History Candidate Preparation (1h & 4h)
# =============================================================================


def load_full_causal_pool(
    config_path: str,
) -> tuple[
    dict[str, pd.Timestamp],
    dict[str, pd.Timestamp],
    dict[tuple[str, str], StreamCache],
    list[Candidate],
    BacktestConfig,
    RiskConfig,
    int,
]:
    """Build strictly causal full-history features and Setup B candidates for 1h & 4h."""
    settings = load_settings(config_path)
    symbols = settings.symbols
    bt_cfg = settings.backtest
    risk_cfg = settings.risk
    cooldown_bars = settings.strategy.signal_cooldown_bars

    raw: dict[tuple[str, str], pd.DataFrame] = {}
    streams_by_tf: dict[str, list[StreamInput]] = {}
    for sym in symbols:
        for tf in settings.timeframes:
            df = load_ohlcv(settings.data_dir, settings.exchange_id, sym, tf)
            if df.empty:
                continue
            raw[(sym, tf)] = df
            if tf in VAL_TFS:
                st = prepare_stream_input(
                    symbol=sym, entry_tf=tf, entry_df=df, signals=[], compute_features=False
                )
                streams_by_tf.setdefault(tf, []).append(st)

    split_by_tf: dict[str, pd.Timestamp] = {}
    end_by_tf: dict[str, pd.Timestamp] = {}
    for tf in VAL_TFS:
        _, split_dt, end_dt = compute_chronological_split_time(
            streams_by_tf[tf], oos_split_ratio=bt_cfg.oos_split_ratio
        )
        split_by_tf[tf] = pd.Timestamp(split_dt).tz_convert("UTC")
        end_by_tf[tf] = pd.Timestamp(end_dt).tz_convert("UTC")

    # Verify exact frozen cutoffs matching run_backtest.py and all IS audits.
    assert split_by_tf["1h"] == pd.Timestamp("2026-08-16 03:00:00+00:00"), split_by_tf["1h"]
    assert split_by_tf["4h"] == pd.Timestamp("2026-04-27 20:00:00+00:00"), split_by_tf["4h"]

    fast_strat_cfg = settings.strategy.model_copy(
        update={"signal_cooldown_bars": 0, "sr_timeframes": ["1d"]}
    )
    engine = StrategyEngine(strategy_config=fast_strat_cfg, risk_config=risk_cfg)

    funding_by_sym = {
        sym: FundingSchedule.from_dataframe(
            load_funding_rates(settings.data_dir, settings.exchange_id, sym)
        )
        for sym in symbols
    }
    w_pivots_by_sym = {
        sym: _detect_weekly_macro_pivots(raw[(sym, "1w")], left=4, right=4, atr_period=14)
        for sym in symbols
    }

    caches: dict[tuple[str, str], StreamCache] = {}
    pool: list[Candidate] = []

    for sym in symbols:
        w_pivots = w_pivots_by_sym[sym]
        d1_feat = compute_timeframe_features(raw[(sym, "1d")], config=settings.strategy)
        for tf in VAL_TFS:
            entry_df = raw[(sym, tf)]
            entry_ms = timeframe_to_ms(tf)
            htf_dfs = {
                h_tf: raw[(sym, h_tf)]
                for h_tf in settings.timeframes
                if timeframe_to_ms(h_tf) > entry_ms and (sym, h_tf) in raw
            }

            t0 = time.perf_counter()
            entry_feat = compute_timeframe_features(entry_df, config=settings.strategy)
            aligned = build_mtf_frame(entry_feat, ltf_timeframe=tf, htf_frames={"1d": d1_feat})

            open_ns = _series_to_utc_ns(aligned["timestamp"])
            close_ns = _series_to_utc_ns(aligned["close_time_utc"])
            closes = aligned["close"].to_numpy(dtype=np.float64, copy=True)
            ema_200 = aligned["ema_200"].to_numpy(dtype=np.float64, copy=True)

            caches[(sym, tf)] = StreamCache(
                symbol=sym,
                entry_tf=tf,
                open_ns=open_ns,
                close_ns=close_ns,
                opens=aligned["open"].to_numpy(dtype=np.float64, copy=True),
                highs=aligned["high"].to_numpy(dtype=np.float64, copy=True),
                lows=aligned["low"].to_numpy(dtype=np.float64, copy=True),
                closes=closes,
                band_lower=aligned["band_lower"].to_numpy(dtype=np.float64, copy=True),
                band_upper=aligned["band_upper"].to_numpy(dtype=np.float64, copy=True),
                funding=funding_by_sym[sym],
                n_bars=len(aligned),
            )

            close_to_idx = {int(c): i for i, c in enumerate(close_ns)}
            emitted = engine.evaluate_closed_bars(
                symbol=sym,
                entry_tf=tf,
                entry_df=entry_df,
                htf_dfs=htf_dfs,
                include_potential=False,
                include_vetoed=True,
                include_invalidations=False,
            )

            oos_cnt = 0
            split_ns = int(split_by_tf[tf].as_unit("ns").value)
            for sig in emitted:
                if sig.setup_type is not SetupType.B_BREAK_RETEST:
                    continue
                sig_ns = _dt_to_utc_ns(sig.timestamp_utc)
                b_idx = close_to_idx[sig_ns]
                if not np.isfinite(float(ema_200[b_idx])):
                    continue

                tags = frozenset(
                    r.split(":", maxsplit=1)[0].strip()
                    for r in sig.veto_reasons
                    if not r.startswith("SIGNAL_COOLDOWN")
                )
                if "INVALID_SL_GEOMETRY" in tags or tags.intersection(BASE_SAFETY_VETOS):
                    continue

                cl = float(closes[b_idx])
                sl_dist_sig = abs(cl - float(sig.sl_price))
                row = aligned.iloc[b_idx]
                d_state_raw = row.get("htf_1d_band_state")
                d_chop_raw = row.get("htf_1d_is_choppy")
                d_lo_raw = row.get("htf_1d_band_lower")
                d_up_raw = row.get("htf_1d_band_upper")

                d_state = int(d_state_raw) if (d_state_raw is not None and not pd.isna(d_state_raw)) else 0
                d_chop = bool(d_chop_raw) if (d_chop_raw is not None and not pd.isna(d_chop_raw)) else False
                d_lo = float(d_lo_raw) if (d_lo_raw is not None and not pd.isna(d_lo_raw)) else float("nan")
                d_up = float(d_up_raw) if (d_up_raw is not None and not pd.isna(d_up_raw)) else float("nan")

                is_ct_1d = (not d_chop) and d_state in (1, -1) and (d_state == -sig.direction.sign)
                room_1d_r: float | None = None
                if is_ct_1d and sl_dist_sig > 0.0:
                    if sig.direction is Direction.LONG and np.isfinite(d_lo):
                        room_1d_r = (d_lo - cl) / sl_dist_sig
                    elif sig.direction is Direction.SHORT and np.isfinite(d_up):
                        room_1d_r = (cl - d_up) / sl_dist_sig

                w_zones = _get_causal_macro_1w_zones(w_pivots, sig_ns)
                inside_1w = any(z.zone_low <= cl <= z.zone_high for z in w_zones)

                pool.append(
                    Candidate(
                        signal=sig,
                        symbol=sym,
                        entry_tf=tf,
                        bar_idx=b_idx,
                        bar_close_ns=sig_ns,
                        is_countertrend_1d=is_ct_1d,
                        room_to_d1_r=room_1d_r,
                        inside_1w_macro=inside_1w,
                    )
                )
                if b_idx + 1 < len(open_ns) and int(open_ns[b_idx + 1]) > split_ns:
                    oos_cnt += 1

            print(
                f"[prep] {sym:<14} {tf:<4} bars={len(entry_df):>5} "
                f"oos_raw_B={oos_cnt:>3} ({time.perf_counter() - t0:.2f}s)",
                flush=True,
            )

    return split_by_tf, end_by_tf, caches, pool, bt_cfg, risk_cfg, cooldown_bars


def _filter_frozen_variant(pool: list[Candidate], variant: VariantName) -> list[Candidate]:
    b2 = [
        c
        for c in pool
        if (not c.is_countertrend_1d)
        or (c.entry_tf == "1h" and c.room_to_d1_r is not None and c.room_to_d1_r >= 1.5)
    ]
    if variant == "B2":
        return b2
    return [c for c in b2 if not c.inside_1w_macro]


def _apply_causal_cooldown(cands: list[Candidate], cooldown_bars: int) -> list[Candidate]:
    """Apply non-resetting cooldown=3 chronologically across full history (causal across split)."""
    by_stream: dict[tuple[str, str], list[Candidate]] = {}
    for c in cands:
        by_stream.setdefault((c.symbol, c.entry_tf), []).append(c)
    out: list[Candidate] = []
    for key in sorted(by_stream):
        last_by_dir: dict[Direction, int] = {}
        for c in sorted(by_stream[key], key=lambda x: (x.bar_idx, x.signal.direction.value)):
            d = c.signal.direction
            prev = last_by_dir.get(d)
            if prev is not None and (c.bar_idx - prev) <= cooldown_bars:
                continue
            last_by_dir[d] = c.bar_idx
            out.append(c)
    return out


# =============================================================================
# Frozen Variant A Simulator (X1 & X3, Pessimistic Intrabar, Real 8h Funding)
# =============================================================================


def _simulate_trade(
    *,
    cand: Candidate,
    cache: StreamCache,
    exit_mode: ExitMode,
    bt_cfg: BacktestConfig,
    risk_cfg: RiskConfig,
    equity_at_entry: float,
) -> OOSTrade | None:
    entry_idx = cand.bar_idx + 1
    if entry_idx >= cache.n_bars or equity_at_entry <= 0.0:
        return None

    sig = cand.signal
    direction = sig.direction
    raw_entry = float(cache.opens[entry_idx])
    sl_px = float(sig.sl_price)
    if (direction is Direction.LONG and raw_entry <= sl_px) or (
        direction is Direction.SHORT and raw_entry >= sl_px
    ):
        return None

    sl_dist = abs(raw_entry - sl_px)
    sl_dist_pct = sl_dist / raw_entry
    denom = sl_dist_pct + risk_cfg.est_round_trip_cost_pct
    init_risk_usd = equity_at_entry * sig.effective_risk_pct
    raw_notional = (init_risk_usd / denom) if denom > 0.0 else 0.0
    entry_notional = min(raw_notional, equity_at_entry * risk_cfg.max_leverage)
    entry_qty = entry_notional / raw_entry

    entry_fill = _apply_slippage(raw_entry, direction, True, bt_cfg.slippage_pct)
    entry_slip = entry_qty * abs(entry_fill - raw_entry)
    entry_fee = entry_qty * entry_fill * bt_cfg.taker_fee_pct

    buf = bt_cfg.breakeven_fee_buffer_pct
    be_stop_px = entry_fill * (1.0 + buf) if direction is Direction.LONG else entry_fill * (1.0 - buf)
    tp_15_px = raw_entry + 1.5 * sl_dist if direction is Direction.LONG else raw_entry - 1.5 * sl_dist
    tp_20_px = raw_entry + 2.0 * sl_dist if direction is Direction.LONG else raw_entry - 2.0 * sl_dist

    tp1_hit = False
    tp1_qty = 0.0
    tp1_fee = 0.0
    tp1_time_ns: int | None = None
    tp1_delta = 0.0

    last_bar = cache.n_bars - 1
    exit_idx = last_bar
    exit_reason = "END_OF_DATA"
    rem_raw_exit = float(cache.closes[last_bar])
    is_maker_exit = False
    is_eod = False

    for b in range(entry_idx, cache.n_bars):
        o_px = float(cache.opens[b])
        h_px = float(cache.highs[b])
        l_px = float(cache.lows[b])
        c_px = float(cache.closes[b])
        is_last = b == last_bar

        if exit_mode == "X3":
            if (direction is Direction.LONG and l_px <= sl_px) or (
                direction is Direction.SHORT and h_px >= sl_px
            ):
                rem_raw_exit = min(o_px, sl_px) if direction is Direction.LONG else max(o_px, sl_px)
                exit_idx = b
                exit_reason = "SL"
                is_maker_exit = False
                break
            if (direction is Direction.LONG and h_px >= tp_20_px) or (
                direction is Direction.SHORT and l_px <= tp_20_px
            ):
                rem_raw_exit = tp_20_px
                exit_idx = b
                exit_reason = "TP_2R"
                is_maker_exit = True
                break
        else:  # X1: 50%@1.5R + BE + Band Trail
            if not tp1_hit:
                if (direction is Direction.LONG and l_px <= sl_px) or (
                    direction is Direction.SHORT and h_px >= sl_px
                ):
                    rem_raw_exit = min(o_px, sl_px) if direction is Direction.LONG else max(o_px, sl_px)
                    exit_idx = b
                    exit_reason = "SL"
                    is_maker_exit = False
                    break
                if (direction is Direction.LONG and h_px >= tp_15_px) or (
                    direction is Direction.SHORT and l_px <= tp_15_px
                ):
                    tp1_hit = True
                    tp1_qty = entry_qty * bt_cfg.tp1_partial_pct
                    tp1_fee = tp1_qty * tp_15_px * bt_cfg.maker_fee_pct
                    tp1_time_ns = int(cache.close_ns[b])
                    tp1_delta = (
                        direction.sign * tp1_qty * (tp_15_px - entry_fill)
                        - tp1_fee
                        - entry_fee * bt_cfg.tp1_partial_pct
                    )
                    if is_last:
                        exit_idx = b
                        exit_reason = "TP1_THEN_EOD"
                        rem_raw_exit = c_px
                        is_maker_exit = False
                        is_eod = True
                        break
                    continue
            else:
                if (direction is Direction.LONG and l_px <= be_stop_px) or (
                    direction is Direction.SHORT and h_px >= be_stop_px
                ):
                    rem_raw_exit = (
                        min(o_px, be_stop_px) if direction is Direction.LONG else max(o_px, be_stop_px)
                    )
                    exit_idx = b
                    exit_reason = "TP1_THEN_BE"
                    is_maker_exit = False
                    break
                b_lo = float(cache.band_lower[b])
                b_up = float(cache.band_upper[b])
                breached = (
                    (direction is Direction.LONG and np.isfinite(b_lo) and c_px < b_lo)
                    or (direction is Direction.SHORT and np.isfinite(b_up) and c_px > b_up)
                )
                if breached:
                    rem_raw_exit = c_px
                    exit_idx = b
                    exit_reason = "TP1_THEN_BAND_EXIT"
                    is_maker_exit = False
                    break

        if is_last:
            exit_idx = b
            exit_reason = "TP1_THEN_EOD" if tp1_hit else "END_OF_DATA"
            rem_raw_exit = c_px
            is_maker_exit = False
            is_eod = True
            break

    rem_qty = entry_qty - tp1_qty if tp1_hit else entry_qty
    exit_slip_pct = 0.0 if is_maker_exit else bt_cfg.slippage_pct
    exit_fee_rate = bt_cfg.maker_fee_pct if is_maker_exit else bt_cfg.taker_fee_pct
    rem_exit_fill = _apply_slippage(rem_raw_exit, direction, False, exit_slip_pct)
    rem_slip = rem_qty * abs(rem_exit_fill - rem_raw_exit)
    rem_fee = rem_qty * rem_exit_fill * exit_fee_rate

    gross_tp1 = direction.sign * tp1_qty * (tp_15_px - raw_entry) if tp1_hit else 0.0
    gross_rem = direction.sign * rem_qty * (rem_raw_exit - raw_entry)
    gross_pnl = gross_tp1 + gross_rem
    slip_usd = entry_slip + rem_slip
    fees_usd = entry_fee + tp1_fee + rem_fee

    entry_time_ns = int(cache.open_ns[entry_idx])
    exit_time_ns = int(cache.close_ns[exit_idx])
    runner_notional = entry_notional * (1.0 - bt_cfg.tp1_partial_pct)
    funding_pnl, f_exp, f_match, f_miss = cache.funding.accrue(
        direction=direction,
        entry_ns=entry_time_ns,
        exit_ns=exit_time_ns,
        entry_notional_usd=entry_notional,
        runner_notional_usd=runner_notional,
        tp1_hit=tp1_hit,
        tp1_ns=tp1_time_ns,
    )
    net_pnl = gross_pnl - slip_usd - fees_usd + funding_pnl

    filled_pnl = (
        (direction.sign * tp1_qty * (tp_15_px - entry_fill) if tp1_hit else 0.0)
        + direction.sign * rem_qty * (rem_exit_fill - entry_fill)
    )
    if abs(net_pnl - (filled_pnl - fees_usd + funding_pnl)) > max(1e-9, 1e-11 * entry_notional):
        raise RuntimeError(f"PnL accounting identity error on {sig.signal_id}")

    return OOSTrade(
        signal_id=sig.signal_id,
        symbol=cand.symbol,
        entry_tf=cand.entry_tf,
        direction=direction.value,
        is_countertrend_1d=cand.is_countertrend_1d,
        entry_bar_idx=entry_idx,
        entry_time_ns=entry_time_ns,
        exit_bar_idx=exit_idx,
        exit_time_ns=exit_time_ns,
        tp1_hit=tp1_hit,
        tp1_time_ns=tp1_time_ns,
        tp1_realized_delta=tp1_delta,
        exit_reason=exit_reason,
        equity_at_entry_usd=equity_at_entry,
        initial_risk_usd=init_risk_usd,
        gross_pnl_usd=gross_pnl,
        slippage_usd=slip_usd,
        fees_usd=fees_usd,
        funding_pnl_usd=funding_pnl,
        net_pnl_usd=net_pnl,
        r_multiple=net_pnl / init_risk_usd,
        f_expected=f_exp,
        f_matched=f_match,
        f_missing=f_miss,
        is_eod=is_eod,
    )


def _compute_sharpe_all_days(
    *,
    curve: list[EquityPoint],
    initial_equity: float,
    start_utc: datetime,
    end_utc: datetime,
) -> float:
    daily_r, _ = compute_daily_returns_all_calendar_days(
        equity_curve=curve,
        initial_equity_usd=initial_equity,
        start_utc=start_utc,
        end_utc=end_utc,
    )
    if len(daily_r) < 2:
        return 0.0
    std = float(np.std(daily_r, ddof=1))
    if std <= 1e-15:
        return 0.0
    return float(np.mean(daily_r) / std * math.sqrt(365.0))


def run_oos_simulation(
    *,
    label: str,
    variant: VariantName,
    exit_mode: ExitMode,
    cooled_cands: list[Candidate],
    caches: dict[tuple[str, str], StreamCache],
    min_entry_ns_by_tf: dict[str, int],
    window_start_utc: datetime,
    window_end_utc: datetime,
    bt_cfg: BacktestConfig,
    risk_cfg: RiskConfig,
    one_per_symbol: bool = True,
) -> SummaryRow:
    """Run strictly chronological compounding OOS simulation starting from $10,000.

    Only entries with ``entry_time_ns > min_entry_ns_by_tf[tf]`` are admitted.
    """
    init_eq = float(bt_cfg.initial_equity_usd)
    entries: list[tuple[int, int, str, Candidate]] = []
    for c in cooled_cands:
        if c.entry_tf not in min_entry_ns_by_tf:
            continue
        cache = caches[(c.symbol, c.entry_tf)]
        e_idx = c.bar_idx + 1
        if e_idx >= cache.n_bars:
            continue
        e_ns = int(cache.open_ns[e_idx])
        if e_ns <= min_entry_ns_by_tf[c.entry_tf]:
            continue
        entries.append((e_ns, TF_PRIORITY.get(c.entry_tf, 9), c.symbol, c))
    entries.sort(key=lambda item: (item[0], item[1], item[2]))

    active: dict[tuple[str, ...], OOSTrade] = {}
    closed: list[OOSTrade] = []
    equity = init_eq
    peak_eq = init_eq
    max_dd_pct = 0.0
    cum_r = 0.0
    max_pos = 0
    max_risk_pct = 0.0
    skipped_sym = 0

    curve: list[EquityPoint] = [
        EquityPoint(
            timestamp_utc=window_start_utc,
            equity_usd=init_eq,
            drawdown_pct=0.0,
            cumulative_r=0.0,
            event_type="INIT",
        )
    ]

    def _flush_exits(up_to_ns: int) -> None:
        nonlocal equity, peak_eq, max_dd_pct, cum_r
        due = sorted(
            [(k, tr) for k, tr in active.items() if tr.exit_time_ns <= up_to_ns],
            key=lambda kv: (kv[1].exit_time_ns, kv[1].entry_time_ns, kv[1].signal_id),
        )
        for k, tr in due:
            del active[k]
            equity += tr.net_pnl_usd
            cum_r += tr.r_multiple
            peak_eq = max(peak_eq, equity)
            dd = ((peak_eq - equity) / peak_eq * 100.0) if peak_eq > 0.0 else 0.0
            max_dd_pct = max(max_dd_pct, dd)
            curve.append(
                EquityPoint(
                    timestamp_utc=_ns_to_dt(tr.exit_time_ns),
                    equity_usd=equity,
                    drawdown_pct=max(0.0, dd),
                    cumulative_r=cum_r,
                    event_type="EXIT",
                    signal_id=tr.signal_id,
                    symbol=tr.symbol,
                    entry_tf=tr.entry_tf,
                )
            )
            closed.append(tr)

    for e_ns, _, sym, cand in entries:
        assert e_ns > min_entry_ns_by_tf[cand.entry_tf], "IS trade leaked into OOS!"
        _flush_exits(e_ns)
        slot_key: tuple[str, ...] = (sym,) if one_per_symbol else (sym, cand.entry_tf)
        if slot_key in active:
            skipped_sym += 1
            continue
        tr = _simulate_trade(
            cand=cand,
            cache=caches[(sym, cand.entry_tf)],
            exit_mode=exit_mode,
            bt_cfg=bt_cfg,
            risk_cfg=risk_cfg,
            equity_at_entry=equity,
        )
        if tr is None:
            continue
        active[slot_key] = tr
        max_pos = max(max_pos, len(active))
        if equity > 0.0:
            r_pct = sum(t.initial_risk_usd for t in active.values()) / equity * 100.0
            max_risk_pct = max(max_risk_pct, r_pct)

    if active:
        _flush_exits(max(t.exit_time_ns for t in active.values()) + 1)

    n = len(closed)
    wins = [t for t in closed if t.net_pnl_usd > 0.0]
    losses = [t for t in closed if t.net_pnl_usd < 0.0]
    net_usd = sum(t.net_pnl_usd for t in closed)
    f_exp = sum(t.f_expected for t in closed)
    f_match = sum(t.f_matched for t in closed)

    sharpe = _compute_sharpe_all_days(
        curve=curve,
        initial_equity=init_eq,
        start_utc=window_start_utc,
        end_utc=window_end_utc,
    )

    return SummaryRow(
        label=label,
        variant=variant,
        exit_mode=exit_mode,
        trades=n,
        win_rate_pct=(len(wins) / n * 100.0) if n > 0 else 0.0,
        avg_win_r=float(np.mean([t.r_multiple for t in wins])) if wins else 0.0,
        avg_loss_r=float(np.mean([t.r_multiple for t in losses])) if losses else 0.0,
        gross_pf=_profit_factor([t.gross_pnl_usd for t in closed]),
        net_pf=_profit_factor([t.net_pnl_usd for t in closed]),
        net_exp_r=float(np.mean([t.r_multiple for t in closed])) if n > 0 else 0.0,
        sum_r=sum(t.r_multiple for t in closed),
        net_usd=net_usd,
        net_pct=net_usd / init_eq * 100.0,
        max_dd_pct=max_dd_pct,
        sharpe=sharpe,
        max_pos=max_pos,
        max_risk_pct=max_risk_pct,
        fund_cov_pct=(f_match / f_exp * 100.0) if f_exp > 0 else None,
        f_matched=f_match,
        f_expected=f_exp,
        eod_count=sum(1 for t in closed if t.is_eod),
        skipped_sym=skipped_sym,
        trade_list=closed,
    )


# =============================================================================
# Formatting & Automatic Pass/Fail Gate Evaluation
# =============================================================================


def _print_portfolio_table(title: str, rows: list[SummaryRow]) -> None:
    print(f"\n--- {title} ---")
    hdr = (
        f"{'Variant':<24} {'Trd':>4} {'Win%':>6} {'AvgW(R)':>7} {'AvgL(R)':>7} "
        f"{'GrsPF':>6} {'NetPF':>6} {'NetExpR':>8} {'Sum(R)':>7} {'NetUSD':>10} "
        f"{'Net%':>7} {'MaxDD%':>7} {'Sharpe':>6} {'MaxPos':>6} {'MaxRsk%':>7} {'FundCov%':>8}"
    )
    print(hdr)
    print("-" * len(hdr))
    for r in rows:
        print(
            f"{r.label:<24} {r.trades:>4} {r.win_rate_pct:>5.1f}% "
            f"{r.avg_win_r:>+7.2f} {r.avg_loss_r:>+7.2f} "
            f"{_fmt_pf(r.gross_pf):>6} {_fmt_pf(r.net_pf):>6} "
            f"{r.net_exp_r:>+8.3f} {r.sum_r:>+7.2f} {r.net_usd:>+10,.2f} "
            f"{r.net_pct:>+6.2f}% {r.max_dd_pct:>6.2f}% {r.sharpe:>+6.2f} "
            f"{r.max_pos:>6} {r.max_risk_pct:>6.2f}% {_fmt_cov(r.fund_cov_pct):>8}"
        )
    for r in rows:
        ex_cnt = Counter(t.exit_reason for t in r.trade_list)
        ex_str = ", ".join(f"{k}={v}" for k, v in sorted(ex_cnt.items()))
        print(
            f"  [{r.variant}+{r.exit_mode}] skip_sym={r.skipped_sym}, eod={r.eod_count}, "
            f"fund={r.f_matched}/{r.f_expected} | {ex_str}"
        )


def _print_per_symbol(title: str, rows: list[SummaryRow], symbols: list[str]) -> None:
    print(f"\n--- {title} ---")
    hdr = (
        f"{'Variant':<10} {'Symbol':<15} {'Trd':>4} {'Win%':>6} {'GrsPF':>6} "
        f"{'NetPF':>6} {'NetExpR':>8} {'Sum(R)':>8} {'NetUSD':>10}"
    )
    print(hdr)
    print("-" * len(hdr))
    for r in rows:
        tag = f"{r.variant}+{r.exit_mode}"
        for sym in symbols:
            sub = [t for t in r.trade_list if t.symbol == sym]
            n = len(sub)
            if n == 0:
                print(
                    f"{tag:<10} {sym:<15} {0:>4} {'0.0%':>6} {'0.00':>6} "
                    f"{'0.00':>6} {'+0.000':>8} {'+0.00':>8} {'+0.00':>10}"
                )
                continue
            wins = sum(1 for t in sub if t.net_pnl_usd > 0.0)
            gpf = _profit_factor([t.gross_pnl_usd for t in sub])
            npf = _profit_factor([t.net_pnl_usd for t in sub])
            exp_r = float(np.mean([t.r_multiple for t in sub]))
            print(
                f"{tag:<10} {sym:<15} {n:>4} {wins / n * 100:>5.1f}% {_fmt_pf(gpf):>6} "
                f"{_fmt_pf(npf):>6} {exp_r:>+8.3f} {sum(t.r_multiple for t in sub):>+8.2f} "
                f"{sum(t.net_pnl_usd for t in sub):>+10,.2f}"
            )


def _pf_ge(pf: float | None, threshold: float) -> bool:
    if pf is None:
        return True  # INF (all wins, 0 losses)
    return pf >= threshold


def _pf_gt(pf_a: float | None, pf_b: float | None) -> bool:
    if pf_a is None and pf_b is None:
        return False
    if pf_a is None:
        return True
    if pf_b is None:
        return False
    return pf_a > pf_b


def _print_gate_report(
    scope_name: str,
    row_b3: SummaryRow,
    row_b2: SummaryRow,
    symbols: list[str],
    row_b3_x1: SummaryRow,
    row_b2_x1: SummaryRow,
) -> None:
    print(f"\n--- Gate-Evaluatie: {scope_name} ---")
    for name, cand, ctrl in (
        ("B3 + X3 (PRIMAIRE KANDIDAAT)", row_b3, row_b2),
        ("B2 + X3 (ANTI-SNOOPING CONTROLE)", row_b2, None),
    ):
        g1 = _pf_ge(cand.net_pf, 1.15) and cand.net_exp_r >= 0.05
        coin_pfs: dict[str, float | None] = {}
        coins_passing = 0
        for sym in symbols:
            sub = [t for t in cand.trade_list if t.symbol == sym]
            cpf = _profit_factor([t.net_pnl_usd for t in sub])
            coin_pfs[sym.split("/", maxsplit=1)[0]] = cpf
            if len(sub) > 0 and _pf_ge(cpf, 0.95):
                coins_passing += 1
        g2 = coins_passing >= 2
        g3 = cand.max_dd_pct <= 15.0

        coin_str = ", ".join(f"{k}={_fmt_pf(v)}" for k, v in coin_pfs.items())
        print(f"\n  [{name}]")
        print(
            f"    Gate 1 (NetPF>=1.15 & NetExpR>=+0.05): {'PASS' if g1 else 'FAIL'}  "
            f"(NetPF={_fmt_pf(cand.net_pf)}, NetExpR={cand.net_exp_r:+.3f}R)"
        )
        print(
            f"    Gate 2 (>=2/3 coins NetPF>=0.95)     : {'PASS' if g2 else 'FAIL'}  "
            f"({coins_passing}/3: {coin_str})"
        )
        print(
            f"    Gate 3 (MaxDD <= 15.0%)              : {'PASS' if g3 else 'FAIL'}  "
            f"(MaxDD={cand.max_dd_pct:.2f}%)"
        )
        if ctrl is not None:
            g4_pf = _pf_gt(cand.net_pf, ctrl.net_pf)
            g4_dd = cand.max_dd_pct < ctrl.max_dd_pct
            g4 = g4_pf and g4_dd
            print(
                f"    Gate 4 (B3 > B2 op NetPF & MaxDD%)   : {'PASS' if g4 else 'FAIL'}  "
                f"(NetPF {_fmt_pf(cand.net_pf)} vs {_fmt_pf(ctrl.net_pf)}; "
                f"MaxDD {cand.max_dd_pct:.2f}% vs {ctrl.max_dd_pct:.2f}%)"
            )
            all_ok = g1 and g2 and g3 and g4
            verdict = "PASS (ALLE 4 GATES)" if all_ok else "FAIL"
        else:
            all_ok = g1 and g2 and g3
            verdict = "PASS (GATES 1-3)" if all_ok else "FAIL"
        print(f"    ==> EINDOORDEEL                      : {verdict}")

    # Extra info line for Gate 4 on X1 pair
    g4_x1 = _pf_gt(row_b3_x1.net_pf, row_b2_x1.net_pf) and (row_b3_x1.max_dd_pct < row_b2_x1.max_dd_pct)
    print(
        f"\n  [Referentie X1 Gate 4: B3+X1 vs B2+X1] : {'PASS' if g4_x1 else 'FAIL'}  "
        f"(NetPF {_fmt_pf(row_b3_x1.net_pf)} vs {_fmt_pf(row_b2_x1.net_pf)}; "
        f"MaxDD {row_b3_x1.max_dd_pct:.2f}% vs {row_b2_x1.max_dd_pct:.2f}%)"
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="One-shot blind OOS (30%) validation for frozen v0.4 Setup B candidate."
    )
    parser.add_argument(
        "--config",
        type=str,
        default="config/settings.yaml",
        help="Path to YAML settings file (default: config/settings.yaml).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    t_start = time.perf_counter()

    split_by_tf, end_by_tf, caches, pool, bt_cfg, risk_cfg, cooldown_bars = load_full_causal_pool(
        args.config
    )
    symbols = sorted({k[0] for k in caches})

    cooled_by_var: dict[VariantName, list[Candidate]] = {
        "B2": _apply_causal_cooldown(_filter_frozen_variant(pool, "B2"), cooldown_bars),
        "B3": _apply_causal_cooldown(_filter_frozen_variant(pool, "B3"), cooldown_bars),
    }

    split_1h_ns = int(split_by_tf["1h"].as_unit("ns").value)
    split_4h_ns = int(split_by_tf["4h"].as_unit("ns").value)
    global_end_utc = max(end_by_tf["1h"], end_by_tf["4h"]).to_pydatetime()

    print("\n" + "=" * 130)
    print("EENMALIGE BLINDE OUT-OF-SAMPLE (30%) VALIDATIE — BEVROREN v0.4 KANDIDAAT (1h & 4h, Setup B only, Variant A)")
    print("=" * 130)
    print(
        f"OOS cutoffs : 4h > {split_by_tf['4h'].strftime('%Y-%m-%d %H:%M UTC')} (tot {end_by_tf['4h'].strftime('%Y-%m-%d %H:%M UTC')}) | "
        f"1h > {split_by_tf['1h'].strftime('%Y-%m-%d %H:%M UTC')} (tot {end_by_tf['1h'].strftime('%Y-%m-%d %H:%M UTC')})"
    )
    print("Config      : initial_equity=$10,000 | taker=0.05% | maker=0.02% | slip=0.02% | BE_buf=0.12% | cooldown=3 | max_1_per_symbol")

    # -------------------------------------------------------------------------
    # BLOK 1 — OOS Portfolio-Resultaat (1h + 4h, max 1 per symbol, $10,000)
    # -------------------------------------------------------------------------
    print("\n" + "=" * 130)
    print("BLOK 1 — OOS PORTFOLIO-RESULTAAT (1h + 4h, max_concurrent_positions_per_symbol = 1, tie-break 4h > 1h, start $10,000)")
    print("=" * 130)

    port_full: list[SummaryRow] = []
    port_shared: list[SummaryRow] = []
    for lbl, v, x in FROZEN_COMBOS:
        port_full.append(
            run_oos_simulation(
                label=lbl,
                variant=v,
                exit_mode=x,
                cooled_cands=cooled_by_var[v],
                caches=caches,
                min_entry_ns_by_tf={"4h": split_4h_ns, "1h": split_1h_ns},
                window_start_utc=split_by_tf["4h"].to_pydatetime(),
                window_end_utc=global_end_utc,
                bt_cfg=bt_cfg,
                risk_cfg=risk_cfg,
                one_per_symbol=True,
            )
        )
        port_shared.append(
            run_oos_simulation(
                label=lbl,
                variant=v,
                exit_mode=x,
                cooled_cands=cooled_by_var[v],
                caches=caches,
                min_entry_ns_by_tf={"4h": split_1h_ns, "1h": split_1h_ns},
                window_start_utc=split_by_tf["1h"].to_pydatetime(),
                window_end_utc=global_end_utc,
                bt_cfg=bt_cfg,
                risk_cfg=risk_cfg,
                one_per_symbol=True,
            )
        )

    _print_portfolio_table(
        "1A) Volledige OOS-combinatie (4h > 2026-04-27 20:00 UTC, 1h > 2026-08-16 03:00 UTC)",
        port_full,
    )
    _print_portfolio_table(
        "1B) Gedeelde strikte kalender-OOS (beide TFs > 2026-08-16 03:00 UTC)",
        port_shared,
    )

    # -------------------------------------------------------------------------
    # BLOK 2 — Geïsoleerde OOS per Timeframe (1h apart, 4h apart, rebased $10k)
    # -------------------------------------------------------------------------
    print("\n" + "=" * 130)
    print("BLOK 2 — GEÏSOLEERDE OOS PER TIMEFRAME (rebased $10,000) + IS vs. OOS NetPF DEGRADATIE")
    print("=" * 130)
    hdr_tf = (
        f"{'Variant':<24} {'Trd':>4} {'Win%':>6} {'AvgW(R)':>7} {'AvgL(R)':>7} "
        f"{'GrsPF':>6} {'IS_PF':>6} {'OOS_PF':>6} {'Delta':>7} {'NetExpR':>8} "
        f"{'Sum(R)':>7} {'NetUSD':>10} {'Net%':>7} {'MaxDD%':>7} {'Sharpe':>6} {'FundCov%':>8}"
    )
    for tf in ("1h", "4h"):
        cut_ns = split_1h_ns if tf == "1h" else split_4h_ns
        print(f"\n--- {tf.upper()} OOS (> {split_by_tf[tf].strftime('%Y-%m-%d %H:%M UTC')}, rebased $10,000) ---")
        print(hdr_tf)
        print("-" * len(hdr_tf))
        for lbl, v, x in FROZEN_COMBOS:
            r = run_oos_simulation(
                label=lbl,
                variant=v,
                exit_mode=x,
                cooled_cands=cooled_by_var[v],
                caches=caches,
                min_entry_ns_by_tf={tf: cut_ns},
                window_start_utc=split_by_tf[tf].to_pydatetime(),
                window_end_utc=end_by_tf[tf].to_pydatetime(),
                bt_cfg=bt_cfg,
                risk_cfg=risk_cfg,
                one_per_symbol=False,
            )
            is_pf = IS_REF_NET_PF[(tf, v, x)]
            delta_s = f"{(r.net_pf - is_pf):>+7.2f}" if r.net_pf is not None else "   +INF"
            print(
                f"{r.label:<24} {r.trades:>4} {r.win_rate_pct:>5.1f}% "
                f"{r.avg_win_r:>+7.2f} {r.avg_loss_r:>+7.2f} "
                f"{_fmt_pf(r.gross_pf):>6} {is_pf:>6.2f} {_fmt_pf(r.net_pf):>6} {delta_s} "
                f"{r.net_exp_r:>+8.3f} {r.sum_r:>+7.2f} {r.net_usd:>+10,.2f} "
                f"{r.net_pct:>+6.2f}% {r.max_dd_pct:>6.2f}% {r.sharpe:>+6.2f} {_fmt_cov(r.fund_cov_pct):>8}"
            )

    # -------------------------------------------------------------------------
    # BLOK 3 — Per-Symbol OOS Breakdown (BTC / ETH / SOL)
    # -------------------------------------------------------------------------
    print("\n" + "=" * 130)
    print("BLOK 3 — PER-SYMBOL OOS BREAKDOWN (BTC / ETH / SOL) VOOR B3+X3, B2+X3 EN B3+X1")
    print("=" * 130)
    _print_per_symbol(
        "3A) Portfolio A — Volledige OOS-combinatie (4h > 2026-04-27, 1h > 2026-08-16)",
        port_full[:3],
        symbols,
    )
    _print_per_symbol(
        "3B) Portfolio B — Gedeelde strikte kalender-OOS (beide TFs > 2026-08-16)",
        port_shared[:3],
        symbols,
    )

    # -------------------------------------------------------------------------
    # BLOK 4 — Automatisch Pass/Fail Gate-Rapport
    # -------------------------------------------------------------------------
    print("\n" + "=" * 130)
    print("BLOK 4 — AUTOMATISCH PASS/FAIL GATE-RAPPORT (OOS 30%, BEVROREN v0.4)")
    print("=" * 130)
    _print_gate_report(
        "Portfolio 1A — Volledige OOS (4h > 2026-04-27, 1h > 2026-08-16)",
        port_full[0],
        port_full[1],
        symbols,
        port_full[2],
        port_full[3],
    )
    _print_gate_report(
        "Portfolio 1B — Gedeelde strikte kalender-OOS (beide > 2026-08-16)",
        port_shared[0],
        port_shared[1],
        symbols,
        port_shared[2],
        port_shared[3],
    )

    print(f"\nCompleted one-shot blind OOS validation in {time.perf_counter() - t_start:.2f}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

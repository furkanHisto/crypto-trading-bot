"""Read-only In-Sample (70%) deep audit for B_BREAK_RETEST (2-phase 1d-band model).

Evaluates strictly on ``15m``, ``1h``, and ``4h`` (Variant A ``closed_candle``), slicing
BOTH entry and HTF Parquet DataFrames strictly to ``close_time_utc <= per_tf_split_time_utc``
before running the unmodified production ``StrategyEngine.evaluate_closed_bars()`` so 30%
Out-of-Sample (OOS) data is NEVER accessed.

Zero production logic in ``src/`` or ``config/settings.yaml`` is modified.

Usage:
    python scripts/research/is_setup_b_audit.py
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.backtest.metrics import compute_chronological_split_time
from src.backtest.simulator import FundingSchedule, StreamInput, prepare_stream_input
from src.config import BacktestConfig, RiskConfig, load_settings, timeframe_to_ms
from src.data.storage import load_funding_rates, load_ohlcv
from src.strategy.engine import StrategyEngine
from src.strategy.schemas import Direction, SetupType, TradeSignal
from src.structure.features import compute_atr, compute_timeframe_features
from src.structure.mtf import build_mtf_frame, ensure_close_time_utc

AUDIT_TFS = ("15m", "1h", "4h")
TF_PRIORITY = {"4h": 0, "1h": 1, "15m": 2}  # Higher TF wins on exact same-timestamp entry tie.
BASE_SAFETY_VETOS = frozenset({"BAND_PINCH", "MIN_SL_FLOOR", "HTF_BAND_TRAP", "CHOPPY_REGIME"})

VariantName = Literal["B1", "B2", "B3", "B4"]
ExitMode = Literal["X1", "X3", "X4"]

VARIANT_LABELS: dict[VariantName, str] = {
    "B1": "B1 Pure B (no ema200, no CT lock)",
    "B2": "B2 1d-Band 2-Phase (no ema200)",
    "B3": "B3 B2 + Outside 1W macro zone",
    "B4": "B4 B1 + ema200_aligned==True",
}

EXIT_LABELS: dict[ExitMode, str] = {
    "X1": "X1 (50%@1.5R+BE+Band)",
    "X3": "X3 (Fixed 2.0R)",
    "X4": "X4 (2-Phase 1d TP)",
}


@dataclass
class ISStreamCache:
    """Strictly IS-truncated closed-candle arrays and causal indicators for one (symbol, tf)."""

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
    has_high: bool
    has_low: bool
    last_confirmed_ns: int


@dataclass
class SetupBCandidate:
    """Single post-warmup B_BREAK_RETEST candidate that passed the 4 structural safety vetos."""

    signal: TradeSignal
    symbol: str
    entry_tf: str
    bar_idx: int
    bar_close_ns: int
    signal_close: float
    veto_tags: frozenset[str]
    ema200_aligned: bool
    is_countertrend_1d: bool
    d1_band_state: int
    d1_is_choppy: bool
    d1_target_px: float | None  # bearish 1d band_lower (LONG) / bullish 1d band_upper (SHORT)
    room_to_d1_r: float | None  # causal gross R room from close[i] to d1_target_px
    inside_1w_macro: bool


@dataclass
class SimTrade:
    """Simulated Variant A trade record (exact pre-slippage gross_pnl accounting)."""

    signal_id: str
    symbol: str
    entry_tf: str
    direction: str
    is_countertrend_1d: bool
    signal_bar_idx: int
    entry_bar_idx: int
    entry_time_ns: int
    exit_bar_idx: int
    exit_time_ns: int
    raw_entry_price: float
    sl_price: float
    tp1_hit: bool
    exit_reason: str
    effective_risk_pct: float
    equity_at_entry_usd: float
    initial_risk_usd: float
    gross_pnl_usd: float
    slippage_usd: float
    fees_usd: float
    funding_pnl_usd: float
    net_pnl_usd: float
    gross_r: float
    r_multiple: float
    is_eod: bool


def _series_to_utc_ns(series: pd.Series) -> np.ndarray:
    utc_s = (
        series.dt.tz_convert("UTC")
        if isinstance(series.dtype, pd.DatetimeTZDtype)
        else pd.to_datetime(series, utc=True)
    )
    return utc_s.dt.as_unit("ns").to_numpy(dtype=np.int64, copy=False)


def _dt_to_utc_ns(dt: object) -> int:
    return int(pd.Timestamp(dt).tz_convert("UTC").as_unit("ns").value)


def _fmt_pf(pf: float | None) -> str:
    return "INF" if pf is None else f"{pf:.2f}"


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
# Causal Macro 1W S/R Zones (left=4, right=4, max_width=0.35 * Weekly ATR_14)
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
                    "h": pv.kind == "HIGH",
                    "l": pv.kind == "LOW",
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
            cl["h"] = bool(cl["h"]) or (pv.kind == "HIGH")
            cl["l"] = bool(cl["l"]) or (pv.kind == "LOW")
            cl["last"] = max(int(cl["last"]), pv.confirmed_time_ns)  # type: ignore[arg-type]

    zones = [
        WeeklySRZone(
            zone_low=float(cl["lo"]),  # type: ignore[arg-type]
            zone_high=float(cl["hi"]),  # type: ignore[arg-type]
            center=float(cl["center"]),  # type: ignore[arg-type]
            touch_count=int(cl["cnt"]),  # type: ignore[arg-type]
            has_high=bool(cl["h"]),
            has_low=bool(cl["l"]),
            last_confirmed_ns=int(cl["last"]),  # type: ignore[arg-type]
        )
        for cl in clusters
    ]
    for z in zones:
        assert z.last_confirmed_ns <= as_of_ns, "Macro 1W causality leak!"
    return zones


# =============================================================================
# Strictly IS-Truncated Setup B Candidate Harvesting
# =============================================================================


def load_setup_b_is_pool(
    config_path: str,
) -> tuple[
    dict[str, pd.Timestamp],
    dict[tuple[str, str], ISStreamCache],
    list[SetupBCandidate],
    dict[str, int],
    BacktestConfig,
    RiskConfig,
    int,
]:
    """Harvest all post-warmup IS B_BREAK_RETEST candidates passing the 4 safety vetos."""
    settings = load_settings(config_path)
    symbols = settings.symbols
    bt_cfg = settings.backtest
    risk_cfg = settings.risk
    cooldown_bars = settings.strategy.signal_cooldown_bars

    all_raw: dict[tuple[str, str], pd.DataFrame] = {}
    streams_by_tf: dict[str, list[StreamInput]] = {}
    for sym in symbols:
        for tf in settings.timeframes:
            df = load_ohlcv(settings.data_dir, settings.exchange_id, sym, tf)
            if df.empty:
                continue
            all_raw[(sym, tf)] = df
            if tf in AUDIT_TFS:
                st = prepare_stream_input(
                    symbol=sym, entry_tf=tf, entry_df=df, signals=[], compute_features=False
                )
                streams_by_tf.setdefault(tf, []).append(st)

    split_by_tf: dict[str, pd.Timestamp] = {}
    for tf in AUDIT_TFS:
        _, split_dt, _ = compute_chronological_split_time(
            streams_by_tf[tf], oos_split_ratio=bt_cfg.oos_split_ratio
        )
        split_by_tf[tf] = pd.Timestamp(split_dt).tz_convert("UTC")

    # OBSTRUCTION_RR is excluded from selection here; setting sr_timeframes=['1d'] and
    # signal_cooldown_bars=0 preserves 100% bit-exact Setup B detection, sl_price, and all
    # 4 safety vetos while avoiding wasted 1h/4h S/R clustering overhead.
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

    max_is_cutoff = max(split_by_tf.values())
    weekly_pivots_by_sym: dict[str, list[WeeklyPivot]] = {}
    for sym in symbols:
        w_full = ensure_close_time_utc(all_raw[(sym, "1w")], "1w")
        w_is = (
            w_full.loc[w_full["close_time_utc"] <= max_is_cutoff]
            .drop(columns=["close_time_utc"])
            .reset_index(drop=True)
        )
        weekly_pivots_by_sym[sym] = _detect_weekly_macro_pivots(w_is, left=4, right=4, atr_period=14)

    caches: dict[tuple[str, str], ISStreamCache] = {}
    pool: list[SetupBCandidate] = []
    census = Counter()

    for sym in symbols:
        w_pivots = weekly_pivots_by_sym[sym]
        for tf in AUDIT_TFS:
            cutoff = split_by_tf[tf]
            full_entry = ensure_close_time_utc(all_raw[(sym, tf)], tf)
            is_entry = (
                full_entry.loc[full_entry["close_time_utc"] <= cutoff]
                .drop(columns=["close_time_utc"])
                .reset_index(drop=True)
            )
            entry_ms = timeframe_to_ms(tf)
            htf_is: dict[str, pd.DataFrame] = {}
            htf_feat_is: dict[str, pd.DataFrame] = {}
            for h_tf in settings.timeframes:
                if timeframe_to_ms(h_tf) <= entry_ms or (sym, h_tf) not in all_raw:
                    continue
                h_full = ensure_close_time_utc(all_raw[(sym, h_tf)], h_tf)
                h_cut = (
                    h_full.loc[h_full["close_time_utc"] <= cutoff]
                    .drop(columns=["close_time_utc"])
                    .reset_index(drop=True)
                )
                if not h_cut.empty:
                    htf_is[h_tf] = h_cut
                    if h_tf == "1d":
                        htf_feat_is["1d"] = compute_timeframe_features(h_cut, config=settings.strategy)

            t0 = time.perf_counter()
            entry_feat = compute_timeframe_features(is_entry, config=settings.strategy)
            aligned = build_mtf_frame(entry_feat, ltf_timeframe=tf, htf_frames=htf_feat_is)

            open_ns = _series_to_utc_ns(aligned["timestamp"])
            close_ns = _series_to_utc_ns(aligned["close_time_utc"])
            closes = aligned["close"].to_numpy(dtype=np.float64, copy=True)
            ema_200 = aligned["ema_200"].to_numpy(dtype=np.float64, copy=True)

            caches[(sym, tf)] = ISStreamCache(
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
                entry_df=is_entry,
                htf_dfs=htf_is,
                include_potential=False,
                include_vetoed=True,
                include_invalidations=False,
            )

            kept_here = 0
            for sig in emitted:
                if sig.setup_type is not SetupType.B_BREAK_RETEST:
                    continue
                census["raw_setup_b"] += 1
                sig_ns = _dt_to_utc_ns(sig.timestamp_utc)
                b_idx = close_to_idx[sig_ns]
                e200 = float(ema_200[b_idx])
                if not np.isfinite(e200):
                    census["dropped_ema200_warmup"] += 1
                    continue

                tags = frozenset(
                    r.split(":", maxsplit=1)[0].strip()
                    for r in sig.veto_reasons
                    if not r.startswith("SIGNAL_COOLDOWN")
                )
                if "INVALID_SL_GEOMETRY" in tags:
                    census["dropped_invalid_sl"] += 1
                    continue

                blocked_safety = tags.intersection(BASE_SAFETY_VETOS)
                if blocked_safety:
                    census["dropped_safety_veto"] += 1
                    for bt in blocked_safety:
                        census[f"veto_{bt}"] += 1
                    continue

                if "ANTI_CHASING" in tags:
                    census["kept_had_anti_chasing"] += 1

                cl = float(closes[b_idx])
                sl_px = float(sig.sl_price)
                sl_dist_sig = abs(cl - sl_px)
                ema_ok = (cl > e200) if sig.direction is Direction.LONG else (cl < e200)

                # Causally aligned latest closed 1d band (htf_1d_close_time <= ltf_close_time).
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
                d1_target: float | None = None
                room_1d_r: float | None = None
                if is_ct_1d and sl_dist_sig > 0.0:
                    if sig.direction is Direction.LONG and np.isfinite(d_lo):
                        d1_target = d_lo
                        room_1d_r = (d_lo - cl) / sl_dist_sig
                    elif sig.direction is Direction.SHORT and np.isfinite(d_up):
                        d1_target = d_up
                        room_1d_r = (cl - d_up) / sl_dist_sig

                w_zones = _get_causal_macro_1w_zones(w_pivots, sig_ns)
                inside_1w = any(z.zone_low <= cl <= z.zone_high for z in w_zones)

                pool.append(
                    SetupBCandidate(
                        signal=sig,
                        symbol=sym,
                        entry_tf=tf,
                        bar_idx=b_idx,
                        bar_close_ns=sig_ns,
                        signal_close=cl,
                        veto_tags=tags,
                        ema200_aligned=ema_ok,
                        is_countertrend_1d=is_ct_1d,
                        d1_band_state=d_state,
                        d1_is_choppy=d_chop,
                        d1_target_px=d1_target,
                        room_to_d1_r=room_1d_r,
                        inside_1w_macro=inside_1w,
                    )
                )
                census["kept_b1_pool"] += 1
                kept_here += 1

            print(
                f"[is-prep] {sym:<14} {tf:<4} is_bars={len(is_entry):>6} "
                f"setup_b_kept={kept_here:>3} ({time.perf_counter() - t0:.2f}s)",
                flush=True,
            )

    return split_by_tf, caches, pool, dict(census), bt_cfg, risk_cfg, cooldown_bars


def filter_variant(pool: list[SetupBCandidate], variant: VariantName) -> list[SetupBCandidate]:
    """Filter B_BREAK_RETEST pool according to hypothesis B1..B4."""
    if variant == "B1":
        return list(pool)
    if variant == "B4":
        return [c for c in pool if c.ema200_aligned]

    # B2: 1d-band 2-phase model (no ema200 filter).
    b2 = [
        c
        for c in pool
        if (not c.is_countertrend_1d)
        or (c.entry_tf in ("15m", "1h") and c.room_to_d1_r is not None and c.room_to_d1_r >= 1.5)
    ]
    if variant == "B2":
        return b2

    # B3: B2 + close[i] strictly outside causal 1W macro zone.
    return [c for c in b2 if not c.inside_1w_macro]


# =============================================================================
# Simulator: Per-TF Rebased + True Multi-Stream Per-Symbol Concurrency Portfolio
# =============================================================================


def _simulate_single(
    *,
    cand: SetupBCandidate,
    cache: ISStreamCache,
    exit_mode: ExitMode,
    bt_cfg: BacktestConfig,
    risk_cfg: RiskConfig,
    equity_at_entry: float,
) -> SimTrade | None:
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

    # Determine effective X4 behavior for countertrend / relief-bounce trades.
    use_d1_full_tp = False
    use_d1_runner_tp = False
    d1_tp_px: float | None = None
    if exit_mode == "X4" and cand.is_countertrend_1d and cand.d1_target_px is not None:
        ahead_dist = direction.sign * (cand.d1_target_px - raw_entry)
        if ahead_dist > 0.0:
            d1_tp_px = cand.d1_target_px
            if ahead_dist <= 1.5 * sl_dist:
                use_d1_full_tp = True
            else:
                use_d1_runner_tp = True

    tp1_hit = False
    tp1_qty = 0.0
    tp1_fee = 0.0
    tp1_time_ns: int | None = None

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
        b_lo = float(cache.band_lower[b])
        b_up = float(cache.band_upper[b])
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

        elif use_d1_full_tp and d1_tp_px is not None:
            # Relief bounce where 1d band lies within (0, 1.5R]: 100% hard limit TP at 1d band.
            if (direction is Direction.LONG and l_px <= sl_px) or (
                direction is Direction.SHORT and h_px >= sl_px
            ):
                rem_raw_exit = min(o_px, sl_px) if direction is Direction.LONG else max(o_px, sl_px)
                exit_idx = b
                exit_reason = "SL"
                is_maker_exit = False
                break
            if (direction is Direction.LONG and h_px >= d1_tp_px) or (
                direction is Direction.SHORT and l_px <= d1_tp_px
            ):
                rem_raw_exit = d1_tp_px
                exit_idx = b
                exit_reason = "TP_1D_FULL"
                is_maker_exit = True
                break

        else:
            # X1 (or X4 with-trend, or X4 countertrend with 1d target > 1.5R).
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
                    if is_last:
                        exit_idx = b
                        exit_reason = "TP1_THEN_EOD"
                        rem_raw_exit = c_px
                        is_maker_exit = False
                        is_eod = True
                        break
                    # BE, 1d target TP, and band trail strictly start on bar b + 1.
                    continue
            else:
                # 1. BE_STOP checked FIRST (pessimistic).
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

                if use_d1_runner_tp and d1_tp_px is not None:
                    # 2a. X4 countertrend: hard full limit exit at the 1d band edge.
                    if (direction is Direction.LONG and h_px >= d1_tp_px) or (
                        direction is Direction.SHORT and l_px <= d1_tp_px
                    ):
                        rem_raw_exit = d1_tp_px
                        exit_idx = b
                        exit_reason = "TP1_THEN_1D_BAND"
                        is_maker_exit = True
                        break
                else:
                    # 2b. X1 / X4 with-trend: runner closed-bar band-invalidation trail.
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
    funding_pnl, _, _, _ = cache.funding.accrue(
        direction=direction,
        entry_ns=entry_time_ns,
        exit_ns=exit_time_ns,
        entry_notional_usd=entry_notional,
        runner_notional_usd=runner_notional,
        tp1_hit=tp1_hit,
        tp1_ns=tp1_time_ns,
    )
    net_pnl = gross_pnl - slip_usd - fees_usd + funding_pnl

    # Strict accounting identity assertion.
    filled_pnl = (
        (direction.sign * tp1_qty * (tp_15_px - entry_fill) if tp1_hit else 0.0)
        + direction.sign * rem_qty * (rem_exit_fill - entry_fill)
    )
    if abs(net_pnl - (filled_pnl - fees_usd + funding_pnl)) > max(1e-9, 1e-11 * entry_notional):
        raise RuntimeError(f"PnL accounting mismatch on {sig.signal_id}")

    return SimTrade(
        signal_id=sig.signal_id,
        symbol=cand.symbol,
        entry_tf=cand.entry_tf,
        direction=direction.value,
        is_countertrend_1d=cand.is_countertrend_1d,
        signal_bar_idx=cand.bar_idx,
        entry_bar_idx=entry_idx,
        entry_time_ns=entry_time_ns,
        exit_bar_idx=exit_idx,
        exit_time_ns=exit_time_ns,
        raw_entry_price=raw_entry,
        sl_price=sl_px,
        tp1_hit=tp1_hit,
        exit_reason=exit_reason,
        effective_risk_pct=sig.effective_risk_pct,
        equity_at_entry_usd=equity_at_entry,
        initial_risk_usd=init_risk_usd,
        gross_pnl_usd=gross_pnl,
        slippage_usd=slip_usd,
        fees_usd=fees_usd,
        funding_pnl_usd=funding_pnl,
        net_pnl_usd=net_pnl,
        gross_r=gross_pnl / init_risk_usd,
        r_multiple=net_pnl / init_risk_usd,
        is_eod=is_eod,
    )


def _apply_signal_cooldown(
    cands: list[SetupBCandidate], cooldown_bars: int
) -> list[SetupBCandidate]:
    """Apply non-resetting ``signal_cooldown_bars`` per ``(symbol, entry_tf, direction)``."""
    by_stream: dict[tuple[str, str], list[SetupBCandidate]] = {}
    for c in cands:
        by_stream.setdefault((c.symbol, c.entry_tf), []).append(c)

    accepted: list[SetupBCandidate] = []
    for key in sorted(by_stream):
        last_by_dir: dict[Direction, int] = {}
        ordered = sorted(by_stream[key], key=lambda x: (x.bar_idx, x.signal.direction.value))
        for c in ordered:
            d = c.signal.direction
            prev = last_by_dir.get(d)
            if prev is not None and (c.bar_idx - prev) <= cooldown_bars:
                continue
            last_by_dir[d] = c.bar_idx
            accepted.append(c)
    return accepted


def simulate_per_tf_rebased(
    *,
    cands: list[SetupBCandidate],
    caches: dict[tuple[str, str], ISStreamCache],
    exit_mode: ExitMode,
    bt_cfg: BacktestConfig,
    risk_cfg: RiskConfig,
    cooldown_bars: int = 3,
) -> tuple[list[SimTrade], dict[str, float]]:
    """Simulate with ``max_concurrent_positions_per_symbol_tf = 1`` and rebase each TF to $10k."""
    init_eq = float(bt_cfg.initial_equity_usd)
    cooled = _apply_signal_cooldown(cands, cooldown_bars)

    by_stream: dict[tuple[str, str], list[SetupBCandidate]] = {}
    for c in cooled:
        by_stream.setdefault((c.symbol, c.entry_tf), []).append(c)

    unit_trades: list[SimTrade] = []
    for key in sorted(by_stream):
        cache = caches[key]
        active_exit_idx = -1
        for c in sorted(by_stream[key], key=lambda x: x.bar_idx):
            if (c.bar_idx + 1) <= active_exit_idx:
                continue
            tr = _simulate_single(
                cand=c,
                cache=cache,
                exit_mode=exit_mode,
                bt_cfg=bt_cfg,
                risk_cfg=risk_cfg,
                equity_at_entry=init_eq,
            )
            if tr is None:
                continue
            active_exit_idx = tr.exit_bar_idx
            unit_trades.append(tr)

    rebased: list[SimTrade] = []
    max_dd: dict[str, float] = {}
    for tf in AUDIT_TFS:
        sub = sorted(
            [t for t in unit_trades if t.entry_tf == tf],
            key=lambda t: (t.exit_time_ns, t.entry_time_ns, t.signal_id),
        )
        eq = init_eq
        peak = init_eq
        dd = 0.0
        for t in sub:
            scale = (eq / t.equity_at_entry_usd) if (t.equity_at_entry_usd > 0.0 and eq > 0.0) else 0.0
            g = t.gross_pnl_usd * scale
            sl = t.slippage_usd * scale
            fe = t.fees_usd * scale
            fu = t.funding_pnl_usd * scale
            net = g - sl - fe + fu
            eq_before = eq
            eq += net
            peak = max(peak, eq)
            if peak > 0.0:
                dd = max(dd, (peak - eq) / peak * 100.0)
            rebased.append(
                SimTrade(
                    signal_id=t.signal_id,
                    symbol=t.symbol,
                    entry_tf=t.entry_tf,
                    direction=t.direction,
                    is_countertrend_1d=t.is_countertrend_1d,
                    signal_bar_idx=t.signal_bar_idx,
                    entry_bar_idx=t.entry_bar_idx,
                    entry_time_ns=t.entry_time_ns,
                    exit_bar_idx=t.exit_bar_idx,
                    exit_time_ns=t.exit_time_ns,
                    raw_entry_price=t.raw_entry_price,
                    sl_price=t.sl_price,
                    tp1_hit=t.tp1_hit,
                    exit_reason=t.exit_reason,
                    effective_risk_pct=t.effective_risk_pct,
                    equity_at_entry_usd=eq_before,
                    initial_risk_usd=eq_before * t.effective_risk_pct,
                    gross_pnl_usd=g,
                    slippage_usd=sl,
                    fees_usd=fe,
                    funding_pnl_usd=fu,
                    net_pnl_usd=net,
                    gross_r=t.gross_r,
                    r_multiple=t.r_multiple,
                    is_eod=t.is_eod,
                )
            )
        max_dd[tf] = dd

    tot_init = init_eq * len(AUDIT_TFS)
    eq_tot = tot_init
    peak_tot = tot_init
    dd_tot = 0.0
    for t in sorted(rebased, key=lambda x: (x.exit_time_ns, x.entry_time_ns, x.signal_id)):
        eq_tot += t.net_pnl_usd
        peak_tot = max(peak_tot, eq_tot)
        if peak_tot > 0.0:
            dd_tot = max(dd_tot, (peak_tot - eq_tot) / peak_tot * 100.0)
    max_dd["TOTAL"] = dd_tot
    return rebased, max_dd


def simulate_shared_portfolio_one_per_symbol(
    *,
    cands: list[SetupBCandidate],
    caches: dict[tuple[str, str], ISStreamCache],
    allowed_tfs: tuple[str, ...],
    exit_mode: ExitMode,
    bt_cfg: BacktestConfig,
    risk_cfg: RiskConfig,
    cooldown_bars: int = 3,
    max_time_ns: int | None = None,
) -> tuple[list[SimTrade], float, int, float, int]:
    """Chronological compounding portfolio ($10k start) with max 1 open trade per SYMBOL.

    On exact timestamp tie at entry, higher timeframe wins (``4h > 1h > 15m``).
    Returns ``(trades, max_dd_pct, max_concurrent_open, max_open_risk_pct, skipped_sym_lock)``.
    """
    init_eq = float(bt_cfg.initial_equity_usd)
    filtered = [c for c in cands if c.entry_tf in allowed_tfs]
    if max_time_ns is not None:
        filtered = [c for c in filtered if c.bar_close_ns <= max_time_ns]
    cooled = _apply_signal_cooldown(filtered, cooldown_bars)

    # Pre-check entry_time_ns for each cooled candidate (open of bar_idx + 1).
    entries: list[tuple[int, int, str, SetupBCandidate]] = []
    for c in cooled:
        cache = caches[(c.symbol, c.entry_tf)]
        e_idx = c.bar_idx + 1
        if e_idx >= cache.n_bars:
            continue
        e_ns = int(cache.open_ns[e_idx])
        if max_time_ns is not None and e_ns > max_time_ns:
            continue
        entries.append((e_ns, TF_PRIORITY.get(c.entry_tf, 9), c.symbol, c))
    entries.sort(key=lambda item: (item[0], item[1], item[2]))

    # Active open trades keyed by symbol (enforcing max_concurrent_positions_per_symbol = 1).
    active_by_sym: dict[str, SimTrade] = {}
    closed: list[SimTrade] = []
    equity = init_eq
    peak_eq = init_eq
    max_dd_pct = 0.0
    max_conc = 0
    max_open_risk_pct = 0.0
    skipped_sym = 0

    def _settle_exits_up_to(ts_ns: int) -> None:
        nonlocal equity, peak_eq, max_dd_pct
        due = sorted(
            [tr for tr in active_by_sym.values() if tr.exit_time_ns <= ts_ns],
            key=lambda x: (x.exit_time_ns, x.entry_time_ns, x.signal_id),
        )
        for tr in due:
            del active_by_sym[tr.symbol]
            equity += tr.net_pnl_usd
            peak_eq = max(peak_eq, equity)
            if peak_eq > 0.0:
                max_dd_pct = max(max_dd_pct, (peak_eq - equity) / peak_eq * 100.0)
            closed.append(tr)

    for e_ns, _, sym, cand in entries:
        # Priority 0: settle all exits completing <= e_ns BEFORE evaluating entries at e_ns.
        _settle_exits_up_to(e_ns)
        if sym in active_by_sym:
            skipped_sym += 1
            continue

        cache = caches[(sym, cand.entry_tf)]
        # Respect optional common-window cap cleanly without mutating cache.
        if max_time_ns is not None:
            end_count = int(np.searchsorted(cache.close_ns, max_time_ns, side="right"))
            if cand.bar_idx + 1 >= end_count:
                continue
            capped_cache = ISStreamCache(
                symbol=cache.symbol,
                entry_tf=cache.entry_tf,
                open_ns=cache.open_ns[:end_count],
                close_ns=cache.close_ns[:end_count],
                opens=cache.opens[:end_count],
                highs=cache.highs[:end_count],
                lows=cache.lows[:end_count],
                closes=cache.closes[:end_count],
                band_lower=cache.band_lower[:end_count],
                band_upper=cache.band_upper[:end_count],
                funding=cache.funding,
                n_bars=end_count,
            )
            tr = _simulate_single(
                cand=cand,
                cache=capped_cache,
                exit_mode=exit_mode,
                bt_cfg=bt_cfg,
                risk_cfg=risk_cfg,
                equity_at_entry=equity,
            )
        else:
            tr = _simulate_single(
                cand=cand,
                cache=cache,
                exit_mode=exit_mode,
                bt_cfg=bt_cfg,
                risk_cfg=risk_cfg,
                equity_at_entry=equity,
            )
        if tr is None:
            continue

        active_by_sym[sym] = tr
        n_open = len(active_by_sym)
        max_conc = max(max_conc, n_open)
        if equity > 0.0:
            open_risk_pct = sum(t.initial_risk_usd for t in active_by_sym.values()) / equity * 100.0
            max_open_risk_pct = max(max_open_risk_pct, open_risk_pct)

    # Flush remaining open trades chronologically.
    if active_by_sym:
        _settle_exits_up_to(max(t.exit_time_ns for t in active_by_sym.values()) + 1)

    return closed, max_dd_pct, max_conc, max_open_risk_pct, skipped_sym


# =============================================================================
# Formatting & Printing
# =============================================================================


def _fmt_main_row(label: str, trades: list[SimTrade], dd_pct: float) -> str:
    n = len(trades)
    if n == 0:
        return (
            f"{label:<29} {0:>4} {'0.0%':>6} {'+0.00':>7} {'+0.00':>7} "
            f"{'+0.000':>8} {'+0.000':>8} {'0.00':>6} {'0.00':>6} {'+0.00':>8} {'+0.00':>10} {'0.00%':>7}"
        )
    wins = [t for t in trades if t.net_pnl_usd > 0.0]
    losses = [t for t in trades if t.net_pnl_usd < 0.0]
    avg_w = float(np.mean([t.r_multiple for t in wins])) if wins else 0.0
    avg_l = float(np.mean([t.r_multiple for t in losses])) if losses else 0.0
    g_exp = float(np.mean([t.gross_r for t in trades]))
    n_exp = float(np.mean([t.r_multiple for t in trades]))
    g_pf = _profit_factor([t.gross_pnl_usd for t in trades])
    n_pf = _profit_factor([t.net_pnl_usd for t in trades])
    return (
        f"{label:<29} {n:>4} {len(wins) / n * 100:>5.1f}% {avg_w:>+7.2f} {avg_l:>+7.2f} "
        f"{g_exp:>+8.3f} {n_exp:>+8.3f} {_fmt_pf(g_pf):>6} {_fmt_pf(n_pf):>6} "
        f"{sum(t.r_multiple for t in trades):>+8.2f} "
        f"{sum(t.net_pnl_usd for t in trades):>+10,.2f} {dd_pct:>6.2f}%"
    )


def _print_stability_block(
    *,
    title: str,
    variant: VariantName,
    exit_mode: ExitMode,
    trades: list[SimTrade],
    cands: list[SetupBCandidate],
    caches: dict[tuple[str, str], ISStreamCache],
    split_by_tf: dict[str, pd.Timestamp],
    bt_cfg: BacktestConfig,
    risk_cfg: RiskConfig,
    cooldown_bars: int,
) -> None:
    print(f"\n{'=' * 112}")
    print(f"STABILITEITSCONTROLE: {title}  [{variant} + {EXIT_LABELS[exit_mode]}]")
    print(f"{'=' * 112}")

    # 1. Per Symbol (1h+4h and 15m+1h+4h)
    shdr = (
        f"{'Scope':<11} {'Symbol':<15} {'Trd':>4} {'Win%':>6} {'AvgW(R)':>7} {'AvgL(R)':>7} "
        f"{'GrsExpR':>8} {'NetExpR':>8} {'GrsPF':>6} {'NetPF':>6} {'Sum(R)':>8} {'NetUSD*':>10}"
    )
    print("\n1) Per Symbol (BTC / ETH / SOL, *som uit per-TF rebased $10k):")
    print(shdr)
    print("-" * len(shdr))
    for scope_lbl, tf_set in (("1h+4h", {"1h", "4h"}), ("15m+1h+4h", {"15m", "1h", "4h"})):
        scope_tr = [t for t in trades if t.entry_tf in tf_set]
        for sym in sorted({t.symbol for t in trades}):
            sub = [t for t in scope_tr if t.symbol == sym]
            n = len(sub)
            if n == 0:
                print(
                    f"{scope_lbl:<11} {sym:<15} {0:>4} {'0.0%':>6} {'+0.00':>7} {'+0.00':>7} "
                    f"{'+0.000':>8} {'+0.000':>8} {'0.00':>6} {'0.00':>6} {'+0.00':>8} {'+0.00':>10}"
                )
                continue
            wins = [t for t in sub if t.net_pnl_usd > 0.0]
            losses = [t for t in sub if t.net_pnl_usd < 0.0]
            avg_w = float(np.mean([t.r_multiple for t in wins])) if wins else 0.0
            avg_l = float(np.mean([t.r_multiple for t in losses])) if losses else 0.0
            print(
                f"{scope_lbl:<11} {sym:<15} {n:>4} {len(wins) / n * 100:>5.1f}% "
                f"{avg_w:>+7.2f} {avg_l:>+7.2f} "
                f"{float(np.mean([t.gross_r for t in sub])):>+8.3f} "
                f"{float(np.mean([t.r_multiple for t in sub])):>+8.3f} "
                f"{_fmt_pf(_profit_factor([t.gross_pnl_usd for t in sub])):>6} "
                f"{_fmt_pf(_profit_factor([t.net_pnl_usd for t in sub])):>6} "
                f"{sum(t.r_multiple for t in sub):>+8.2f} "
                f"{sum(t.net_pnl_usd for t in sub):>+10,.2f}"
            )

    # 2. With-trend vs Countertrend (Relief-bounce) on 15m and 1h (+ 4h check)
    rhdr = (
        f"{'TF':<9} {'Regime (t.o.v. 1d-band)':<26} {'Trd':>4} {'Win%':>6} {'AvgW(R)':>7} "
        f"{'AvgL(R)':>7} {'NetExpR':>8} {'GrsPF':>6} {'NetPF':>6} {'Sum(R)':>8} {'NetUSD*':>10}"
    )
    print("\n2) With-trend vs. Countertrend (Relief-bounce) t.o.v. causale 1d-band:")
    print(rhdr)
    print("-" * len(rhdr))
    for tf_lbl, tf_set in (("15m", {"15m"}), ("1h", {"1h"}), ("15m+1h", {"15m", "1h"}), ("4h", {"4h"})):
        st = [t for t in trades if t.entry_tf in tf_set]
        for is_ct, r_lbl in ((False, "With-trend / 1d choppy"), (True, "Countertrend (Relief)")):
            sub = [t for t in st if t.is_countertrend_1d is is_ct]
            n = len(sub)
            if n == 0:
                print(
                    f"{tf_lbl:<9} {r_lbl:<26} {0:>4} {'0.0%':>6} {'+0.00':>7} "
                    f"{'+0.00':>7} {'+0.000':>8} {'0.00':>6} {'0.00':>6} {'+0.00':>8} {'+0.00':>10}"
                )
                continue
            wins = [t for t in sub if t.net_pnl_usd > 0.0]
            losses = [t for t in sub if t.net_pnl_usd < 0.0]
            avg_w = float(np.mean([t.r_multiple for t in wins])) if wins else 0.0
            avg_l = float(np.mean([t.r_multiple for t in losses])) if losses else 0.0
            print(
                f"{tf_lbl:<9} {r_lbl:<26} {n:>4} {len(wins) / n * 100:>5.1f}% "
                f"{avg_w:>+7.2f} {avg_l:>+7.2f} "
                f"{float(np.mean([t.r_multiple for t in sub])):>+8.3f} "
                f"{_fmt_pf(_profit_factor([t.gross_pnl_usd for t in sub])):>6} "
                f"{_fmt_pf(_profit_factor([t.net_pnl_usd for t in sub])):>6} "
                f"{sum(t.r_multiple for t in sub):>+8.2f} "
                f"{sum(t.net_pnl_usd for t in sub):>+10,.2f}"
            )

    # 3. Shared $10k compounding portfolio with max_concurrent_positions_per_symbol = 1
    phdr = (
        f"{'Portfolio ($10k start)':<31} {'Trd':>4} {'SkpSym':>6} {'Win%':>6} {'NetExpR':>8} "
        f"{'GrsPF':>6} {'NetPF':>6} {'Sum(R)':>8} {'NetUSD':>10} {'Net%':>7} "
        f"{'MaxDD%':>7} {'MaxPos':>6} {'MaxRsk%':>7}"
    )
    print("\n3) Portfolio-test met max_concurrent_positions_per_symbol = 1 (tie-break: 4h > 1h > 15m):")
    print(phdr)
    print("-" * len(phdr))
    common_4h_ns = int(split_by_tf["4h"].as_unit("ns").value)
    for p_lbl, tfs, cap_ns in (
        ("1h + 4h (elk eigen IS-cutoff)", ("4h", "1h"), None),
        ("1h + 4h (overlap <=2026-04-27)", ("4h", "1h"), common_4h_ns),
        ("15m + 1h + 4h (eigen IS-cut)", ("4h", "1h", "15m"), None),
    ):
        p_tr, p_dd, p_conc, p_risk, p_skip = simulate_shared_portfolio_one_per_symbol(
            cands=cands,
            caches=caches,
            allowed_tfs=tfs,
            exit_mode=exit_mode,
            bt_cfg=bt_cfg,
            risk_cfg=risk_cfg,
            cooldown_bars=cooldown_bars,
            max_time_ns=cap_ns,
        )
        assert p_conc <= 3, f"Per-symbol concurrency lock violated: {p_conc} > 3"
        n = len(p_tr)
        wins = sum(1 for t in p_tr if t.net_pnl_usd > 0.0)
        net_usd = sum(t.net_pnl_usd for t in p_tr)
        net_pct = net_usd / bt_cfg.initial_equity_usd * 100.0
        exp_r = float(np.mean([t.r_multiple for t in p_tr])) if n > 0 else 0.0
        print(
            f"{p_lbl:<31} {n:>4} {p_skip:>6} {(wins / n * 100.0 if n else 0.0):>5.1f}% "
            f"{exp_r:>+8.3f} {_fmt_pf(_profit_factor([t.gross_pnl_usd for t in p_tr])):>6} "
            f"{_fmt_pf(_profit_factor([t.net_pnl_usd for t in p_tr])):>6} "
            f"{sum(t.r_multiple for t in p_tr):>+8.2f} {net_usd:>+10,.2f} {net_pct:>+6.2f}% "
            f"{p_dd:>6.2f}% {p_conc:>6} {p_risk:>6.2f}%"
        )

    # Exit reason census on this variant+exit
    ex_cnt = Counter(t.exit_reason for t in trades)
    print("ExitReasons:", ", ".join(f"{k}={v}" for k, v in sorted(ex_cnt.items())))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only In-Sample (70%) deep audit for B_BREAK_RETEST (2-phase 1d model)."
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

    split_by_tf, caches, pool, census, bt_cfg, risk_cfg, cooldown_bars = load_setup_b_is_pool(
        args.config
    )

    print("\n=== Phase 3 IS (70%) Deep Audit — B_BREAK_RETEST (Variant A, OOS 100% untouched) ===")
    print(
        "IS cutoffs   : "
        + " | ".join(f"{tf} <= {split_by_tf[tf].strftime('%Y-%m-%d %H:%M UTC')}" for tf in AUDIT_TFS)
    )
    print(
        f"Setup B pool : raw={census.get('raw_setup_b', 0)} | "
        f"drop_ema200_warmup={census.get('dropped_ema200_warmup', 0)} | "
        f"drop_safety_veto={census.get('dropped_safety_veto', 0)} "
        f"(CHOP={census.get('veto_CHOPPY_REGIME', 0)}, "
        f"HTF_TRAP={census.get('veto_HTF_BAND_TRAP', 0)}, "
        f"MIN_SL={census.get('veto_MIN_SL_FLOOR', 0)}, "
        f"PINCH={census.get('veto_BAND_PINCH', 0)}) | "
        f"kept_B1={census.get('kept_b1_pool', 0)} "
        f"(incl. {census.get('kept_had_anti_chasing', 0)} met genegeerde ANTI_CHASING)"
    )

    cands_by_var: dict[VariantName, list[SetupBCandidate]] = {
        v: filter_variant(pool, v) for v in ("B1", "B2", "B3", "B4")  # type: ignore[misc]
    }
    print("\nRaw kandidaat-aantallen per hypothese (vóór cooldown=3 & concurrency=1):")
    for v in ("B1", "B2", "B3", "B4"):
        vt: VariantName = v  # type: ignore[assignment]
        vc = cands_by_var[vt]
        n_ct = sum(1 for c in vc if c.is_countertrend_1d)
        by_tf = ", ".join(f"{tf}={sum(1 for c in vc if c.entry_tf == tf)}" for tf in AUDIT_TFS)
        print(f"  {VARIANT_LABELS[vt]:<36}: total={len(vc):>3} ({by_tf}) | countertrend_1d={n_ct:>3}")

    # Run all 12 combinations: B1..B4 x X1/X3/X4
    grid: dict[tuple[VariantName, ExitMode], tuple[list[SimTrade], dict[str, float]]] = {}
    for v in ("B1", "B2", "B3", "B4"):
        vt = v  # type: ignore[assignment]
        for xm in ("X1", "X3", "X4"):
            xt: ExitMode = xm  # type: ignore[assignment]
            grid[(vt, xt)] = simulate_per_tf_rebased(
                cands=cands_by_var[vt],
                caches=caches,
                exit_mode=xt,
                bt_cfg=bt_cfg,
                risk_cfg=risk_cfg,
                cooldown_bars=cooldown_bars,
            )

    print("\n" + "=" * 118)
    print("DEEL 1 & 2 — B_BREAK_RETEST HYPOTHESES (B1..B4) x EXITS (X1 / X3 / X4) — IS-ONLY (Variant A)")
    print("=" * 118)
    print("Elke TF onafhankelijk rebased vanaf $10,000. TOTAAL sommeert 3x$10k (MaxDD% op $30,000).")

    hdr = (
        f"{'Variant + Exit':<29} {'Trd':>4} {'Win%':>6} {'AvgW(R)':>7} {'AvgL(R)':>7} "
        f"{'GrsExpR':>8} {'NetExpR':>8} {'GrsPF':>6} {'NetPF':>6} {'Sum(R)':>8} {'NetUSD':>10} {'MaxDD%':>7}"
    )
    for scope_lbl, tf_sel in (
        ("TOTAAL IS (15m + 1h + 4h, 3x$10k)", None),
        ("15m IS (rebased $10,000)", "15m"),
        ("1h IS (rebased $10,000)", "1h"),
        ("4h IS (rebased $10,000)", "4h"),
    ):
        print(f"\n--- {scope_lbl} ---")
        print(hdr)
        print("-" * len(hdr))
        for v in ("B1", "B2", "B3", "B4"):
            vt = v  # type: ignore[assignment]
            for xm in ("X1", "X3", "X4"):
                xt = xm  # type: ignore[assignment]
                tr_all, dd_map = grid[(vt, xt)]
                sub = tr_all if tf_sel is None else [t for t in tr_all if t.entry_tf == tf_sel]
                dd = dd_map["TOTAL"] if tf_sel is None else dd_map[tf_sel]
                print(_fmt_main_row(f"{vt} + {EXIT_LABELS[xt]}", sub, dd))

    # Pick top-scoring (variant, exit) across X1/X4 on TOTAL IS NetExpR (min trades >= 1).
    def _score_key(pair: tuple[VariantName, ExitMode]) -> tuple[float, float]:
        tr = grid[pair][0]
        if not tr:
            return (-999.0, -999.0)
        exp_r = float(np.mean([t.r_multiple for t in tr]))
        pf = _profit_factor([t.net_pnl_usd for t in tr])
        return (exp_r, pf if pf is not None else 999.0)

    candidates_x1_x4: list[tuple[VariantName, ExitMode]] = [
        (v, x) for v in ("B1", "B2", "B3", "B4") for x in ("X1", "X4")  # type: ignore[misc]
    ]
    best_pair = max(candidates_x1_x4, key=_score_key)
    best_1h4h_pair = max(
        candidates_x1_x4,
        key=lambda p: float(
            np.mean([t.r_multiple for t in grid[p][0] if t.entry_tf in ("1h", "4h")] or [-999.0])
        ),
    )

    print("\n" + "=" * 112)
    print("DEEL 3 — STABILITEITSCONTROLE (ANTI-OVERFITTING CHECK, IS-ONLY)")
    print("=" * 112)
    print(f"Hoogst scorend op TOTAL IS (X1/X4 NetExpR): {best_pair[0]} + {best_pair[1]}")
    print(f"Hoogst scorend op 1h+4h IS (X1/X4 NetExpR): {best_1h4h_pair[0]} + {best_1h4h_pair[1]}")

    to_report: list[tuple[str, VariantName, ExitMode]] = [
        ("B2 (2-Fasen 1d-band) met X1", "B2", "X1"),
        ("B2 (2-Fasen 1d-band) met X4", "B2", "X4"),
    ]
    seen_pairs = {("B2", "X1"), ("B2", "X4")}
    if best_pair not in seen_pairs:
        to_report.append((f"Best TOTAL IS ({best_pair[0]} + {best_pair[1]})", best_pair[0], best_pair[1]))
        seen_pairs.add(best_pair)
    if best_1h4h_pair not in seen_pairs:
        to_report.append(
            (f"Best 1h+4h IS ({best_1h4h_pair[0]} + {best_1h4h_pair[1]})", best_1h4h_pair[0], best_1h4h_pair[1])
        )

    for block_title, vt, xt in to_report:
        _print_stability_block(
            title=block_title,
            variant=vt,
            exit_mode=xt,
            trades=grid[(vt, xt)][0],
            cands=cands_by_var[vt],
            caches=caches,
            split_by_tf=split_by_tf,
            bt_cfg=bt_cfg,
            risk_cfg=risk_cfg,
            cooldown_bars=cooldown_bars,
        )

    print(f"\nCompleted Setup B IS deep audit in {time.perf_counter() - t_start:.2f}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

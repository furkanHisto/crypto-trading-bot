"""Read-only In-Sample (70%) veto attribution, raw MWhalekiller trend-edge & macro 1W audit.

Evaluates strictly on ``15m``, ``1h``, and ``4h`` (Variant A ``closed_candle``), slicing
BOTH entry and HTF Parquet frames strictly to ``close_time_utc <= per_tf_split_time_utc``
before calling ``StrategyEngine.evaluate_closed_bars(include_vetoed=True)`` so 30%
Out-of-Sample data is NEVER accessed.

Zero production code in ``src/`` or ``config/settings.yaml`` is modified.

Usage:
    python scripts/research/is_raw_edge_audit.py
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
from src.strategy.schemas import Direction, TradeSignal
from src.structure.features import compute_atr, compute_timeframe_features
from src.structure.mtf import ensure_close_time_utc

AUDIT_TFS = ("15m", "1h", "4h")
ExitMode = Literal["X1", "X2", "X2B", "X3"]

EXIT_LABELS: dict[ExitMode, str] = {
    "X1": "X1 (50%@1.5R + BE + BandTrail)",
    "X2": "X2 (100% Pure BandTrail)",
    "X2B": "X2b (100% BandTrail + BE@1.5R)",
    "X3": "X3 (Fixed 2.0R All-Out)",
}

SINGLE_VETO_TAGS = (
    "OBSTRUCTION_RR",
    "COUNTERTREND_LOCK",
    "CHOPPY_REGIME",
    "HTF_BAND_TRAP",
    "ANTI_CHASING",
    "BAND_PINCH",
    "MIN_SL_FLOOR",
)

OBSTRUCTION_SOURCES = (
    "entry_tf_swing",
    "1h/4h/1d_sr_zone",
    "htf_band",
)


@dataclass
class ISStreamCache:
    """Strictly IS-truncated closed-candle arrays and causal features for one (symbol, tf)."""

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
    ema_200: np.ndarray
    funding: FundingSchedule
    n_bars: int


@dataclass
class CandidateRecord:
    """Single closed-bar candidate (CONFIRMED or VETOED) post EMA-200 warmup."""

    signal: TradeSignal
    symbol: str
    entry_tf: str
    bar_idx: int
    bar_close_ns: int
    veto_tags: frozenset[str]
    obstruction_bucket: str | None
    obstruction_kind: str | None  # "tp1_only" | "tp2_only" | "both"
    ema200_aligned: bool


@dataclass
class AuditTrade:
    """Simulated Variant A IS trade record under a clean parameter-poor exit mode."""

    signal_id: str
    symbol: str
    entry_tf: str
    setup_type: str
    direction: str
    signal_bar_idx: int
    signal_time_ns: int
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
    mfe_pre_sl_r: float
    is_instant_death: bool
    is_eod: bool


@dataclass(frozen=True)
class WeeklyPivot:
    """Strictly causal 1W swing pivot (left=4, right=4), visible only at ``p + right`` close."""

    kind: Literal["HIGH", "LOW"]
    pivot_idx: int
    confirmed_idx: int
    confirmed_time_ns: int
    box_low: float
    box_high: float
    center: float
    atr_14: float


@dataclass
class WeeklySRZone:
    """Polarity-agnostic macro Weekly S/R zone (no decay, no breach removal)."""

    zone_low: float
    zone_high: float
    center: float
    touch_count: int
    has_high: bool
    has_low: bool
    last_confirmed_ns: int

    @property
    def is_sr_flip(self) -> bool:
        return self.has_high and self.has_low


@dataclass
class WeeklyCache:
    """Pre-computed causal 1W macro pivots and close-aligned ATR(14) for one symbol."""

    close_ns: np.ndarray
    atr_14: np.ndarray
    pivots: list[WeeklyPivot]
    skipped_warmup_pivots: int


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
    if pf is None:
        return "INF"
    return f"{pf:.2f}"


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


def _classify_obstacle_source(src: str) -> str:
    s = src.strip().lower()
    if "_swing_" in s:
        return "entry_tf_swing"
    if s.endswith("_sr_zone"):
        return "1h/4h/1d_sr_zone"
    if s.startswith("htf_") and "_band_" in s:
        return "htf_band"
    return "other"


def _extract_obstruction_info(sig: TradeSignal) -> tuple[str | None, str | None]:
    has_tp1 = any(r.startswith("OBSTRUCTION_RR: net_rr_tp1") for r in sig.veto_reasons)
    has_tp2 = any(r.startswith("OBSTRUCTION_RR: net_rr_tp2") for r in sig.veto_reasons)
    if not has_tp1 and not has_tp2:
        return None, None
    kind = "both" if (has_tp1 and has_tp2) else ("tp1_only" if has_tp1 else "tp2_only")
    raw_src = str(
        sig.metadata.get("tp1_source", "") if has_tp1 else sig.metadata.get("tp2_source", "")
    )
    return _classify_obstacle_source(raw_src), kind


# =============================================================================
# Loading & Strictly IS-Truncated Candidate Extraction
# =============================================================================


def load_is_candidates(
    config_path: str,
) -> tuple[
    dict[str, pd.Timestamp],
    dict[tuple[str, str], ISStreamCache],
    list[CandidateRecord],
    dict[str, WeeklyCache],
    dict[str, int],
    BacktestConfig,
    RiskConfig,
    int,
]:
    """Compute exact 70% IS cutoffs, truncate all OHLCV to IS, and collect all candidates."""
    settings = load_settings(config_path)
    symbols = settings.symbols
    bt_cfg = settings.backtest
    risk_cfg = settings.risk
    cooldown_bars = settings.strategy.signal_cooldown_bars

    # 1. Load full Parquet timestamps ONLY to compute the exact same 70% split_time_utc
    #    as scripts/run_backtest.py (never reading OOS signal/price behavior).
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

    # 2. Instantiate StrategyEngine with signal_cooldown_bars=0 when harvesting raw candidates
    #    so baseline CONFIRMED signals never suppress/tag vetoed candidates; cooldown=3 is
    #    re-applied cleanly inside every single simulated variant/bucket!
    raw_strat_cfg = settings.strategy.model_copy(update={"signal_cooldown_bars": 0})
    engine = StrategyEngine(strategy_config=raw_strat_cfg, risk_config=risk_cfg)

    funding_by_sym = {
        sym: FundingSchedule.from_dataframe(
            load_funding_rates(settings.data_dir, settings.exchange_id, sym)
        )
        for sym in symbols
    }

    stream_caches: dict[tuple[str, str], ISStreamCache] = {}
    candidates: list[CandidateRecord] = []
    stats = {
        "raw_emitted": 0,
        "dropped_warmup_ema200": 0,
        "dropped_invalid_sl": 0,
        "kept_post_warmup": 0,
    }

    for sym in symbols:
        for tf in AUDIT_TFS:
            full_entry = ensure_close_time_utc(all_raw[(sym, tf)], tf)
            cutoff = split_by_tf[tf]
            # HARD OOS TRUNCATION before feature/signal evaluation.
            is_entry = (
                full_entry.loc[full_entry["close_time_utc"] <= cutoff]
                .drop(columns=["close_time_utc"])
                .reset_index(drop=True)
            )
            entry_ms = timeframe_to_ms(tf)
            htf_is: dict[str, pd.DataFrame] = {}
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

            t0 = time.perf_counter()
            feat = ensure_close_time_utc(
                compute_timeframe_features(is_entry, config=settings.strategy), tf
            )
            open_ns = _series_to_utc_ns(feat["timestamp"])
            close_ns = _series_to_utc_ns(feat["close_time_utc"])
            ema_200 = feat["ema_200"].to_numpy(dtype=np.float64, copy=True)
            closes = feat["close"].to_numpy(dtype=np.float64, copy=True)

            stream_caches[(sym, tf)] = ISStreamCache(
                symbol=sym,
                entry_tf=tf,
                open_ns=open_ns,
                close_ns=close_ns,
                opens=feat["open"].to_numpy(dtype=np.float64, copy=True),
                highs=feat["high"].to_numpy(dtype=np.float64, copy=True),
                lows=feat["low"].to_numpy(dtype=np.float64, copy=True),
                closes=closes,
                band_lower=feat["band_lower"].to_numpy(dtype=np.float64, copy=True),
                band_upper=feat["band_upper"].to_numpy(dtype=np.float64, copy=True),
                ema_200=ema_200,
                funding=funding_by_sym[sym],
                n_bars=len(feat),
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
            elapsed = time.perf_counter() - t0
            kept_here = 0
            for sig in emitted:
                stats["raw_emitted"] += 1
                sig_ns = _dt_to_utc_ns(sig.timestamp_utc)
                b_idx = close_to_idx[sig_ns]
                e200 = float(ema_200[b_idx])
                if not np.isfinite(e200):
                    stats["dropped_warmup_ema200"] += 1
                    continue

                tags = frozenset(
                    r.split(":", maxsplit=1)[0].strip()
                    for r in sig.veto_reasons
                    if not r.startswith("SIGNAL_COOLDOWN")
                )
                if "INVALID_SL_GEOMETRY" in tags:
                    stats["dropped_invalid_sl"] += 1
                    continue

                cl = float(closes[b_idx])
                ema_ok = (cl > e200) if sig.direction is Direction.LONG else (cl < e200)
                obs_bucket, obs_kind = _extract_obstruction_info(sig)
                candidates.append(
                    CandidateRecord(
                        signal=sig,
                        symbol=sym,
                        entry_tf=tf,
                        bar_idx=b_idx,
                        bar_close_ns=sig_ns,
                        veto_tags=tags,
                        obstruction_bucket=obs_bucket,
                        obstruction_kind=obs_kind,
                        ema200_aligned=ema_ok,
                    )
                )
                stats["kept_post_warmup"] += 1
                kept_here += 1

            print(
                f"[is-prep] {sym:<14} {tf:<4} is_bars={len(is_entry):>6} "
                f"emitted={len(emitted):>4} post_warmup={kept_here:>4} ({elapsed:.2f}s)",
                flush=True,
            )

    # 3. Build causal Weekly macro caches (left=4, right=4); hard-capped at max IS cutoff
    #    so no weekly candle closing after all IS periods is even processed.
    max_is_cutoff = max(split_by_tf.values())
    weekly_caches: dict[str, WeeklyCache] = {}
    for sym in symbols:
        w_full = ensure_close_time_utc(all_raw[(sym, "1w")], "1w")
        w_is = (
            w_full.loc[w_full["close_time_utc"] <= max_is_cutoff]
            .drop(columns=["close_time_utc"])
            .reset_index(drop=True)
        )
        weekly_caches[sym] = build_weekly_macro_cache(w_is, left=4, right=4, atr_period=14)

    return (
        split_by_tf,
        stream_caches,
        candidates,
        weekly_caches,
        stats,
        bt_cfg,
        risk_cfg,
        cooldown_bars,
    )


# =============================================================================
# Clean Uniform Variant A Simulator (with Cooldown=3 & Max Concurrent=1)
# =============================================================================


def _simulate_trade_exit(
    *,
    cand: CandidateRecord,
    cache: ISStreamCache,
    exit_mode: ExitMode,
    bt_cfg: BacktestConfig,
    risk_cfg: RiskConfig,
    unit_equity: float,
) -> AuditTrade | None:
    """Simulate a single Variant A entry at ``open[i + 1]`` strictly inside IS bars."""
    entry_idx = cand.bar_idx + 1
    if entry_idx >= cache.n_bars:
        return None

    sig = cand.signal
    direction = sig.direction
    raw_entry = float(cache.opens[entry_idx])
    sl_px = float(sig.sl_price)

    # Gap guard past SL (strictly known at open[i + 1]).
    if (direction is Direction.LONG and raw_entry <= sl_px) or (
        direction is Direction.SHORT and raw_entry >= sl_px
    ):
        return None

    sl_dist = abs(raw_entry - sl_px)
    sl_dist_pct = sl_dist / raw_entry
    denom = sl_dist_pct + risk_cfg.est_round_trip_cost_pct
    init_risk_usd = unit_equity * sig.effective_risk_pct
    raw_notional = (init_risk_usd / denom) if denom > 0.0 else 0.0
    entry_notional = min(raw_notional, unit_equity * risk_cfg.max_leverage)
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
    be_armed_x2b = False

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
        band_breached = (
            (direction is Direction.LONG and np.isfinite(b_lo) and c_px < b_lo)
            or (direction is Direction.SHORT and np.isfinite(b_up) and c_px > b_up)
        )

        if exit_mode == "X1":
            if not tp1_hit:
                sl_hit = (
                    (direction is Direction.LONG and l_px <= sl_px)
                    or (direction is Direction.SHORT and h_px >= sl_px)
                )
                if sl_hit:
                    rem_raw_exit = min(o_px, sl_px) if direction is Direction.LONG else max(o_px, sl_px)
                    exit_idx = b
                    exit_reason = "SL"
                    is_maker_exit = False
                    break

                hit_tp1 = (
                    (direction is Direction.LONG and h_px >= tp_15_px)
                    or (direction is Direction.SHORT and l_px <= tp_15_px)
                )
                if hit_tp1:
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
                    # BE + band trail strictly start on bar b + 1.
                    continue
            else:
                be_hit = (
                    (direction is Direction.LONG and l_px <= be_stop_px)
                    or (direction is Direction.SHORT and h_px >= be_stop_px)
                )
                if be_hit:
                    rem_raw_exit = (
                        min(o_px, be_stop_px) if direction is Direction.LONG else max(o_px, be_stop_px)
                    )
                    exit_idx = b
                    exit_reason = "TP1_THEN_BE"
                    is_maker_exit = False
                    break
                if band_breached:
                    rem_raw_exit = c_px
                    exit_idx = b
                    exit_reason = "TP1_THEN_BAND_EXIT"
                    is_maker_exit = False
                    break

        elif exit_mode in ("X2", "X2B"):
            active_stop = be_stop_px if (exit_mode == "X2B" and be_armed_x2b) else sl_px
            stop_hit = (
                (direction is Direction.LONG and l_px <= active_stop)
                or (direction is Direction.SHORT and h_px >= active_stop)
            )
            if stop_hit:
                rem_raw_exit = (
                    min(o_px, active_stop) if direction is Direction.LONG else max(o_px, active_stop)
                )
                exit_idx = b
                exit_reason = "BE_STOP" if (exit_mode == "X2B" and be_armed_x2b) else "SL"
                is_maker_exit = False
                break
            if band_breached:
                rem_raw_exit = c_px
                exit_idx = b
                exit_reason = "BAND_EXIT"
                is_maker_exit = False
                break
            if exit_mode == "X2B" and not be_armed_x2b:
                reached_15 = (
                    (direction is Direction.LONG and h_px >= tp_15_px)
                    or (direction is Direction.SHORT and l_px <= tp_15_px)
                )
                if reached_15:
                    be_armed_x2b = True

        else:  # X3: Fixed 2.0R All-Out
            sl_hit = (
                (direction is Direction.LONG and l_px <= sl_px)
                or (direction is Direction.SHORT and h_px >= sl_px)
            )
            if sl_hit:
                rem_raw_exit = min(o_px, sl_px) if direction is Direction.LONG else max(o_px, sl_px)
                exit_idx = b
                exit_reason = "SL"
                is_maker_exit = False
                break
            tp_hit = (
                (direction is Direction.LONG and h_px >= tp_20_px)
                or (direction is Direction.SHORT and l_px <= tp_20_px)
            )
            if tp_hit:
                rem_raw_exit = tp_20_px
                exit_idx = b
                exit_reason = "TP_2R"
                is_maker_exit = True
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

    # Strict PnL accounting identity assertion (zero slippage double-counting).
    filled_pnl = (
        (direction.sign * tp1_qty * (tp_15_px - entry_fill) if tp1_hit else 0.0)
        + direction.sign * rem_qty * (rem_exit_fill - entry_fill)
    )
    alt_net = filled_pnl - fees_usd + funding_pnl
    if abs(net_pnl - alt_net) > max(1e-9, 1e-11 * entry_notional):
        raise RuntimeError(f"PnL accounting error on {sig.signal_id}: {net_pnl} vs {alt_net}")

    gross_r = gross_pnl / init_risk_usd if init_risk_usd > 0.0 else 0.0
    r_mult = net_pnl / init_risk_usd if init_risk_usd > 0.0 else 0.0

    # Strict pre-SL MFE in R (exclude exit bar on SL / BE_STOP).
    if sl_dist > 0.0:
        if exit_reason in ("SL", "BE_STOP"):
            if exit_idx > entry_idx:
                best_px = (
                    float(np.max(cache.highs[entry_idx:exit_idx]))
                    if direction is Direction.LONG
                    else float(np.min(cache.lows[entry_idx:exit_idx]))
                )
                mfe_r = max(0.0, direction.sign * (best_px - raw_entry) / sl_dist)
            else:
                mfe_r = 0.0
        else:
            best_px = (
                float(np.max(cache.highs[entry_idx : exit_idx + 1]))
                if direction is Direction.LONG
                else float(np.min(cache.lows[entry_idx : exit_idx + 1]))
            )
            mfe_r = max(0.0, direction.sign * (best_px - raw_entry) / sl_dist)
    else:
        mfe_r = 0.0

    return AuditTrade(
        signal_id=sig.signal_id,
        symbol=cand.symbol,
        entry_tf=cand.entry_tf,
        setup_type=sig.setup_type.value,
        direction=direction.value,
        signal_bar_idx=cand.bar_idx,
        signal_time_ns=cand.bar_close_ns,
        entry_bar_idx=entry_idx,
        entry_time_ns=entry_time_ns,
        exit_bar_idx=exit_idx,
        exit_time_ns=exit_time_ns,
        raw_entry_price=raw_entry,
        sl_price=sl_px,
        tp1_hit=tp1_hit,
        exit_reason=exit_reason,
        effective_risk_pct=sig.effective_risk_pct,
        equity_at_entry_usd=unit_equity,
        initial_risk_usd=init_risk_usd,
        gross_pnl_usd=gross_pnl,
        slippage_usd=slip_usd,
        fees_usd=fees_usd,
        funding_pnl_usd=funding_pnl,
        net_pnl_usd=net_pnl,
        gross_r=gross_r,
        r_multiple=r_mult,
        mfe_pre_sl_r=mfe_r,
        is_instant_death=(exit_reason == "SL" and (exit_idx - entry_idx) <= 1),
        is_eod=is_eod,
    )


def run_bucket_simulation(
    *,
    filtered_candidates: list[CandidateRecord],
    stream_caches: dict[tuple[str, str], ISStreamCache],
    exit_mode: ExitMode,
    bt_cfg: BacktestConfig,
    risk_cfg: RiskConfig,
    cooldown_bars: int = 3,
) -> tuple[list[AuditTrade], dict[str, float], dict[str, int]]:
    """Apply cooldown=3 & max_concurrent=1 per stream, simulate, and rebase each TF from $10k."""
    init_eq = float(bt_cfg.initial_equity_usd)
    by_stream: dict[tuple[str, str], list[CandidateRecord]] = {}
    for c in filtered_candidates:
        by_stream.setdefault((c.symbol, c.entry_tf), []).append(c)

    telemetry = {
        "raw_cands": len(filtered_candidates),
        "skip_cooldown": 0,
        "skip_concurrent": 0,
        "skip_gap_or_end": 0,
        "eod_forced": 0,
    }
    unit_trades: list[AuditTrade] = []

    for key in sorted(by_stream):
        cache = stream_caches[key]
        stream_cands = sorted(by_stream[key], key=lambda x: (x.bar_idx, x.signal.direction.value))
        last_emitted_by_dir: dict[Direction, int] = {}
        active_exit_idx = -1

        for cand in stream_cands:
            d = cand.signal.direction
            prev_idx = last_emitted_by_dir.get(d)
            if prev_idx is not None and (cand.bar_idx - prev_idx) <= cooldown_bars:
                telemetry["skip_cooldown"] += 1
                continue
            last_emitted_by_dir[d] = cand.bar_idx

            entry_idx = cand.bar_idx + 1
            if entry_idx <= active_exit_idx:
                telemetry["skip_concurrent"] += 1
                continue

            tr = _simulate_trade_exit(
                cand=cand,
                cache=cache,
                exit_mode=exit_mode,
                bt_cfg=bt_cfg,
                risk_cfg=risk_cfg,
                unit_equity=init_eq,
            )
            if tr is None:
                telemetry["skip_gap_or_end"] += 1
                continue

            active_exit_idx = tr.exit_bar_idx
            if tr.is_eod:
                telemetry["eod_forced"] += 1
            unit_trades.append(tr)

    # Rebase each timeframe (15m, 1h, 4h) independently from $10,000 in chronological exit order.
    rebased: list[AuditTrade] = []
    max_dd_by_tf: dict[str, float] = {}
    for tf in AUDIT_TFS:
        sub = [t for t in unit_trades if t.entry_tf == tf]
        sub.sort(key=lambda t: (t.exit_time_ns, t.entry_time_ns, t.signal_id))
        eq = init_eq
        peak = init_eq
        max_dd = 0.0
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
                max_dd = max(max_dd, (peak - eq) / peak * 100.0)
            rebased.append(
                AuditTrade(
                    signal_id=t.signal_id,
                    symbol=t.symbol,
                    entry_tf=t.entry_tf,
                    setup_type=t.setup_type,
                    direction=t.direction,
                    signal_bar_idx=t.signal_bar_idx,
                    signal_time_ns=t.signal_time_ns,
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
                    mfe_pre_sl_r=t.mfe_pre_sl_r,
                    is_instant_death=t.is_instant_death,
                    is_eod=t.is_eod,
                )
            )
        max_dd_by_tf[tf] = max_dd

    # Combined 3x$10k = $30k capital drawdown across isolated TF IS accounts.
    tot_init = init_eq * len(AUDIT_TFS)
    eq_tot = tot_init
    peak_tot = tot_init
    dd_tot = 0.0
    for t in sorted(rebased, key=lambda x: (x.exit_time_ns, x.entry_time_ns, x.signal_id)):
        eq_tot += t.net_pnl_usd
        peak_tot = max(peak_tot, eq_tot)
        if peak_tot > 0.0:
            dd_tot = max(dd_tot, (peak_tot - eq_tot) / peak_tot * 100.0)
    max_dd_by_tf["TOTAL"] = dd_tot

    return rebased, max_dd_by_tf, telemetry


# =============================================================================
# Part 3: Selective Macro Weekly (1W) S/R-Zones (left=4, right=4)
# =============================================================================


def build_weekly_macro_cache(
    w_df: pd.DataFrame,
    *,
    left: int = 4,
    right: int = 4,
    atr_period: int = 14,
) -> WeeklyCache:
    """Detect strictly causal macro 1W pivots (left=4, right=4), visible at ``p + 4`` close."""
    if w_df.empty:
        return WeeklyCache(
            close_ns=np.empty(0, dtype=np.int64),
            atr_14=np.empty(0, dtype=np.float64),
            pivots=[],
            skipped_warmup_pivots=0,
        )
    df = ensure_close_time_utc(w_df, "1w").sort_values("timestamp").reset_index(drop=True)
    atr_arr = compute_atr(df, period=atr_period).to_numpy(dtype=np.float64, copy=True)
    close_ns = _series_to_utc_ns(df["close_time_utc"])
    opens = df["open"].to_numpy(dtype=np.float64, copy=False)
    highs = df["high"].to_numpy(dtype=np.float64, copy=False)
    lows = df["low"].to_numpy(dtype=np.float64, copy=False)
    closes = df["close"].to_numpy(dtype=np.float64, copy=False)

    pivots: list[WeeklyPivot] = []
    skipped = 0
    for conf_idx in range(left + right, len(df)):
        p = conf_idx - right
        p_atr = float(atr_arr[p])

        if highs[p] > float(np.max(highs[p - left : p])) and highs[p] >= float(
            np.max(highs[p + 1 : conf_idx + 1])
        ):
            if not np.isfinite(p_atr) or p_atr <= 0.0:
                skipped += 1
            else:
                b_lo = float(max(opens[p], closes[p]))
                b_hi = float(highs[p])
                pivots.append(
                    WeeklyPivot(
                        kind="HIGH",
                        pivot_idx=p,
                        confirmed_idx=conf_idx,
                        confirmed_time_ns=int(close_ns[conf_idx]),
                        box_low=b_lo,
                        box_high=b_hi,
                        center=0.5 * (b_lo + b_hi),
                        atr_14=p_atr,
                    )
                )

        if lows[p] < float(np.min(lows[p - left : p])) and lows[p] <= float(
            np.min(lows[p + 1 : conf_idx + 1])
        ):
            if not np.isfinite(p_atr) or p_atr <= 0.0:
                skipped += 1
            else:
                b_lo = float(lows[p])
                b_hi = float(min(opens[p], closes[p]))
                pivots.append(
                    WeeklyPivot(
                        kind="LOW",
                        pivot_idx=p,
                        confirmed_idx=conf_idx,
                        confirmed_time_ns=int(close_ns[conf_idx]),
                        box_low=b_lo,
                        box_high=b_hi,
                        center=0.5 * (b_lo + b_hi),
                        atr_14=p_atr,
                    )
                )

    pivots.sort(key=lambda pv: (pv.confirmed_time_ns, pv.pivot_idx, pv.kind))
    return WeeklyCache(
        close_ns=close_ns,
        atr_14=atr_arr,
        pivots=pivots,
        skipped_warmup_pivots=skipped,
    )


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


def get_macro_weekly_zones(
    wc: WeeklyCache,
    as_of_ns: int,
    *,
    cluster_tol_atr: float = 0.40,
    max_width_atr: float = 0.35,
) -> tuple[list[WeeklySRZone], float]:
    """Cluster causal macro 1W pivots (left=4, right=4) with narrow ``0.35 * ATR_14`` max width."""
    idx_after = int(np.searchsorted(wc.close_ns, as_of_ns, side="right"))
    latest_w_atr = float(wc.atr_14[idx_after - 1]) if idx_after > 0 else float("nan")

    clusters: list[dict[str, object]] = []
    for pv in wc.pivots:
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
        assert z.last_confirmed_ns <= as_of_ns, "Macro 1W causality leak detected!"
    zones.sort(key=lambda z: z.center)
    return zones, latest_w_atr


# =============================================================================
# Report Formatting (Parts 1, 2, 3)
# =============================================================================


def _fmt_part1_row(label: str, trades: list[AuditTrade], raw_cnt: int) -> str:
    n = len(trades)
    if n == 0:
        return (
            f"{label:<32} {raw_cnt:>5} {0:>4} {'0.0%':>6} {'+0.00':>7} {'+0.00':>7} "
            f"{'0.00':>6} {'0.00':>6} {'+0.000':>8} {'+0.00':>8} {'+0.00':>10}"
        )
    wins = [t for t in trades if t.net_pnl_usd > 0.0]
    losses = [t for t in trades if t.net_pnl_usd < 0.0]
    avg_w = float(np.mean([t.r_multiple for t in wins])) if wins else 0.0
    avg_l = float(np.mean([t.r_multiple for t in losses])) if losses else 0.0
    g_pf = _profit_factor([t.gross_pnl_usd for t in trades])
    n_pf = _profit_factor([t.net_pnl_usd for t in trades])
    exp_r = float(np.mean([t.r_multiple for t in trades]))
    sum_r = float(sum(t.r_multiple for t in trades))
    net_usd = float(sum(t.net_pnl_usd for t in trades))
    return (
        f"{label:<32} {raw_cnt:>5} {n:>4} {len(wins) / n * 100:>5.1f}% "
        f"{avg_w:>+7.2f} {avg_l:>+7.2f} {_fmt_pf(g_pf):>6} {_fmt_pf(n_pf):>6} "
        f"{exp_r:>+8.3f} {sum_r:>+8.2f} {net_usd:>+10,.2f}"
    )


def print_part1_veto_attribution(
    *,
    candidates: list[CandidateRecord],
    stream_caches: dict[tuple[str, str], ISStreamCache],
    bt_cfg: BacktestConfig,
    risk_cfg: RiskConfig,
    cooldown_bars: int,
) -> None:
    """Print Part 1 single-veto attribution under Exit X1 (combined + per TF)."""
    print("\n" + "=" * 112)
    print("DEEL 1 — VETO-ATTRIBUTIE AUDIT (IS-ONLY, 15m/1h/4h, EXIT X1: 50%@1.5R + BE + BAND TRAIL, GEEN TP2)")
    print("=" * 112)
    print(
        "Elke groep krijgt onafhankelijk signal_cooldown_bars=3 en max_concurrent=1; "
        "per TF rebased vanaf $10,000."
    )

    groups: list[tuple[str, list[CandidateRecord]]] = [
        ("CONFIRMED (huidige baseline)", [c for c in candidates if len(c.veto_tags) == 0]),
    ]
    only_obs = [c for c in candidates if c.veto_tags == frozenset({"OBSTRUCTION_RR"})]
    groups.append(("ONLY_OBSTRUCTION_RR", only_obs))
    for src in OBSTRUCTION_SOURCES:
        groups.append(
            (f"  |- {src}", [c for c in only_obs if c.obstruction_bucket == src])
        )
    other_obs = [c for c in only_obs if c.obstruction_bucket not in OBSTRUCTION_SOURCES]
    if other_obs:
        groups.append(("  |- other", other_obs))

    for tag in SINGLE_VETO_TAGS[1:]:
        groups.append((f"ONLY_{tag}", [c for c in candidates if c.veto_tags == frozenset({tag})]))

    kind_cnt = Counter(c.obstruction_kind for c in only_obs)
    print(
        f"ONLY_OBSTRUCTION_RR breakdown (n={len(only_obs)} raw): "
        f"tp1_only={kind_cnt['tp1_only']}, tp2_only={kind_cnt['tp2_only']}, both={kind_cnt['both']}"
    )

    sim_map: dict[str, tuple[list[AuditTrade], list[CandidateRecord]]] = {}
    for label, cands in groups:
        trades, _, _ = run_bucket_simulation(
            filtered_candidates=cands,
            stream_caches=stream_caches,
            exit_mode="X1",
            bt_cfg=bt_cfg,
            risk_cfg=risk_cfg,
            cooldown_bars=cooldown_bars,
        )
        sim_map[label] = (trades, cands)

    hdr = (
        f"{'Groep':<32} {'Raw#':>5} {'Trd':>4} {'Win%':>6} {'AvgW(R)':>7} {'AvgL(R)':>7} "
        f"{'GrsPF':>6} {'NetPF':>6} {'Exp(R)':>8} {'Sum(R)':>8} {'NetUSD':>10}"
    )

    for scope_title, tf_sel in (
        ("GECOMBINEERD (15m + 1h + 4h, som van 3x$10k IS)", None),
        ("15m IS (rebased $10,000)", "15m"),
        ("1h IS (rebased $10,000)", "1h"),
        ("4h IS (rebased $10,000)", "4h"),
    ):
        print(f"\n--- {scope_title} ---")
        print(hdr)
        print("-" * len(hdr))
        for label, _ in groups:
            all_tr, all_c = sim_map[label]
            sub_tr = all_tr if tf_sel is None else [t for t in all_tr if t.entry_tf == tf_sel]
            raw_n = len(all_c) if tf_sel is None else sum(1 for c in all_c if c.entry_tf == tf_sel)
            print(_fmt_part1_row(label, sub_tr, raw_n))


def _fmt_part2_row(label: str, trades: list[AuditTrade], dd_pct: float) -> str:
    n = len(trades)
    if n == 0:
        return (
            f"{label:<36} {0:>4} {'0.0%':>6} {'+0.00':>7} {'+0.00':>7} "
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
    sum_r = float(sum(t.r_multiple for t in trades))
    net_usd = float(sum(t.net_pnl_usd for t in trades))
    return (
        f"{label:<36} {n:>4} {len(wins) / n * 100:>5.1f}% {avg_w:>+7.2f} {avg_l:>+7.2f} "
        f"{g_exp:>+8.3f} {n_exp:>+8.3f} {_fmt_pf(g_pf):>6} {_fmt_pf(n_pf):>6} "
        f"{sum_r:>+8.2f} {net_usd:>+10,.2f} {dd_pct:>6.2f}%"
    )


def print_part2_raw_edge(
    *,
    candidates: list[CandidateRecord],
    stream_caches: dict[tuple[str, str], ISStreamCache],
    bt_cfg: BacktestConfig,
    risk_cfg: RiskConfig,
    cooldown_bars: int,
) -> list[AuditTrade]:
    """Run M0, M1 (X1/X2/X2b/X3) and M2 (X1/X2/X2b/X3) on IS and return M1 (X1) trades."""
    print("\n" + "=" * 124)
    print("DEEL 2 — RUWE TREND-EDGE TEST (IS-ONLY, 15m/1h/4h, ZONDER OBSTRUCTION_RR, PARAMETER-ARME EXITS)")
    print("=" * 124)
    print("  M0: alle huidige veto's actief + ema_200 warmup-fix (Exit X1)")
    print("  M1: negeer OBSTRUCTION_RR; behoud COUNTERTREND/CHOP/HTF_TRAP/ANTI_CHASE/PINCH/MIN_SL + ema200_aligned==True")
    print("  M2: kale MWhalekiller-band + ema200_aligned==True + MIN_SL_FLOOR (zonder overige veto's)")
    print("  Elke TF onafhankelijk rebased vanaf $10,000; TOTAL sommeert 3x$10k (MaxDD% op $30,000).")

    c_m0 = [c for c in candidates if len(c.veto_tags) == 0]
    c_m1 = [
        c
        for c in candidates
        if c.ema200_aligned and c.veto_tags.issubset({"OBSTRUCTION_RR"})
    ]
    c_m2 = [
        c
        for c in candidates
        if c.ema200_aligned and "MIN_SL_FLOOR" not in c.veto_tags
    ]

    configs: list[tuple[str, list[CandidateRecord], ExitMode]] = [
        ("M0  Baseline + X1", c_m0, "X1"),
        ("M1  Struct   + X1 (1.5R+BE+Band)", c_m1, "X1"),
        ("M1  Struct   + X2 (Pure Band)", c_m1, "X2"),
        ("M1  Struct   + X2b (Band+BE@1.5R)", c_m1, "X2B"),
        ("M1  Struct   + X3 (Fixed 2.0R)", c_m1, "X3"),
        ("M2  PureBand + X1 (1.5R+BE+Band)", c_m2, "X1"),
        ("M2  PureBand + X2 (Pure Band)", c_m2, "X2"),
        ("M2  PureBand + X2b (Band+BE@1.5R)", c_m2, "X2B"),
        ("M2  PureBand + X3 (Fixed 2.0R)", c_m2, "X3"),
    ]

    out_map: dict[str, tuple[list[AuditTrade], dict[str, float], dict[str, int]]] = {}
    for label, cands, mode in configs:
        out_map[label] = run_bucket_simulation(
            filtered_candidates=cands,
            stream_caches=stream_caches,
            exit_mode=mode,
            bt_cfg=bt_cfg,
            risk_cfg=risk_cfg,
            cooldown_bars=cooldown_bars,
        )

    hdr = (
        f"{'Model / Exit':<36} {'Trd':>4} {'Win%':>6} {'AvgW(R)':>7} {'AvgL(R)':>7} "
        f"{'GrsExpR':>8} {'NetExpR':>8} {'GrsPF':>6} {'NetPF':>6} {'Sum(R)':>8} {'NetUSD':>10} {'MaxDD%':>7}"
    )
    for scope_title, tf_sel in (
        ("TOTAAL IS (15m + 1h + 4h, 3x$10k)", None),
        ("15m IS (rebased $10,000)", "15m"),
        ("1h IS (rebased $10,000)", "1h"),
        ("4h IS (rebased $10,000)", "4h"),
    ):
        print(f"\n--- {scope_title} ---")
        print(hdr)
        print("-" * len(hdr))
        for label, _, _ in configs:
            tr_all, dd_map, _ = out_map[label]
            sub = tr_all if tf_sel is None else [t for t in tr_all if t.entry_tf == tf_sel]
            dd = dd_map["TOTAL"] if tf_sel is None else dd_map[tf_sel]
            print(_fmt_part2_row(label, sub, dd))

    print("\n--- Filter & EOD-telemetrie (IS-cutoff forced exits) ---")
    for label, _, _ in configs:
        tr_all, _, tel = out_map[label]
        print(
            f"  {label:<36}: raw={tel['raw_cands']:>4}, trd={len(tr_all):>4}, "
            f"skip_cd={tel['skip_cooldown']:>4}, skip_conc={tel['skip_concurrent']:>4}, "
            f"skip_gap/end={tel['skip_gap_or_end']:>2}, eod_is={tel['eod_forced']:>2}"
        )

    # Setup-type breakdown on M1 (X1)
    m1_x1_trades = out_map["M1  Struct   + X1 (1.5R+BE+Band)"][0]
    print("\n--- SetupType Breakdown op M1 (X1: 50%@1.5R + BE + Band Trail, IS) ---")
    shdr = (
        f"{'Scope':<11} {'SetupType':<16} {'Trd':>4} {'Win%':>6} {'TP1%':>6} "
        f"{'AvgW(R)':>7} {'AvgL(R)':>7} {'GrsExpR':>8} {'NetExpR':>8} {'GrsPF':>6} {'NetPF':>6} "
        f"{'Sum(R)':>8} {'NetUSD':>10}"
    )
    print(shdr)
    print("-" * len(shdr))
    for scope_lbl, tf_sel in (("15m+1h+4h", None), ("15m", "15m"), ("1h", "1h"), ("4h", "4h")):
        scope_tr = m1_x1_trades if tf_sel is None else [t for t in m1_x1_trades if t.entry_tf == tf_sel]
        for stype in ("A_SINGLE", "A_DOUBLE", "B_BREAK_RETEST"):
            sub = [t for t in scope_tr if t.setup_type == stype]
            n = len(sub)
            if n == 0:
                print(
                    f"{scope_lbl:<11} {stype:<16} {0:>4} {'0.0%':>6} {'0.0%':>6} "
                    f"{'+0.00':>7} {'+0.00':>7} {'+0.000':>8} {'+0.000':>8} {'0.00':>6} {'0.00':>6} "
                    f"{'+0.00':>8} {'+0.00':>10}"
                )
                continue
            wins = [t for t in sub if t.net_pnl_usd > 0.0]
            losses = [t for t in sub if t.net_pnl_usd < 0.0]
            tp1_pct = sum(1 for t in sub if t.tp1_hit) / n * 100.0
            avg_w = float(np.mean([t.r_multiple for t in wins])) if wins else 0.0
            avg_l = float(np.mean([t.r_multiple for t in losses])) if losses else 0.0
            g_exp = float(np.mean([t.gross_r for t in sub]))
            n_exp = float(np.mean([t.r_multiple for t in sub]))
            g_pf = _profit_factor([t.gross_pnl_usd for t in sub])
            n_pf = _profit_factor([t.net_pnl_usd for t in sub])
            print(
                f"{scope_lbl:<11} {stype:<16} {n:>4} {len(wins) / n * 100:>5.1f}% {tp1_pct:>5.1f}% "
                f"{avg_w:>+7.2f} {avg_l:>+7.2f} {g_exp:>+8.3f} {n_exp:>+8.3f} "
                f"{_fmt_pf(g_pf):>6} {_fmt_pf(n_pf):>6} {sum(t.r_multiple for t in sub):>+8.2f} "
                f"{sum(t.net_pnl_usd for t in sub):>+10,.2f}"
            )

    return m1_x1_trades


def print_part3_macro_weekly(
    *,
    m1_x1_trades: list[AuditTrade],
    weekly_caches: dict[str, WeeklyCache],
    split_by_tf: dict[str, pd.Timestamp],
) -> None:
    """Evaluate selective macro 1W S/R zones (left=4, right=4, max_width=0.35*ATR) on M1 (X1)."""
    print("\n" + "=" * 112)
    print(f"DEEL 3 — SELECTIEVE MACRO 1W S/R-ZONES (left=4, right=4, max_width=0.35*1W_ATR) OP M1 (X1, n={len(m1_x1_trades)})")
    print("=" * 112)

    ref_ns = int(split_by_tf["1h"].as_unit("ns").value)
    ref_str = split_by_tf["1h"].strftime("%Y-%m-%d UTC")
    print(f"\n--- Audit macro 1W-zones op 1h IS-cutoff ({ref_str}) ---")
    print(f"{'Symbol':<15} {'Pivots':>6} {'SkipWarm':>8} {'Zones':>6} {'T>=2':>5} {'Flips':>5} {'MedWidth%':>10}")
    print("-" * 62)
    for sym, wc in sorted(weekly_caches.items()):
        zones, _ = get_macro_weekly_zones(wc, ref_ns, cluster_tol_atr=0.40, max_width_atr=0.35)
        t2 = sum(1 for z in zones if z.touch_count >= 2)
        flips = sum(1 for z in zones if z.is_sr_flip)
        widths = [(z.zone_high - z.zone_low) / z.center * 100.0 for z in zones if z.center > 0]
        med_w = float(np.median(widths)) if widths else 0.0
        elig = sum(1 for p in wc.pivots if p.confirmed_time_ns <= ref_ns)
        print(f"{sym:<15} {elig:>6} {wc.skipped_warmup_pivots:>8} {len(zones):>6} {t2:>5} {flips:>5} {med_w:>9.2f}%")

    inside_cnt = 0
    flags: dict[str, dict[str, bool]] = {}
    for t in m1_x1_trades:
        wc = weekly_caches[t.symbol]
        zones, w_atr = get_macro_weekly_zones(
            wc, t.signal_time_ns, cluster_tol_atr=0.40, max_width_atr=0.35
        )
        entry = t.raw_entry_price
        sl_dist = abs(entry - t.sl_price)
        is_long = t.direction == "LONG"

        in_z = any(z.zone_low <= entry <= z.zone_high for z in zones)
        if in_z:
            inside_cnt += 1

        def _min_room(
            zl: list[WeeklySRZone],
            *,
            _e: float = entry,
            _sd: float = sl_dist,
            _il: bool = is_long,
        ) -> float | None:
            if _sd <= 0.0:
                return None
            dists = (
                [z.zone_low - _e for z in zl if z.zone_low > _e]
                if _il
                else [_e - z.zone_high for z in zl if z.zone_high < _e]
            )
            return (min(dists) / _sd) if dists else None

        def _at_conf(
            zl: list[WeeklySRZone],
            *,
            _e: float = entry,
            _wa: float = w_atr,
            _il: bool = is_long,
        ) -> bool:
            if not np.isfinite(_wa) or _wa <= 0.0:
                return False
            pad = 0.35 * _wa
            if _il:
                return any(z.zone_low <= _e <= z.zone_high + pad for z in zl)
            return any(z.zone_low - pad <= _e <= z.zone_high for z in zl)

        zt2 = [z for z in zones if z.touch_count >= 2]
        r_all = _min_room(zones)
        r_t2 = _min_room(zt2)
        flags[t.signal_id] = {
            "in_zone": in_z,
            "blocked_all": r_all is not None and r_all < 1.5,
            "blocked_t2": r_t2 is not None and r_t2 < 1.5,
            "conf_all": _at_conf(zones),
            "conf_t2": _at_conf(zt2),
        }

    n_tot = len(m1_x1_trades)
    pct_in = (inside_cnt / n_tot * 100.0) if n_tot > 0 else 0.0
    print(f"Entries exact binnenin een macro 1W-zone: {inside_cnt}/{n_tot} ({pct_in:.1f}%)")

    hdr = (
        f"{'Split (M1 + Exit X1)':<38} {'Trd':>4} {'Win%':>6} {'MFE>=1.5R%':>10} {'InstDeath%':>11} "
        f"{'GrsPF':>6} {'NetPF':>6} {'Exp(R)':>8} {'Sum(R)':>8} {'NetUSD':>10}"
    )

    def _emit_row(lbl: str, sub: list[AuditTrade]) -> None:
        n = len(sub)
        if n == 0:
            print(
                f"{lbl:<38} {0:>4} {'0.0%':>6} {'0.0%':>10} {'0.0%':>11} "
                f"{'0.00':>6} {'0.00':>6} {'+0.000':>8} {'+0.00':>8} {'+0.00':>10}"
            )
            return
        wins = sum(1 for t in sub if t.net_pnl_usd > 0.0)
        mfe15 = sum(1 for t in sub if t.mfe_pre_sl_r >= 1.5)
        inst = sum(1 for t in sub if t.is_instant_death)
        g_pf = _profit_factor([t.gross_pnl_usd for t in sub])
        n_pf = _profit_factor([t.net_pnl_usd for t in sub])
        print(
            f"{lbl:<38} {n:>4} {wins / n * 100:>5.1f}% {mfe15 / n * 100:>9.1f}% "
            f"{inst / n * 100:>10.1f}% {_fmt_pf(g_pf):>6} {_fmt_pf(n_pf):>6} "
            f"{float(np.mean([t.r_multiple for t in sub])):>+8.3f} "
            f"{sum(t.r_multiple for t in sub):>+8.2f} "
            f"{sum(t.net_pnl_usd for t in sub):>+10,.2f}"
        )

    print("\n--- Macro 1W Obstruction (< 1.5R bruto ruimte tot 1W macro-zone) ---")
    print(hdr)
    print("-" * len(hdr))
    _emit_row("Clean path (all 1W, >=1.5R/none)", [t for t in m1_x1_trades if not flags[t.signal_id]["blocked_all"]])
    _emit_row("Heading into 1W macro (<1.5R, all)", [t for t in m1_x1_trades if flags[t.signal_id]["blocked_all"]])
    _emit_row("Clean path (1W T>=2, >=1.5R/none)", [t for t in m1_x1_trades if not flags[t.signal_id]["blocked_t2"]])
    _emit_row("Heading into 1W macro (<1.5R, T>=2)", [t for t in m1_x1_trades if flags[t.signal_id]["blocked_t2"]])

    print("\n--- Macro 1W Positie & Confluence (<= 0.35*1W_ATR juiste zijde) ---")
    print(hdr)
    print("-" * len(hdr))
    _emit_row("Inside 1W macro zone", [t for t in m1_x1_trades if flags[t.signal_id]["in_zone"]])
    _emit_row("Outside 1W macro zone", [t for t in m1_x1_trades if not flags[t.signal_id]["in_zone"]])
    _emit_row("At 1W macro confluence (touch>=1)", [t for t in m1_x1_trades if flags[t.signal_id]["conf_all"]])
    _emit_row("No 1W macro nearby (touch>=1)", [t for t in m1_x1_trades if not flags[t.signal_id]["conf_all"]])
    _emit_row("At 1W macro confluence (touch>=2)", [t for t in m1_x1_trades if flags[t.signal_id]["conf_t2"]])
    _emit_row("No 1W macro nearby (touch>=2)", [t for t in m1_x1_trades if not flags[t.signal_id]["conf_t2"]])


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only IS (70%) veto attribution, raw trend-edge & macro 1W audit."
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
    t_all = time.perf_counter()

    (
        split_by_tf,
        stream_caches,
        candidates,
        weekly_caches,
        stats,
        bt_cfg,
        risk_cfg,
        cooldown_bars,
    ) = load_is_candidates(args.config)

    n_conf = sum(1 for c in candidates if len(c.veto_tags) == 0)
    n_single = sum(1 for c in candidates if len(c.veto_tags) == 1)
    n_multi = sum(1 for c in candidates if len(c.veto_tags) >= 2)

    print("\n=== Phase 3 In-Sample (70%) Raw Edge & Veto Audit — Variant A (15m/1h/4h, OOS untouched) ===")
    print(
        "IS cutoffs   : "
        + " | ".join(f"{tf} <= {split_by_tf[tf].strftime('%Y-%m-%d %H:%M UTC')}" for tf in AUDIT_TFS)
    )
    print(
        f"Candidate pool: raw_emitted={stats['raw_emitted']} | "
        f"dropped_ema200_warmup={stats['dropped_warmup_ema200']} | "
        f"dropped_invalid_sl={stats['dropped_invalid_sl']} | "
        f"kept={stats['kept_post_warmup']} "
        f"(confirmed={n_conf}, single_veto={n_single}, multi_veto={n_multi})"
    )

    print_part1_veto_attribution(
        candidates=candidates,
        stream_caches=stream_caches,
        bt_cfg=bt_cfg,
        risk_cfg=risk_cfg,
        cooldown_bars=cooldown_bars,
    )

    m1_x1_trades = print_part2_raw_edge(
        candidates=candidates,
        stream_caches=stream_caches,
        bt_cfg=bt_cfg,
        risk_cfg=risk_cfg,
        cooldown_bars=cooldown_bars,
    )

    print_part3_macro_weekly(
        m1_x1_trades=m1_x1_trades,
        weekly_caches=weekly_caches,
        split_by_tf=split_by_tf,
    )

    print(f"\nCompleted IS raw edge & veto audit in {time.perf_counter() - t_all:.2f}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

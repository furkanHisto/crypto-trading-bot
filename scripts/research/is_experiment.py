"""Read-only In-Sample (70%) exit ablation, causal 1W S/R test, and entry autopsy.

Strictly isolates the 70% In-Sample (``entry_time_utc <= per_tf_split_time_utc``) trades
of Variant A (``closed_candle``) and caps ALL simulated/inspected bars at
``close_time_utc <= per_tf_split_time_utc`` so Out-of-Sample (30%) data remains 100% untouched.

Zero production logic in ``src/`` or ``config/settings.yaml`` is modified.

Usage:
    python scripts/research/is_experiment.py
"""

from __future__ import annotations

import argparse
import itertools
import sys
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
from src.config import BacktestConfig, RiskConfig, load_settings
from src.data.storage import load_funding_rates, load_ohlcv
from src.strategy.schemas import Direction
from src.structure.features import compute_atr, compute_timeframe_features
from src.structure.mtf import ensure_close_time_utc

TF_ORDER = ("5m", "15m", "1h", "4h")
CORE_TFS = ("15m", "1h", "4h")
ExitProfile = Literal["E0", "E1", "E2", "E3"]

PROFILE_LABELS: dict[ExitProfile, str] = {
    "E0": "E0 Baseline (uncapped S/R TP1)",
    "E1": "E1 TP1_CAP_1.5R (min(struct, 1.5R))",
    "E2": "E2 TP1_CAP_1.0R (min(struct, 1.0R))",
    "E3": "E3 BE_AT_1R + TP1_CAP_1.5R",
}


@dataclass
class EntryTFCache:
    """Closed-candle arrays, causal features, funding schedule, and strict IS boundary."""

    open_ns: np.ndarray
    close_ns: np.ndarray
    opens: np.ndarray
    highs: np.ndarray
    lows: np.ndarray
    closes: np.ndarray
    band_lower: np.ndarray
    band_upper: np.ndarray
    band_width_atr: np.ndarray
    atr_14: np.ndarray
    ema_200: np.ndarray
    rvol_20: np.ndarray
    funding: FundingSchedule
    last_is_bar_idx: int


@dataclass(frozen=True)
class WeeklyPivot:
    """Strictly causal 1W swing pivot (left=2, right=2), visible only at ``p + 2`` close."""

    kind: Literal["HIGH", "LOW"]
    pivot_idx: int
    confirmed_idx: int
    pivot_time_ns: int
    confirmed_time_ns: int
    box_low: float
    box_high: float
    center: float
    atr_14: float


@dataclass
class WeeklySRZone:
    """Polarity-agnostic clustered Weekly body-to-wick S/R zone (no decay, no breach removal)."""

    zone_low: float
    zone_high: float
    center: float
    touch_count: int
    has_high: bool
    has_low: bool
    first_confirmed_ns: int
    last_confirmed_ns: int

    @property
    def is_sr_flip(self) -> bool:
        return self.has_high and self.has_low


@dataclass
class WeeklyCache:
    """Pre-computed causal 1W pivots and close-aligned ATR(14) series for one symbol."""

    close_ns: np.ndarray
    atr_14: np.ndarray
    pivots: list[WeeklyPivot]
    skipped_warmup_pivots: int


@dataclass
class SimulatedProfileTrade:
    """Re-simulated IS trade outcome under a specific exit profile (``E0..E3``)."""

    signal_id: str
    symbol: str
    entry_tf: str
    direction: str
    signal_bar_idx: int
    signal_time_ns: int
    entry_bar_idx: int
    entry_time_ns: int
    exit_bar_idx: int
    exit_time_ns: int
    raw_entry_price: float
    sl_price: float
    tp1_price_used: float
    tp2_price: float
    tp1_hit: bool
    be_armed_pre_tp1: bool
    exit_reason: str
    effective_risk_pct: float
    initial_risk_usd: float
    equity_at_entry_usd: float
    gross_pnl_usd: float
    slippage_usd: float
    fees_usd: float
    funding_pnl_usd: float
    net_pnl_usd: float
    r_multiple: float
    mfe_pre_sl_r: float
    is_instant_death: bool
    capped_at_is_cutoff: bool


def _series_to_utc_ns(series: pd.Series) -> np.ndarray:
    utc_s = (
        series.dt.tz_convert("UTC")
        if isinstance(series.dtype, pd.DatetimeTZDtype)
        else pd.to_datetime(series, utc=True)
    )
    return utc_s.dt.as_unit("ns").to_numpy(dtype=np.int64, copy=False)


def _fmt_pf(pf: float | None) -> str:
    if pf is None:
        return "INF"
    return f"{pf:.2f}"


def _profit_factor(vals: list[float] | np.ndarray) -> float | None:
    arr = np.asarray(vals, dtype=np.float64)
    if len(arr) == 0:
        return 0.0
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
# Data Loading & Strict IS Cutoff Construction
# =============================================================================


def load_caches(
    config_path: str,
    symbols: list[str],
    timeframes: list[str],
) -> tuple[
    dict[str, pd.Timestamp],
    dict[tuple[str, str], EntryTFCache],
    dict[str, WeeklyCache],
    BacktestConfig,
    RiskConfig,
]:
    """Load local OKX Parquet files and build strict IS boundary + causal Weekly caches."""
    settings = load_settings(config_path)
    raw_frames: dict[tuple[str, str], pd.DataFrame] = {}
    streams_by_tf: dict[str, list[StreamInput]] = {}

    for tf in timeframes:
        for sym in symbols:
            df = load_ohlcv(settings.data_dir, settings.exchange_id, sym, tf)
            if df.empty:
                continue
            raw_frames[(sym, tf)] = df
            stream = prepare_stream_input(
                symbol=sym,
                entry_tf=tf,
                entry_df=df,
                signals=[],
                compute_features=False,
            )
            streams_by_tf.setdefault(tf, []).append(stream)

    split_by_tf: dict[str, pd.Timestamp] = {}
    for tf, tf_streams in streams_by_tf.items():
        _, split_dt, _ = compute_chronological_split_time(
            tf_streams, oos_split_ratio=settings.backtest.oos_split_ratio
        )
        split_by_tf[tf] = pd.Timestamp(split_dt).tz_convert("UTC")

    funding_by_sym: dict[str, FundingSchedule] = {
        sym: FundingSchedule.from_dataframe(
            load_funding_rates(settings.data_dir, settings.exchange_id, sym)
        )
        for sym in symbols
    }

    tf_cache: dict[tuple[str, str], EntryTFCache] = {}
    for (sym, tf), df in raw_frames.items():
        feat = compute_timeframe_features(df, config=settings.strategy)
        feat = ensure_close_time_utc(feat, tf)
        open_ns = _series_to_utc_ns(feat["timestamp"])
        close_ns = _series_to_utc_ns(feat["close_time_utc"])
        split_ns = int(split_by_tf[tf].as_unit("ns").value)
        last_is_idx = int(np.searchsorted(close_ns, split_ns, side="right")) - 1

        tf_cache[(sym, tf)] = EntryTFCache(
            open_ns=open_ns,
            close_ns=close_ns,
            opens=feat["open"].to_numpy(dtype=np.float64, copy=True),
            highs=feat["high"].to_numpy(dtype=np.float64, copy=True),
            lows=feat["low"].to_numpy(dtype=np.float64, copy=True),
            closes=feat["close"].to_numpy(dtype=np.float64, copy=True),
            band_lower=feat["band_lower"].to_numpy(dtype=np.float64, copy=True),
            band_upper=feat["band_upper"].to_numpy(dtype=np.float64, copy=True),
            band_width_atr=feat["band_width_atr"].to_numpy(dtype=np.float64, copy=True),
            atr_14=feat["atr_14"].to_numpy(dtype=np.float64, copy=True),
            ema_200=feat["ema_200"].to_numpy(dtype=np.float64, copy=True),
            rvol_20=feat["rvol_20"].to_numpy(dtype=np.float64, copy=True),
            funding=funding_by_sym[sym],
            last_is_bar_idx=last_is_idx,
        )

    weekly_cache: dict[str, WeeklyCache] = {}
    for sym in symbols:
        w_df = load_ohlcv(settings.data_dir, settings.exchange_id, sym, "1w")
        weekly_cache[sym] = build_weekly_cache(w_df, left=2, right=2, atr_period=14)

    return split_by_tf, tf_cache, weekly_cache, settings.backtest, settings.risk


# =============================================================================
# Part 1: Controlled Exit Ablation Simulator (E0..E3, strict IS bar cap)
# =============================================================================


def _simulate_single_entry(
    *,
    row: pd.Series,
    cache: EntryTFCache,
    profile: ExitProfile,
    bt_cfg: BacktestConfig,
    risk_cfg: RiskConfig,
    equity_at_entry: float,
) -> SimulatedProfileTrade:
    """Re-simulate a single Variant A IS entry under exit profile E0..E3.

    Strictly refuses to read any bar beyond ``cache.last_is_bar_idx`` (0% OOS leakage).
    """
    direction = Direction(str(row["direction"]))
    sig_idx = int(row["signal_bar_idx"])
    entry_idx = int(row["entry_bar_idx"])
    assert entry_idx <= cache.last_is_bar_idx, "Entry index exceeds IS cutoff."

    raw_entry = float(cache.opens[entry_idx])
    sl_px = float(row["sl_price"])
    struct_tp1 = float(row["tp1_price"])
    tp2_px = float(row["tp2_price"])
    eff_risk_pct = float(row["effective_risk_pct"])

    sl_dist = abs(raw_entry - sl_px)
    sl_dist_pct = sl_dist / raw_entry
    denom = sl_dist_pct + risk_cfg.est_round_trip_cost_pct
    init_risk_usd = equity_at_entry * eff_risk_pct
    raw_notional = (init_risk_usd / denom) if denom > 0.0 else 0.0
    entry_notional = min(raw_notional, equity_at_entry * risk_cfg.max_leverage)
    entry_qty = entry_notional / raw_entry

    entry_fill = _apply_slippage(raw_entry, direction, True, bt_cfg.slippage_pct)
    entry_slip = entry_qty * abs(entry_fill - raw_entry)
    entry_fee = entry_qty * entry_fill * bt_cfg.taker_fee_pct

    # Apply TP1 cap strictly only when structural TP1 sits farther than the cap.
    if profile == "E0":
        tp1_px = struct_tp1
    elif profile in ("E1", "E3"):
        tp1_px = (
            min(struct_tp1, raw_entry + 1.5 * sl_dist)
            if direction is Direction.LONG
            else max(struct_tp1, raw_entry - 1.5 * sl_dist)
        )
    else:  # E2
        tp1_px = (
            min(struct_tp1, raw_entry + 1.0 * sl_dist)
            if direction is Direction.LONG
            else max(struct_tp1, raw_entry - 1.0 * sl_dist)
        )

    buf = bt_cfg.breakeven_fee_buffer_pct
    be_stop_px = entry_fill * (1.0 + buf) if direction is Direction.LONG else entry_fill * (1.0 - buf)
    be_trigger_1r = (
        raw_entry + 1.0 * sl_dist if direction is Direction.LONG else raw_entry - 1.0 * sl_dist
    )

    tp1_hit = False
    tp1_qty = 0.0
    tp1_fee = 0.0
    tp1_time_ns: int | None = None
    be_armed_pre_tp1 = False

    exit_idx = cache.last_is_bar_idx
    exit_reason = "IS_CUTOFF_EOD"
    rem_raw_exit = float(cache.closes[cache.last_is_bar_idx])
    is_maker_exit = False
    capped_at_is = False

    for b in range(entry_idx, cache.last_is_bar_idx + 1):
        o_px = float(cache.opens[b])
        h_px = float(cache.highs[b])
        l_px = float(cache.lows[b])
        c_px = float(cache.closes[b])
        is_last = b == cache.last_is_bar_idx

        if not tp1_hit:
            active_stop = be_stop_px if be_armed_pre_tp1 else sl_px
            stop_hit = (
                (direction is Direction.LONG and l_px <= active_stop)
                or (direction is Direction.SHORT and h_px >= active_stop)
            )
            if stop_hit:
                rem_raw_exit = (
                    min(o_px, active_stop) if direction is Direction.LONG else max(o_px, active_stop)
                )
                exit_idx = b
                exit_reason = "BE_PRE_TP1" if be_armed_pre_tp1 else "SL"
                is_maker_exit = False
                break

            hit_tp1 = (
                (direction is Direction.LONG and h_px >= tp1_px)
                or (direction is Direction.SHORT and l_px <= tp1_px)
            )
            if hit_tp1:
                tp1_hit = True
                tp1_qty = entry_qty * bt_cfg.tp1_partial_pct
                tp1_fee = tp1_qty * tp1_px * bt_cfg.maker_fee_pct
                tp1_time_ns = int(cache.close_ns[b])
                if is_last:
                    exit_idx = b
                    exit_reason = "TP1_THEN_EOD"
                    rem_raw_exit = c_px
                    is_maker_exit = False
                    capped_at_is = True
                    break
                # BE_STOP, TP2, and runner band-invalidation strictly start on bar b + 1.
                continue

            # Profile E3: arm BE strictly from bar b + 1 once +1.0R gross is touched without SL.
            if profile == "E3" and not be_armed_pre_tp1:
                touched_1r = (
                    (direction is Direction.LONG and h_px >= be_trigger_1r)
                    or (direction is Direction.SHORT and l_px <= be_trigger_1r)
                )
                if touched_1r:
                    be_armed_pre_tp1 = True
        else:
            # Post-TP1 runner (strictly bar >= tp1_bar + 1): BE_STOP -> TP2 -> BAND_INVALIDATION.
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

            tp2_hit = (
                (direction is Direction.LONG and h_px >= tp2_px)
                or (direction is Direction.SHORT and l_px <= tp2_px)
            )
            if tp2_hit:
                rem_raw_exit = tp2_px
                exit_idx = b
                exit_reason = "TP1_THEN_TP2"
                is_maker_exit = True
                break

            if bt_cfg.runner_band_invalidation_exit:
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
            capped_at_is = True
            break

    rem_qty = entry_qty - tp1_qty if tp1_hit else entry_qty
    exit_slip_pct = 0.0 if is_maker_exit else bt_cfg.slippage_pct
    exit_fee_rate = bt_cfg.maker_fee_pct if is_maker_exit else bt_cfg.taker_fee_pct
    rem_exit_fill = _apply_slippage(rem_raw_exit, direction, False, exit_slip_pct)
    rem_slip = rem_qty * abs(rem_exit_fill - rem_raw_exit)
    rem_fee = rem_qty * rem_exit_fill * exit_fee_rate

    gross_tp1 = direction.sign * tp1_qty * (tp1_px - raw_entry) if tp1_hit else 0.0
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

    # Exact PnL identity check (zero slippage double-counting).
    filled_pnl = (
        (direction.sign * tp1_qty * (tp1_px - entry_fill) if tp1_hit else 0.0)
        + direction.sign * rem_qty * (rem_exit_fill - entry_fill)
    )
    alt_net = filled_pnl - fees_usd + funding_pnl
    if abs(net_pnl - alt_net) > max(1e-9, 1e-11 * entry_notional):
        raise RuntimeError(
            f"PnL identity mismatch for {row['signal_id']} ({profile}): {net_pnl} vs {alt_net}"
        )

    r_mult = net_pnl / init_risk_usd if init_risk_usd > 0.0 else 0.0

    # Strict pre-SL MFE in R (exclude exit bar when stopped out without tick data).
    if sl_dist > 0.0:
        if exit_reason in ("SL", "BE_PRE_TP1"):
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

    instant_death = exit_reason == "SL" and (exit_idx - entry_idx) <= 1

    return SimulatedProfileTrade(
        signal_id=str(row["signal_id"]),
        symbol=str(row["symbol"]),
        entry_tf=str(row["entry_tf"]),
        direction=direction.value,
        signal_bar_idx=sig_idx,
        signal_time_ns=int(cache.close_ns[sig_idx]),
        entry_bar_idx=entry_idx,
        entry_time_ns=entry_time_ns,
        exit_bar_idx=exit_idx,
        exit_time_ns=exit_time_ns,
        raw_entry_price=raw_entry,
        sl_price=sl_px,
        tp1_price_used=tp1_px,
        tp2_price=tp2_px,
        tp1_hit=tp1_hit,
        be_armed_pre_tp1=be_armed_pre_tp1,
        exit_reason=exit_reason,
        effective_risk_pct=eff_risk_pct,
        initial_risk_usd=init_risk_usd,
        equity_at_entry_usd=equity_at_entry,
        gross_pnl_usd=gross_pnl,
        slippage_usd=slip_usd,
        fees_usd=fees_usd,
        funding_pnl_usd=funding_pnl,
        net_pnl_usd=net_pnl,
        r_multiple=r_mult,
        mfe_pre_sl_r=mfe_r,
        is_instant_death=instant_death,
        capped_at_is_cutoff=capped_at_is,
    )


def run_profile_per_tf_rebased(
    *,
    is_raw: pd.DataFrame,
    tf_cache: dict[tuple[str, str], EntryTFCache],
    profile: ExitProfile,
    bt_cfg: BacktestConfig,
    risk_cfg: RiskConfig,
) -> tuple[list[SimulatedProfileTrade], dict[str, float], int, int]:
    """Simulate all 125 IS entries and rebase each TF independently from ``$10,000``.

    Returns:
        ``(rebased_trades, max_dd_by_tf, overlap_count, is_eod_count)``
    """
    init_eq = float(bt_cfg.initial_equity_usd)
    # First simulate at unit base equity ($10,000) to obtain exact exit times & R-multiples.
    unit_trades: list[SimulatedProfileTrade] = []
    for _, row in is_raw.iterrows():
        cache = tf_cache[(str(row["symbol"]), str(row["entry_tf"]))]
        unit_trades.append(
            _simulate_single_entry(
                row=row,
                cache=cache,
                profile=profile,
                bt_cfg=bt_cfg,
                risk_cfg=risk_cfg,
                equity_at_entry=init_eq,
            )
        )

    # Check whether any trade overlaps the next entry on the same (symbol, entry_tf).
    overlap_count = 0
    by_stream: dict[tuple[str, str], list[SimulatedProfileTrade]] = {}
    for t in unit_trades:
        by_stream.setdefault((t.symbol, t.entry_tf), []).append(t)
    for st_trades in by_stream.values():
        st_trades.sort(key=lambda x: x.entry_bar_idx)
        for prev_t, next_t in itertools.pairwise(st_trades):
            if prev_t.exit_bar_idx >= next_t.entry_bar_idx:
                overlap_count += 1

    is_eod_count = sum(1 for t in unit_trades if t.capped_at_is_cutoff)

    # Rebase each timeframe independently from $10,000 in chronological exit order
    # (exact same logic as `metrics.py::_rebase_trades_and_equity`).
    rebased: list[SimulatedProfileTrade] = []
    max_dd_by_tf: dict[str, float] = {}
    for tf in TF_ORDER:
        sub = [t for t in unit_trades if t.entry_tf == tf]
        sub.sort(key=lambda t: (t.exit_time_ns, t.entry_time_ns, t.signal_id))
        eq = init_eq
        peak = init_eq
        max_dd = 0.0
        for t in sub:
            scale = eq / t.equity_at_entry_usd if t.equity_at_entry_usd > 0.0 else 0.0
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
                SimulatedProfileTrade(
                    signal_id=t.signal_id,
                    symbol=t.symbol,
                    entry_tf=t.entry_tf,
                    direction=t.direction,
                    signal_bar_idx=t.signal_bar_idx,
                    signal_time_ns=t.signal_time_ns,
                    entry_bar_idx=t.entry_bar_idx,
                    entry_time_ns=t.entry_time_ns,
                    exit_bar_idx=t.exit_bar_idx,
                    exit_time_ns=t.exit_time_ns,
                    raw_entry_price=t.raw_entry_price,
                    sl_price=t.sl_price,
                    tp1_price_used=t.tp1_price_used,
                    tp2_price=t.tp2_price,
                    tp1_hit=t.tp1_hit,
                    be_armed_pre_tp1=t.be_armed_pre_tp1,
                    exit_reason=t.exit_reason,
                    effective_risk_pct=t.effective_risk_pct,
                    initial_risk_usd=eq_before * t.effective_risk_pct,
                    equity_at_entry_usd=eq_before,
                    gross_pnl_usd=g,
                    slippage_usd=sl,
                    fees_usd=fe,
                    funding_pnl_usd=fu,
                    net_pnl_usd=net,
                    r_multiple=t.r_multiple,
                    mfe_pre_sl_r=t.mfe_pre_sl_r,
                    is_instant_death=t.is_instant_death,
                    capped_at_is_cutoff=t.capped_at_is_cutoff,
                )
            )
        max_dd_by_tf[tf] = max_dd

    # Combined 4x$10k = $40k capital sum equity drawdown (no IS/OOS calendar mixing).
    total_init = init_eq * len({t.entry_tf for t in rebased})
    eq_tot = total_init
    peak_tot = total_init
    max_dd_tot = 0.0
    for t in sorted(rebased, key=lambda x: (x.exit_time_ns, x.entry_time_ns, x.signal_id)):
        eq_tot += t.net_pnl_usd
        peak_tot = max(peak_tot, eq_tot)
        if peak_tot > 0.0:
            max_dd_tot = max(max_dd_tot, (peak_tot - eq_tot) / peak_tot * 100.0)
    max_dd_by_tf["TOTAL"] = max_dd_tot

    return rebased, max_dd_by_tf, overlap_count, is_eod_count


def print_part1_ablation(
    results: dict[ExitProfile, tuple[list[SimulatedProfileTrade], dict[str, float], int, int]],
) -> None:
    """Print Part 1 exit ablation tables for TOTAL IS and per timeframe."""
    print("\n" + "=" * 106)
    print("DEEL 1 — GECONTROLEERDE EXIT-ABLATIE (IS-ONLY, 125 TRADES, VARIANT A CLOSED_CANDLE)")
    print("=" * 106)
    print(
        "Elke TF is onafhankelijk rebased vanaf $10,000. TOTAL IS sommeert de 4 TF-rekeningen "
        "(MaxDD% op $40,000 startkapitaal)."
    )

    for scope_label, tf_filter in (
        ("TOTAL IS (alle 4 TFs: 5m/15m/1h/4h)", None),
        ("15m IS (rebased $10,000)", "15m"),
        ("1h IS (rebased $10,000)", "1h"),
        ("4h IS (rebased $10,000)", "4h"),
        ("5m IS (rebased $10,000)", "5m"),
    ):
        print(f"\n--- {scope_label} ---")
        hdr = (
            f"{'Profiel':<36} {'Trd':>4} {'Win%':>6} {'TP1%':>6} {'AvgW(R)':>8} "
            f"{'AvgL(R)':>8} {'Exp(R)':>8} {'Sum(R)':>8} {'PF':>6} {'NetUSD':>10} {'MaxDD%':>7}"
        )
        print(hdr)
        print("-" * len(hdr))
        for prof in ("E0", "E1", "E2", "E3"):
            trades_all, dd_map, _, _ = results[prof]  # type: ignore[index]
            sub = trades_all if tf_filter is None else [t for t in trades_all if t.entry_tf == tf_filter]
            n = len(sub)
            wins = [t for t in sub if t.net_pnl_usd > 0.0]
            losses = [t for t in sub if t.net_pnl_usd < 0.0]
            win_pct = (len(wins) / n * 100.0) if n > 0 else 0.0
            tp1_pct = (sum(1 for t in sub if t.tp1_hit) / n * 100.0) if n > 0 else 0.0
            avg_w = float(np.mean([t.r_multiple for t in wins])) if wins else 0.0
            avg_l = float(np.mean([t.r_multiple for t in losses])) if losses else 0.0
            exp_r = float(np.mean([t.r_multiple for t in sub])) if n > 0 else 0.0
            sum_r = float(sum(t.r_multiple for t in sub))
            pf = _profit_factor([t.net_pnl_usd for t in sub])
            net_usd = float(sum(t.net_pnl_usd for t in sub))
            dd_pct = dd_map["TOTAL"] if tf_filter is None else dd_map[tf_filter]
            print(
                f"{PROFILE_LABELS[prof]:<36} {n:>4} {win_pct:>5.1f}% {tp1_pct:>5.1f}% "  # type: ignore[index]
                f"{avg_w:>+8.2f} {avg_l:>+8.2f} {exp_r:>+8.3f} {sum_r:>+8.2f} "
                f"{_fmt_pf(pf):>6} {net_usd:>+10,.2f} {dd_pct:>6.2f}%"
            )

    print("\n--- ExitReason-verdeling per profiel (TOTAL IS, n=125) ---")
    for prof in ("E0", "E1", "E2", "E3"):
        trades_all, _, overlaps, eods = results[prof]  # type: ignore[index]
        counts: dict[str, int] = {}
        for t in trades_all:
            counts[t.exit_reason] = counts.get(t.exit_reason, 0) + 1
        summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        print(f"  {prof}: {summary}  | overlaps={overlaps}, is_cutoff_eod={eods}")


# =============================================================================
# Part 2: Strictly Causal Macro Weekly (1W) S/R-Zones & S/R-Flip Test
# =============================================================================


def build_weekly_cache(
    w_df: pd.DataFrame,
    *,
    left: int = 2,
    right: int = 2,
    atr_period: int = 14,
) -> WeeklyCache:
    """Detect strictly causal 1W pivots (left=2, right=2) with body-to-wick boxes."""
    if w_df.empty:
        return WeeklyCache(
            close_ns=np.empty(0, dtype=np.int64),
            atr_14=np.empty(0, dtype=np.float64),
            pivots=[],
            skipped_warmup_pivots=0,
        )
    if "is_closed" in w_df.columns and (~w_df["is_closed"].astype(bool)).any():
        raise ValueError("Weekly DataFrame contains unclosed candles.")

    df = ensure_close_time_utc(w_df, "1w").sort_values("timestamp").reset_index(drop=True)
    atr_arr = compute_atr(df, period=atr_period).to_numpy(dtype=np.float64, copy=True)
    close_ns = _series_to_utc_ns(df["close_time_utc"])
    opens = df["open"].to_numpy(dtype=np.float64, copy=False)
    highs = df["high"].to_numpy(dtype=np.float64, copy=False)
    lows = df["low"].to_numpy(dtype=np.float64, copy=False)
    closes = df["close"].to_numpy(dtype=np.float64, copy=False)

    pivots: list[WeeklyPivot] = []
    skipped_warmup = 0
    n = len(df)
    for conf_idx in range(left + right, n):
        p = conf_idx - right
        p_atr = float(atr_arr[p])

        is_high = highs[p] > float(np.max(highs[p - left : p])) and highs[p] >= float(
            np.max(highs[p + 1 : conf_idx + 1])
        )
        if is_high:
            if not np.isfinite(p_atr) or p_atr <= 0.0:
                skipped_warmup += 1
            else:
                b_lo = float(max(opens[p], closes[p]))
                b_hi = float(highs[p])
                pivots.append(
                    WeeklyPivot(
                        kind="HIGH",
                        pivot_idx=p,
                        confirmed_idx=conf_idx,
                        pivot_time_ns=int(close_ns[p]),
                        confirmed_time_ns=int(close_ns[conf_idx]),
                        box_low=b_lo,
                        box_high=b_hi,
                        center=0.5 * (b_lo + b_hi),
                        atr_14=p_atr,
                    )
                )

        is_low = lows[p] < float(np.min(lows[p - left : p])) and lows[p] <= float(
            np.min(lows[p + 1 : conf_idx + 1])
        )
        if is_low:
            if not np.isfinite(p_atr) or p_atr <= 0.0:
                skipped_warmup += 1
            else:
                b_lo = float(lows[p])
                b_hi = float(min(opens[p], closes[p]))
                pivots.append(
                    WeeklyPivot(
                        kind="LOW",
                        pivot_idx=p,
                        confirmed_idx=conf_idx,
                        pivot_time_ns=int(close_ns[p]),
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
        skipped_warmup_pivots=skipped_warmup,
    )


def _clamp_box_width(lo: float, hi: float, center: float, max_width: float) -> tuple[float, float]:
    """Cap zone width to ``max_width`` symmetrically around ``center`` without inverting edges."""
    if hi - lo <= max_width:
        return lo, hi
    half = 0.5 * max_width
    new_lo = max(lo, center - half)
    new_hi = min(hi, center + half)
    if new_hi - new_lo > max_width:
        new_lo = center - half
        new_hi = center + half
    return min(new_lo, new_hi), max(new_lo, new_hi)


def get_causal_weekly_sr_zones(
    w_cache: WeeklyCache,
    as_of_ns: int,
    *,
    cluster_tol_atr: float = 0.40,
    max_width_atr: float = 0.75,
) -> tuple[list[WeeklySRZone], float]:
    """Cluster all 1W pivots strictly with ``confirmed_time_ns <= as_of_ns`` (polarity-agnostic).

    No 180-bar recency expiry and no breach removal (multi-year macro institutional levels).
    Returns ``(zones, latest_closed_weekly_atr)``.
    """
    idx_after = int(np.searchsorted(w_cache.close_ns, as_of_ns, side="right"))
    latest_w_atr = float(w_cache.atr_14[idx_after - 1]) if idx_after > 0 else float("nan")

    clusters: list[dict[str, object]] = []
    for pv in w_cache.pivots:
        if pv.confirmed_time_ns > as_of_ns:
            break  # pivots are sorted ascending by confirmed_time_ns

        tol = cluster_tol_atr * pv.atr_14
        best_idx = -1
        best_dist = float("inf")
        for idx, cl in enumerate(clusters):
            c_px = float(cl["center"])  # type: ignore[arg-type]
            dist = abs(pv.center - c_px)
            if dist <= tol and dist < best_dist:
                best_dist = dist
                best_idx = idx

        max_w = max_width_atr * pv.atr_14
        if best_idx < 0:
            z_lo, z_hi = _clamp_box_width(pv.box_low, pv.box_high, pv.center, max_w)
            clusters.append(
                {
                    "zone_low": z_lo,
                    "zone_high": z_hi,
                    "center_sum": pv.center,
                    "center": pv.center,
                    "count": 1,
                    "has_high": pv.kind == "HIGH",
                    "has_low": pv.kind == "LOW",
                    "first_ns": pv.confirmed_time_ns,
                    "last_ns": pv.confirmed_time_ns,
                }
            )
        else:
            cl = clusters[best_idx]
            new_cnt = int(cl["count"]) + 1  # type: ignore[arg-type]
            new_sum = float(cl["center_sum"]) + pv.center  # type: ignore[arg-type]
            new_center = new_sum / new_cnt
            raw_lo = min(float(cl["zone_low"]), pv.box_low)  # type: ignore[arg-type]
            raw_hi = max(float(cl["zone_high"]), pv.box_high)  # type: ignore[arg-type]
            z_lo, z_hi = _clamp_box_width(raw_lo, raw_hi, new_center, max_w)
            cl["zone_low"] = z_lo
            cl["zone_high"] = z_hi
            cl["center_sum"] = new_sum
            cl["center"] = new_center
            cl["count"] = new_cnt
            cl["has_high"] = bool(cl["has_high"]) or (pv.kind == "HIGH")
            cl["has_low"] = bool(cl["has_low"]) or (pv.kind == "LOW")
            cl["last_ns"] = max(int(cl["last_ns"]), pv.confirmed_time_ns)  # type: ignore[arg-type]

    zones = [
        WeeklySRZone(
            zone_low=float(cl["zone_low"]),  # type: ignore[arg-type]
            zone_high=float(cl["zone_high"]),  # type: ignore[arg-type]
            center=float(cl["center"]),  # type: ignore[arg-type]
            touch_count=int(cl["count"]),  # type: ignore[arg-type]
            has_high=bool(cl["has_high"]),
            has_low=bool(cl["has_low"]),
            first_confirmed_ns=int(cl["first_ns"]),  # type: ignore[arg-type]
            last_confirmed_ns=int(cl["last_ns"]),  # type: ignore[arg-type]
        )
        for cl in clusters
    ]
    # Hard causality assertion: zero look-ahead weekly pivots may leak.
    for z in zones:
        assert z.last_confirmed_ns <= as_of_ns, "Weekly S/R causality leak detected!"
    zones.sort(key=lambda z: z.center)
    return zones, latest_w_atr


def _format_diag_row(
    label: str,
    trades: list[SimulatedProfileTrade],
    e0_ref: dict[str, SimulatedProfileTrade],
) -> str:
    n = len(trades)
    if n == 0:
        return (
            f"{label:<36} {0:>4} {'0.0%':>6} {'0.0%':>10} {'0.0%':>13} "
            f"{'+0.000':>8} {'0.00':>6} {'+0.00':>10}"
        )
    wins = sum(1 for t in trades if t.net_pnl_usd > 0.0)
    mfe_15 = sum(1 for t in trades if e0_ref[t.signal_id].mfe_pre_sl_r >= 1.5)
    inst_d = sum(1 for t in trades if e0_ref[t.signal_id].is_instant_death)
    exp_r = float(np.mean([t.r_multiple for t in trades]))
    pf = _profit_factor([t.net_pnl_usd for t in trades])
    net_usd = float(sum(t.net_pnl_usd for t in trades))
    return (
        f"{label:<36} {n:>4} {wins / n * 100:>5.1f}% {mfe_15 / n * 100:>9.1f}% "
        f"{inst_d / n * 100:>12.1f}% {exp_r:>+8.3f} {_fmt_pf(pf):>6} {net_usd:>+10,.2f}"
    )


def print_part2_weekly_sr(
    *,
    e0_core: list[SimulatedProfileTrade],
    e1_core: list[SimulatedProfileTrade],
    weekly_cache: dict[str, WeeklyCache],
    split_by_tf: dict[str, pd.Timestamp],
) -> None:
    """Evaluate 1W macro obstruction and confluence on the 113 IS trades (15m/1h/4h)."""
    print("\n" + "=" * 106)
    print(f"DEEL 2 — CAUSALE MACRO WEEKLY (1W) S/R-ZONES & S/R-FLIP TEST (IS-ONLY, 15m/1h/4h, n={len(e0_core)})")
    print("=" * 106)
    print(
        "Pivots: left=2, right=2 (zichtbaar vanaf close_time[p+2]); body-to-wick box; "
        "polariteit-agnostisch cluster (tol=0.40*ATR_14[p], max_width=0.75*ATR_14[p]); "
        "GEEN recency- of breach-verwijdering."
    )

    # Audit weekly zone density per symbol at the 1h IS cutoff (no OOS inspection).
    ref_ns = int(split_by_tf["1h"].as_unit("ns").value)
    ref_str = split_by_tf["1h"].strftime("%Y-%m-%d UTC")
    print(f"\n--- Audit causale 1W-zones op 1h IS-cutoff ({ref_str}) ---")
    print(f"{'Symbol':<15} {'Pivots':>6} {'SkipWarm':>8} {'Zones':>6} {'T>=2':>5} {'Flips':>5} {'MedWidth%':>10}")
    print("-" * 62)
    for sym, wc in sorted(weekly_cache.items()):
        zones, _ = get_causal_weekly_sr_zones(wc, ref_ns)
        t2 = sum(1 for z in zones if z.touch_count >= 2)
        flips = sum(1 for z in zones if z.is_sr_flip)
        widths = [(z.zone_high - z.zone_low) / z.center * 100.0 for z in zones if z.center > 0]
        med_w = float(np.median(widths)) if widths else 0.0
        elig_piv = sum(1 for p in wc.pivots if p.confirmed_time_ns <= ref_ns)
        print(f"{sym:<15} {elig_piv:>6} {wc.skipped_warmup_pivots:>8} {len(zones):>6} {t2:>5} {flips:>5} {med_w:>9.2f}%")

    # Compute causal 1W flags per trade strictly at signal_time_ns.
    flags: dict[str, dict[str, bool]] = {}
    inside_any_count = 0
    for t in e0_core:
        wc = weekly_cache[t.symbol]
        zones, w_atr = get_causal_weekly_sr_zones(wc, t.signal_time_ns)
        entry = t.raw_entry_price
        sl_dist = abs(entry - t.sl_price)
        is_long = t.direction == "LONG"

        in_zone = any(z.zone_low <= entry <= z.zone_high for z in zones)
        if in_zone:
            inside_any_count += 1

        def _min_room_r(
            z_list: list[WeeklySRZone],
            *,
            _entry: float = entry,
            _sl_dist: float = sl_dist,
            _is_long: bool = is_long,
        ) -> float | None:
            if _sl_dist <= 0.0:
                return None
            dists = (
                [z.zone_low - _entry for z in z_list if z.zone_low > _entry]
                if _is_long
                else [_entry - z.zone_high for z in z_list if z.zone_high < _entry]
            )
            return (min(dists) / _sl_dist) if dists else None

        def _at_conf(
            z_list: list[WeeklySRZone],
            *,
            _entry: float = entry,
            _w_atr: float = w_atr,
            _is_long: bool = is_long,
        ) -> bool:
            if not np.isfinite(_w_atr) or _w_atr <= 0.0:
                return False
            pad = 0.35 * _w_atr
            if _is_long:
                return any(z.zone_low <= _entry <= z.zone_high + pad for z in z_list)
            return any(z.zone_low - pad <= _entry <= z.zone_high for z in z_list)

        zones_t2 = [z for z in zones if z.touch_count >= 2]
        zones_flip = [z for z in zones if z.is_sr_flip]
        room_all = _min_room_r(zones)
        room_t2 = _min_room_r(zones_t2)

        flags[t.signal_id] = {
            "blocked_all": room_all is not None and room_all < 1.5,
            "blocked_t2": room_t2 is not None and room_t2 < 1.5,
            "conf_t1": _at_conf(zones),
            "conf_t2": _at_conf(zones_t2),
            "conf_flip": _at_conf(zones_flip),
        }

    print(f"Info: {inside_any_count}/{len(e0_core)} IS entries liggen exact binnenin een actieve 1W body-to-wick box.")

    e0_ref = {t.signal_id: t for t in e0_core}
    hdr = (
        f"{'Split':<36} {'Trd':>4} {'Win%':>6} {'MFE>=1.5R%':>10} {'InstDeath%':>13} "
        f"{'Exp(R)':>8} {'PF':>6} {'NetUSD*':>10}"
    )

    for prof_name, trade_list in (("E0 Baseline", e0_core), ("E1 TP1_CAP_1.5R", e1_core)):
        print(f"\n--- 1W Obstruction (< 1.5R bruto ruimte tot 1W-zone) — {prof_name} ---")
        print(hdr)
        print("-" * len(hdr))
        clean_all = [t for t in trade_list if not flags[t.signal_id]["blocked_all"]]
        blk_all = [t for t in trade_list if flags[t.signal_id]["blocked_all"]]
        clean_t2 = [t for t in trade_list if not flags[t.signal_id]["blocked_t2"]]
        blk_t2 = [t for t in trade_list if flags[t.signal_id]["blocked_t2"]]
        print(_format_diag_row("Clean path (all 1W, >=1.5R/none)", clean_all, e0_ref))
        print(_format_diag_row("Heading into 1W S/R (<1.5R, all)", blk_all, e0_ref))
        print(_format_diag_row("Clean path (1W T>=2, >=1.5R/none)", clean_t2, e0_ref))
        print(_format_diag_row("Heading into 1W S/R (<1.5R, T>=2)", blk_t2, e0_ref))

        print(f"\n--- 1W Confluence (in of <=0.35*1W_ATR juiste zijde) — {prof_name} ---")
        print(hdr)
        print("-" * len(hdr))
        for label_yes, label_no, key in (
            ("At 1W S/R confluence (touch>=1)", "No 1W S/R nearby (touch>=1)", "conf_t1"),
            ("At 1W S/R confluence (touch>=2)", "No 1W S/R nearby (touch>=2)", "conf_t2"),
            ("At 1W S/R-FLIP (HIGH+LOW)", "No 1W S/R-FLIP nearby", "conf_flip"),
        ):
            yes = [t for t in trade_list if flags[t.signal_id][key]]
            no = [t for t in trade_list if not flags[t.signal_id][key]]
            print(_format_diag_row(label_yes, yes, e0_ref))
            print(_format_diag_row(label_no, no, e0_ref))

    print("*MFE>=1.5R% en InstDeath%(0-1b) gemeten op het onderliggende E0-pad (strikt pre-SL). NetUSD uit per-TF rebased $10k IS.")


# =============================================================================
# Part 3: Entry Quality & 0-1 Bar Instant-Death Autopsy (IS-only, 15m/1h/4h)
# =============================================================================


def print_part3_entry_autopsy(
    *,
    e0_core: list[SimulatedProfileTrade],
    e1_core: list[SimulatedProfileTrade],
    tf_cache: dict[tuple[str, str], EntryTFCache],
) -> None:
    """Print causal signal-bar feature tables & 0-1 bar instant-death autopsy."""
    print("\n" + "=" * 106)
    print(f"DEEL 3 — ENTRY-KWALITEIT & 0-1 BAR INSTANT-DEATH AUTOPSIE (IS-ONLY, 15m/1h/4h, n={len(e0_core)})")
    print("=" * 106)

    e1_map = {t.signal_id: t for t in e1_core}
    e0_ref = {t.signal_id: t for t in e0_core}

    feats: dict[str, dict[str, object]] = {}
    nan_ema200 = 0
    for t in e0_core:
        c = tf_cache[(t.symbol, t.entry_tf)]
        i = t.signal_bar_idx
        atr = float(c.atr_14[i])
        hi = float(c.highs[i])
        lo = float(c.lows[i])
        cl = float(c.closes[i])
        b_up = float(c.band_upper[i])
        b_lo = float(c.band_lower[i])
        ema200 = float(c.ema_200[i])
        bw_atr = float(c.band_width_atr[i])
        rvol = float(c.rvol_20[i])

        rng_atr = (hi - lo) / atr if (np.isfinite(atr) and atr > 0.0) else float("nan")
        ext_px = max(0.0, cl - b_up) if t.direction == "LONG" else max(0.0, b_lo - cl)
        ext_atr = ext_px / atr if (np.isfinite(atr) and atr > 0.0) else float("nan")

        if np.isfinite(ema200):
            ema_ok: bool | None = (cl > ema200) if t.direction == "LONG" else (cl < ema200)
        else:
            ema_ok = None
            nan_ema200 += 1

        feats[t.signal_id] = {
            "candle_range_atr": rng_atr,
            "extension_atr": ext_atr,
            "ema200_aligned": ema_ok,
            "band_width_atr": bw_atr,
            "rvol_20": rvol,
        }

    if nan_ema200 > 0:
        print(f"Info: {nan_ema200} trade(s) hadden ema_200=NaN op signaalbar (warmup <200 bars) en staan apart vermeld.")

    # --- Tabel A: ema200_aligned ---
    print("\n--- Tabel A — ema200_aligned op eigen entry_tf (E0 Baseline + E1 Exp(R)/PF ter vergelijking) ---")
    hdr_a = (
        f"{'Scope':<12} {'ema200':<7} {'Trd':>4} {'Win%':>6} {'MFE>=1.5R%':>10} "
        f"{'InstDeath%':>11} {'E0 ExpR':>8} {'E0 PF':>6} {'E0 NetUSD':>10} "
        f"{'E1 ExpR':>8} {'E1 PF':>6}"
    )
    print(hdr_a)
    print("-" * len(hdr_a))
    for scope_name, tf_sel in (("15m+1h+4h", None), ("15m", "15m"), ("1h", "1h"), ("4h", "4h")):
        scope_trades = e0_core if tf_sel is None else [t for t in e0_core if t.entry_tf == tf_sel]
        for flag_val, flag_lbl in ((True, "True"), (False, "False"), (None, "NaN")):
            sub = [t for t in scope_trades if feats[t.signal_id]["ema200_aligned"] is flag_val]
            if flag_val is None and not sub:
                continue
            n = len(sub)
            if n == 0:
                print(
                    f"{scope_name:<12} {flag_lbl:<7} {0:>4} {'0.0%':>6} {'0.0%':>10} "
                    f"{'0.0%':>11} {'+0.000':>8} {'0.00':>6} {'+0.00':>10} {'+0.000':>8} {'0.00':>6}"
                )
                continue
            wins = sum(1 for t in sub if t.net_pnl_usd > 0.0)
            mfe15 = sum(1 for t in sub if t.mfe_pre_sl_r >= 1.5)
            inst = sum(1 for t in sub if t.is_instant_death)
            e0_exp = float(np.mean([t.r_multiple for t in sub]))
            e0_pf = _profit_factor([t.net_pnl_usd for t in sub])
            e0_net = float(sum(t.net_pnl_usd for t in sub))
            sub_e1 = [e1_map[t.signal_id] for t in sub]
            e1_exp = float(np.mean([t.r_multiple for t in sub_e1]))
            e1_pf = _profit_factor([t.net_pnl_usd for t in sub_e1])
            print(
                f"{scope_name:<12} {flag_lbl:<7} {n:>4} {wins / n * 100:>5.1f}% "
                f"{mfe15 / n * 100:>9.1f}% {inst / n * 100:>10.1f}% {e0_exp:>+8.3f} "
                f"{_fmt_pf(e0_pf):>6} {e0_net:>+10,.2f} {e1_exp:>+8.3f} {_fmt_pf(e1_pf):>6}"
            )

    # --- Tabel B: candle_range_atr & extension_atr buckets ---
    def _rng_bucket(v: float) -> str:
        if v < 1.0:
            return "<1.0"
        if v < 1.5:
            return "1.0-1.5"
        if v <= 2.0:
            return "1.5-2.0"
        return ">2.0"

    def _ext_bucket(v: float) -> str:
        if v < 0.25:
            return "<0.25"
        if v < 0.50:
            return "0.25-0.50"
        if v < 0.75:
            return "0.50-0.75"
        return ">=0.75"

    def _emit_bucket_table(
        title: str,
        feat_key: str,
        bucket_fn: object,
        order: tuple[str, ...],
    ) -> None:
        print(f"\n--- {title} ---")
        hdr_b = (
            f"{'Scope':<11} {'Bucket':<10} {'Trd':>4} {'InstDeath%':>11} {'MFE>=1.5R%':>11} "
            f"{'E0 ExpR':>8} {'E0 PF':>6} {'E1 ExpR':>8} {'E1 PF':>6}"
        )
        print(hdr_b)
        print("-" * len(hdr_b))
        for scope_name, tf_sel in (("15m+1h+4h", None), ("1h", "1h"), ("4h", "4h")):
            scope_trades = e0_core if tf_sel is None else [t for t in e0_core if t.entry_tf == tf_sel]
            for bname in order:
                sub = [
                    t
                    for t in scope_trades
                    if np.isfinite(float(feats[t.signal_id][feat_key]))  # type: ignore[arg-type]
                    and bucket_fn(float(feats[t.signal_id][feat_key])) == bname  # type: ignore[operator,arg-type]
                ]
                n = len(sub)
                if n == 0:
                    print(
                        f"{scope_name:<11} {bname:<10} {0:>4} {'-':>11} {'-':>11} "
                        f"{'-':>8} {'-':>6} {'-':>8} {'-':>6}"
                    )
                    continue
                inst = sum(1 for t in sub if e0_ref[t.signal_id].is_instant_death)
                mfe15 = sum(1 for t in sub if e0_ref[t.signal_id].mfe_pre_sl_r >= 1.5)
                e0_exp = float(np.mean([t.r_multiple for t in sub]))
                e0_pf = _profit_factor([t.net_pnl_usd for t in sub])
                sub_e1 = [e1_map[t.signal_id] for t in sub]
                e1_exp = float(np.mean([t.r_multiple for t in sub_e1]))
                e1_pf = _profit_factor([t.net_pnl_usd for t in sub_e1])
                print(
                    f"{scope_name:<11} {bname:<10} {n:>4} {inst / n * 100:>10.1f}% "
                    f"{mfe15 / n * 100:>10.1f}% {e0_exp:>+8.3f} {_fmt_pf(e0_pf):>6} "
                    f"{e1_exp:>+8.3f} {_fmt_pf(e1_pf):>6}"
                )

    _emit_bucket_table(
        "Tabel B1 — candle_range_atr = (high[i] - low[i]) / atr_14[i]",
        "candle_range_atr",
        _rng_bucket,
        ("<1.0", "1.0-1.5", "1.5-2.0", ">2.0"),
    )
    _emit_bucket_table(
        "Tabel B2 — extension_atr = dist(close[i], band_edge) / atr_14[i]",
        "extension_atr",
        _ext_bucket,
        ("<0.25", "0.25-0.50", "0.50-0.75", ">=0.75"),
    )

    # --- Compact feature-median summary (incl. band_width_atr & rvol_20) ---
    print("\n--- Tabel C — Mediaan signaalbar-kenmerken: InstantDeath (0-1b SL) vs Slow SL (>=2b) vs Winner (E0) ---")
    hdr_c = (
        f"{'Scope':<11} {'Outcome':<15} {'Trd':>4} {'RngATR':>7} {'ExtATR':>7} "
        f"{'BW_ATR':>7} {'RVOL20':>7} {'EMA200%':>8}"
    )
    print(hdr_c)
    print("-" * len(hdr_c))
    for scope_name, tf_sel in (("15m+1h+4h", None), ("1h", "1h"), ("4h", "4h")):
        scope_trades = e0_core if tf_sel is None else [t for t in e0_core if t.entry_tf == tf_sel]
        groups = (
            ("InstDeath 0-1b", [t for t in scope_trades if t.is_instant_death]),
            ("Slow SL >=2b", [t for t in scope_trades if t.exit_reason == "SL" and not t.is_instant_death]),
            ("Winner (TP1+)", [t for t in scope_trades if t.net_pnl_usd > 0.0]),
        )
        for glabel, sub in groups:
            n = len(sub)
            if n == 0:
                continue

            def _med(k: str, _sub: list[SimulatedProfileTrade] = sub) -> float:
                vals = [
                    float(feats[t.signal_id][k])  # type: ignore[arg-type]
                    for t in _sub
                    if np.isfinite(float(feats[t.signal_id][k]))  # type: ignore[arg-type]
                ]
                return float(np.median(vals)) if vals else float("nan")

            ema_known = [
                bool(feats[t.signal_id]["ema200_aligned"])
                for t in sub
                if feats[t.signal_id]["ema200_aligned"] is not None
            ]
            ema_pct = (sum(ema_known) / len(ema_known) * 100.0) if ema_known else float("nan")
            print(
                f"{scope_name:<11} {glabel:<15} {n:>4} {_med('candle_range_atr'):>7.2f} "
                f"{_med('extension_atr'):>7.2f} {_med('band_width_atr'):>7.2f} "
                f"{_med('rvol_20'):>7.2f} {ema_pct:>7.1f}%"
            )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only In-Sample (70%) exit ablation, 1W S/R, and entry autopsy."
    )
    parser.add_argument(
        "--config",
        type=str,
        default="config/settings.yaml",
        help="Path to YAML settings file (default: config/settings.yaml).",
    )
    parser.add_argument(
        "--trades-csv",
        type=str,
        default="data/reports/phase3_backtest/trades_closed_candle.csv",
        help="Path to Variant A closed_candle trade-log CSV.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    csv_path = Path(args.trades_csv)
    if not csv_path.exists():
        print(f"ERROR: Trade CSV not found: {csv_path}. Run scripts/run_backtest.py first.")
        return 1

    raw_df = pd.read_csv(csv_path)
    if raw_df.empty:
        print("ERROR: Trade CSV is empty.")
        return 1
    if "variant" in raw_df.columns and not (raw_df["variant"] == "closed_candle").all():
        print("ERROR: Expected only Variant A ('closed_candle') rows.")
        return 1

    raw_df["entry_time_utc"] = pd.to_datetime(raw_df["entry_time_utc"], utc=True)
    raw_df["exit_time_utc"] = pd.to_datetime(raw_df["exit_time_utc"], utc=True)

    symbols = sorted(raw_df["symbol"].unique().tolist())
    timeframes = [tf for tf in TF_ORDER if tf in set(raw_df["entry_tf"].unique())]
    split_by_tf, tf_cache, weekly_cache, bt_cfg, risk_cfg = load_caches(
        args.config, symbols, timeframes
    )

    # Strictly keep ONLY 70% In-Sample rows; discard 30% OOS untouched.
    is_mask = pd.Series(
        [
            ts <= split_by_tf[str(tf)]
            for ts, tf in zip(raw_df["entry_time_utc"], raw_df["entry_tf"], strict=True)
        ],
        index=raw_df.index,
    )
    oos_excluded = int((~is_mask).sum())
    is_raw = raw_df.loc[is_mask].copy().reset_index(drop=True)

    # Zero OOS entry leak assertion.
    for _, row in is_raw.iterrows():
        cutoff = split_by_tf[str(row["entry_tf"])]
        assert row["entry_time_utc"] <= cutoff, f"OOS entry leak: {row['signal_id']}"

    print("=== Phase 3 In-Sample (70%) Controlled Experiment & Autopsy — Variant A (closed_candle) ===")
    print(
        f"Source CSV : {csv_path} | total={len(raw_df)}, IS={len(is_raw)}, "
        f"OOS excluded/untouched={oos_excluded}"
    )
    print(
        "IS cutoffs : "
        + " | ".join(
            f"{tf}<={split_by_tf[tf].strftime('%Y-%m-%d %H:%M UTC')}"
            f" (n={int((is_raw['entry_tf'] == tf).sum())})"
            for tf in timeframes
        )
    )

    # Verify E0 parity against source CSV exit reasons & R-multiples before reporting.
    results: dict[ExitProfile, tuple[list[SimulatedProfileTrade], dict[str, float], int, int]] = {}
    for prof in ("E0", "E1", "E2", "E3"):
        p_typed: ExitProfile = prof  # type: ignore[assignment]
        results[p_typed] = run_profile_per_tf_rebased(
            is_raw=is_raw,
            tf_cache=tf_cache,
            profile=p_typed,
            bt_cfg=bt_cfg,
            risk_cfg=risk_cfg,
        )

    e0_by_id = {t.signal_id: t for t in results["E0"][0]}
    max_r_diff = 0.0
    for _, row in is_raw.iterrows():
        t0 = e0_by_id[str(row["signal_id"])]
        assert t0.exit_reason == str(row["exit_reason"]), (
            f"E0 parity exit_reason mismatch on {t0.signal_id}: {t0.exit_reason} vs {row['exit_reason']}"
        )
        max_r_diff = max(max_r_diff, abs(t0.r_multiple - float(row["r_multiple"])))
    assert max_r_diff < 1e-8, f"E0 parity r_multiple mismatch: {max_r_diff}"
    print(f"Parity chk : E0 matches baseline CSV on all {len(is_raw)} IS trades (max |dR|={max_r_diff:.2e}).")

    # Quick synthetic causality sanity check on Weekly S/R builder (no future bar mutation effect).
    sample_sym = symbols[0]
    sample_wc = weekly_cache[sample_sym]
    if len(sample_wc.pivots) >= 5:
        mid_ns = sample_wc.pivots[len(sample_wc.pivots) // 2].confirmed_time_ns
        z_a, atr_a = get_causal_weekly_sr_zones(sample_wc, mid_ns)
        # Verify mutating/dropping all pivots strictly after mid_ns leaves zones identical.
        truncated_wc = WeeklyCache(
            close_ns=sample_wc.close_ns,
            atr_14=sample_wc.atr_14,
            pivots=[p for p in sample_wc.pivots if p.confirmed_time_ns <= mid_ns],
            skipped_warmup_pivots=sample_wc.skipped_warmup_pivots,
        )
        z_b, atr_b = get_causal_weekly_sr_zones(truncated_wc, mid_ns)
        assert z_a == z_b and (
            (np.isnan(atr_a) and np.isnan(atr_b)) or atr_a == atr_b
        ), "Weekly S/R builder causality self-check failed!"

    print_part1_ablation(results)

    e0_core = [t for t in results["E0"][0] if t.entry_tf in CORE_TFS]
    e1_core = [t for t in results["E1"][0] if t.entry_tf in CORE_TFS]
    print_part2_weekly_sr(
        e0_core=e0_core,
        e1_core=e1_core,
        weekly_cache=weekly_cache,
        split_by_tf=split_by_tf,
    )
    print_part3_entry_autopsy(
        e0_core=e0_core,
        e1_core=e1_core,
        tf_cache=tf_cache,
    )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

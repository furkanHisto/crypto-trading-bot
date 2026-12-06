"""Deterministic Phase 2 Strategy Engine: Setups A/B/C, 5 Hard Vetos, Hygiene & Cooldown."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import pandas as pd

from src.config import RiskConfig, StrategyConfig, timeframe_to_ms
from src.risk.calculator import calculate_trade_risk
from src.strategy.schemas import (
    Direction,
    SetupTier,
    SetupType,
    SignalState,
    TradeSignal,
    format_signal_id,
)
from src.structure.features import compute_timeframe_features
from src.structure.mtf import build_mtf_frame, compute_htf_confluence_score, ensure_close_time_utc
from src.structure.swings import (
    SRZone,
    SwingPivot,
    detect_causal_swings,
    filter_unbroken_pivots,
    get_active_sr_zones,
)

_COUNTERTREND_LOCK_HTF: dict[str, str] = {
    "5m": "1h",
    "15m": "4h",
    "1h": "1d",
    "4h": "1d",
}

_NEXT_HTF_BAND: dict[str, str] = {
    "5m": "1h",
    "15m": "1h",
    "1h": "4h",
    "4h": "1d",
}


@dataclass
class _SetupATracker:
    direction: Direction
    touch1_idx: int
    touch1_extreme: float
    bounced: bool = False


@dataclass
class _SetupBTracker:
    direction: Direction
    break_idx: int
    retest_seen: bool = False
    retest_idx: int = -1
    retest_bar_extreme: float = 0.0
    retest_swing_extreme: float = 0.0


@dataclass
class _ActiveConfirmedPosition:
    signal: TradeSignal
    opened_idx: int


def _wick_ratio(
    direction: Direction,
    open_px: float,
    high_px: float,
    low_px: float,
    close_px: float,
) -> float:
    candle_range = high_px - low_px
    if candle_range <= 0.0:
        return 0.0
    wick = (min(open_px, close_px) - low_px) if direction is Direction.LONG else (high_px - max(open_px, close_px))
    return max(0.0, wick / candle_range)


def _passes_confirmation_candle_quality(
    direction: Direction,
    open_px: float,
    high_px: float,
    low_px: float,
    close_px: float,
    counter_color_wick_min: float,
) -> bool:
    """Enforce universal confirmation candle quality across Setups A, B, and C.

    - LONG: bullish close (``close > open``) OR ``lower_wick / range >= counter_color_wick_min``.
    - SHORT: bearish close (``close < open``) OR ``upper_wick / range >= counter_color_wick_min``.
    """
    if direction is Direction.LONG and close_px > open_px:
        return True
    if direction is Direction.SHORT and close_px < open_px:
        return True
    candle_range = high_px - low_px
    if candle_range <= 0.0:
        return False
    return _wick_ratio(direction, open_px, high_px, low_px, close_px) >= counter_color_wick_min


def _is_engulfing(
    direction: Direction,
    open_px: float,
    close_px: float,
    prev_open: float,
    prev_close: float,
) -> bool:
    curr_body = abs(close_px - open_px)
    prev_body = abs(prev_close - prev_open)
    if curr_body <= prev_body or curr_body <= 0.0:
        return False
    if direction is Direction.LONG:
        return (
            close_px > open_px
            and open_px <= max(prev_open, prev_close)
            and close_px >= max(prev_open, prev_close)
        )
    return (
        close_px < open_px
        and open_px >= min(prev_open, prev_close)
        and close_px <= min(prev_open, prev_close)
    )


def _has_vshape_whipsaw(
    df: pd.DataFrame,
    idx: int,
    direction: Direction,
    lookback: int,
) -> bool:
    """True if any of the prior ``lookback`` bars closed strictly through opposite band edge."""
    start = max(0, idx - lookback)
    for j in range(start, idx):
        c = df["close"].iloc[j]
        lo = df["band_lower"].iloc[j]
        up = df["band_upper"].iloc[j]
        if pd.isna(c) or pd.isna(lo) or pd.isna(up):
            continue
        if direction is Direction.LONG and float(c) < float(lo):
            return True
        if direction is Direction.SHORT and float(c) > float(up):
            return True
    return False


def _append_zone_obstacles(
    dest: list[tuple[str, float]],
    zones: list[SRZone],
    label: str,
    direction: Direction,
    entry_price: float,
) -> None:
    for z in zones:
        if direction is Direction.LONG and z.price_low > entry_price:
            dest.append((label, z.price_low))
        elif direction is Direction.SHORT and z.price_high < entry_price:
            dest.append((label, z.price_high))


def _append_opposing_htf_band(
    dest: list[tuple[str, float]],
    row: pd.Series,
    htf_tf: str,
    direction: Direction,
    entry_price: float,
) -> None:
    lo_val = row.get(f"htf_{htf_tf}_band_lower")
    up_val = row.get(f"htf_{htf_tf}_band_upper")
    if (
        direction is Direction.LONG
        and lo_val is not None
        and not pd.isna(lo_val)
        and float(lo_val) > entry_price
    ):
        dest.append((f"htf_{htf_tf}_band_lower", float(lo_val)))
    elif (
        direction is Direction.SHORT
        and up_val is not None
        and not pd.isna(up_val)
        and float(up_val) < entry_price
    ):
        dest.append((f"htf_{htf_tf}_band_upper", float(up_val)))


def _collect_causal_obstacles(
    *,
    direction: Direction,
    entry_tf: str,
    entry_price: float,
    row: pd.Series,
    as_of_time: datetime,
    aligned_entry_df: pd.DataFrame,
    htf_frames_with_close: dict[str, pd.DataFrame],
    entry_swings: list[SwingPivot],
    sr_pivots_by_tf: dict[str, list[SwingPivot]],
    strategy_config: StrategyConfig,
) -> tuple[list[tuple[str, float]], list[tuple[str, float]], dict[str, list[SRZone]]]:
    """Collect strictly causal active TP1 obstacles and TP2 targets per entry_tf rules."""
    entry_ms = timeframe_to_ms(entry_tf)
    tp1_obstacles: list[tuple[str, float]] = []
    tp2_targets: list[tuple[str, float]] = []

    # 1. Unbroken causal swings on entry_tf
    target_kind = "HIGH" if direction is Direction.LONG else "LOW"
    unbroken_entry_swings = filter_unbroken_pivots(entry_swings, aligned_entry_df, as_of_time)
    for p in unbroken_entry_swings:
        if p.kind == target_kind:
            if direction is Direction.LONG and p.price > entry_price:
                tp1_obstacles.append((f"{entry_tf}_swing_high", p.price))
            elif direction is Direction.SHORT and p.price < entry_price:
                tp1_obstacles.append((f"{entry_tf}_swing_low", p.price))

    # 2. Active causal S/R zones (1h, 4h, 1d) with recency + breach-decay hygiene
    zones_by_tf: dict[str, list[SRZone]] = {}
    for tf, pivots in sr_pivots_by_tf.items():
        atr_val = row.get("atr_14") if tf == entry_tf else row.get(f"htf_{tf}_atr_14")
        if atr_val is None or pd.isna(atr_val) or float(atr_val) <= 0.0:
            zones_by_tf[tf] = []
            continue
        tf_df = aligned_entry_df if tf == entry_tf else htf_frames_with_close.get(tf, pd.DataFrame())
        zones_by_tf[tf] = get_active_sr_zones(
            pivots=pivots,
            df_with_close_time=tf_df,
            atr_value=float(atr_val),
            as_of_time_utc=as_of_time,
            timeframe=tf,
            tolerance_atr=strategy_config.sr_cluster_atr_tolerance,
            max_age_bars=strategy_config.sr_max_age_bars.get(tf),
            max_zone_breaches=strategy_config.sr_max_zone_breaches,
        )

    zones_1h = zones_by_tf.get("1h", [])
    zones_4h = zones_by_tf.get("4h", [])
    zones_1d = zones_by_tf.get("1d", [])

    # 3. Map TP1 obstacles & TP2 targets strictly per entry_tf group
    if entry_ms <= timeframe_to_ms("15m"):
        # 5m / 15m:
        #   TP1 = entry_tf swings + htf_1h_band + active 1h_sr_zone + active 4h_sr_zone
        #   TP2 = htf_4h_band + active 4h_sr_zone + active 1d_sr_zone
        _append_opposing_htf_band(tp1_obstacles, row, "1h", direction, entry_price)
        _append_zone_obstacles(tp1_obstacles, zones_1h, "1h_sr_zone", direction, entry_price)
        _append_zone_obstacles(tp1_obstacles, zones_4h, "4h_sr_zone", direction, entry_price)

        _append_opposing_htf_band(tp2_targets, row, "4h", direction, entry_price)
        _append_zone_obstacles(tp2_targets, zones_4h, "4h_sr_zone", direction, entry_price)
        _append_zone_obstacles(tp2_targets, zones_1d, "1d_sr_zone", direction, entry_price)
    else:
        # 1h / 4h:
        #   TP1 = entry_tf swings + next HTF band + active 1h_sr_zone (only for 1h)
        #         + active 4h_sr_zone + active 1d_sr_zone
        #   TP2 = next HTF band + active 4h_sr_zone + active 1d_sr_zone
        next_htf = _NEXT_HTF_BAND.get(entry_tf)
        if next_htf is not None:
            _append_opposing_htf_band(tp1_obstacles, row, next_htf, direction, entry_price)
            _append_opposing_htf_band(tp2_targets, row, next_htf, direction, entry_price)

        if entry_tf == "1h":
            _append_zone_obstacles(tp1_obstacles, zones_1h, "1h_sr_zone", direction, entry_price)
        _append_zone_obstacles(tp1_obstacles, zones_4h, "4h_sr_zone", direction, entry_price)
        _append_zone_obstacles(tp1_obstacles, zones_1d, "1d_sr_zone", direction, entry_price)

        _append_zone_obstacles(tp2_targets, zones_4h, "4h_sr_zone", direction, entry_price)
        _append_zone_obstacles(tp2_targets, zones_1d, "1d_sr_zone", direction, entry_price)

    return tp1_obstacles, tp2_targets, zones_by_tf


def _check_strategy_vetos(
    *,
    setup_type: SetupType,
    direction: Direction,
    entry_tf: str,
    entry_price: float,
    band_lower: float,
    band_upper: float,
    band_width_atr: float | None,
    atr_14: float,
    sl_distance: float,
    is_choppy: bool,
    row: pd.Series,
    strategy_config: StrategyConfig,
) -> list[str]:
    """Evaluate chop, band pinch (Setup A), Veto #1 (HTF Band Trap), #3 (Anti-Chasing), #4 (Countertrend Lock)."""
    vetos: list[str] = []
    entry_ms = timeframe_to_ms(entry_tf)

    # Chop / cleanliness gate
    if is_choppy:
        vetos.append(f"CHOPPY_REGIME: {entry_tf} timeframe is choppy")

    # Band Pinch filter on Setup A (A_SINGLE & A_DOUBLE)
    if (
        setup_type in (SetupType.A_SINGLE, SetupType.A_DOUBLE)
        and band_width_atr is not None
        and band_width_atr < strategy_config.min_band_width_atr_setup_a
    ):
        vetos.append(
            f"BAND_PINCH: band_width_atr={band_width_atr:.3f} < "
            f"{strategy_config.min_band_width_atr_setup_a:.2f}"
        )

    # Veto #1: HTF Band Ceiling / Floor Trap (for LTF 5m / 15m entries)
    if entry_ms <= timeframe_to_ms("15m") and sl_distance > 0.0:
        min_room = strategy_config.htf_band_trap_sl_multiple * sl_distance
        for htf_tf in ("1h", "4h"):
            lo_val = row.get(f"htf_{htf_tf}_band_lower")
            up_val = row.get(f"htf_{htf_tf}_band_upper")
            state_val = row.get(f"htf_{htf_tf}_band_state")
            if lo_val is None or up_val is None or pd.isna(lo_val) or pd.isna(up_val):
                continue
            htf_lo = float(lo_val)
            htf_up = float(up_val)
            htf_state = int(state_val) if (state_val is not None and not pd.isna(state_val)) else 0

            if direction is Direction.LONG:
                if htf_lo > entry_price:
                    room = htf_lo - entry_price
                    if room < min_room:
                        vetos.append(
                            f"HTF_BAND_TRAP: {htf_tf}_band_lower={htf_lo:.2f} overhead "
                            f"(room={room:.2f} < {min_room:.2f})"
                        )
                elif htf_lo <= entry_price <= htf_up and htf_state == -1:
                    vetos.append(
                        f"HTF_BAND_TRAP: entry inside bearish {htf_tf} band [{htf_lo:.2f}, {htf_up:.2f}]"
                    )
            else:
                if htf_up < entry_price:
                    room = entry_price - htf_up
                    if room < min_room:
                        vetos.append(
                            f"HTF_BAND_TRAP: {htf_tf}_band_upper={htf_up:.2f} below "
                            f"(room={room:.2f} < {min_room:.2f})"
                        )
                elif htf_lo <= entry_price <= htf_up and htf_state == 1:
                    vetos.append(
                        f"HTF_BAND_TRAP: entry inside bullish {htf_tf} band [{htf_lo:.2f}, {htf_up:.2f}]"
                    )

    # Veto #3: Anti-Chasing / Overextension
    if atr_14 > 0.0:
        ext = max(0.0, entry_price - band_upper) if direction is Direction.LONG else max(0.0, band_lower - entry_price)
        max_ext = strategy_config.anti_chase_max_atr * atr_14
        if ext > max_ext:
            vetos.append(
                f"ANTI_CHASING: extension={ext / atr_14:.2f}*ATR > {strategy_config.anti_chase_max_atr:.2f}*ATR"
            )

    # Veto #4: Full Countertrend Lock Ladder (5m -> 1h, 15m -> 4h, 1h/4h -> 1d)
    if not strategy_config.allow_countertrend:
        lock_htf = _COUNTERTREND_LOCK_HTF.get(entry_tf)
        if lock_htf is not None:
            htf_state = row.get(f"htf_{lock_htf}_band_state")
            htf_choppy = row.get(f"htf_{lock_htf}_is_choppy")
            if (
                htf_state is not None
                and not pd.isna(htf_state)
                and int(htf_state) == -direction.sign
            ):
                is_htf_choppy = (
                    bool(htf_choppy)
                    if (htf_choppy is not None and not pd.isna(htf_choppy))
                    else False
                )
                if not is_htf_choppy:
                    vetos.append(
                        f"COUNTERTREND_LOCK: {entry_tf} {direction.value} opposes clean "
                        f"{lock_htf} band_state={int(htf_state)}"
                    )

    return vetos


def _check_setup_c_15m_gate(row: pd.Series, strategy_config: StrategyConfig) -> Direction | None:
    """Check strict Setup C activation gate on the causally aligned latest closed 15m bar."""
    c_15m = row.get("htf_15m_close")
    up_15m = row.get("htf_15m_band_upper")
    lo_15m = row.get("htf_15m_band_lower")
    atr_15m = row.get("htf_15m_atr_14")
    if (
        c_15m is None
        or up_15m is None
        or lo_15m is None
        or atr_15m is None
        or pd.isna(c_15m)
        or pd.isna(up_15m)
        or pd.isna(lo_15m)
        or pd.isna(atr_15m)
        or float(atr_15m) <= 0.0
    ):
        return None

    threshold = strategy_config.setup_c_15m_extension_atr * float(atr_15m)
    if float(c_15m) > float(up_15m) and (float(c_15m) - float(up_15m)) > threshold:
        return Direction.LONG
    if float(c_15m) < float(lo_15m) and (float(lo_15m) - float(c_15m)) > threshold:
        return Direction.SHORT
    return None


class StrategyEngine:
    """Deterministic Phase 2 Strategy Engine (Setups A/B/C + 5 Hard Vetos + Hygiene & Cooldown)."""

    def __init__(
        self,
        strategy_config: StrategyConfig | None = None,
        risk_config: RiskConfig | None = None,
    ) -> None:
        self.strategy_config = strategy_config or StrategyConfig()
        self.risk_config = risk_config or RiskConfig()

    def evaluate_closed_bars(
        self,
        *,
        symbol: str,
        entry_tf: str,
        entry_df: pd.DataFrame,
        htf_dfs: dict[str, pd.DataFrame] | None = None,
        equity_usd: float | None = None,
        include_potential: bool = False,
        include_vetoed: bool = False,
        include_invalidations: bool = False,
    ) -> list[TradeSignal]:
        """Evaluate strictly closed candles causally and emit typed ``TradeSignal`` records."""
        tf_norm = entry_tf.strip().lower()
        if entry_df.empty:
            return []

        if "is_closed" in entry_df.columns and (~entry_df["is_closed"].astype(bool)).any():
            raise ValueError(
                "Closed-candle invariant violated: evaluate_closed_bars() accepts only closed candles."
            )

        # 1. Compute causal features on entry TF and all supplied HTFs.
        entry_feat = compute_timeframe_features(entry_df, config=self.strategy_config)
        htf_feat_map: dict[str, pd.DataFrame] = {}
        htf_frames_with_close: dict[str, pd.DataFrame] = {}
        sr_pivots_by_tf: dict[str, list[SwingPivot]] = {}

        for tf_key, raw_htf in (htf_dfs or {}).items():
            htf_norm = tf_key.strip().lower()
            if raw_htf.empty:
                continue
            htf_feat = compute_timeframe_features(raw_htf, config=self.strategy_config)
            htf_feat_map[htf_norm] = htf_feat
            htf_frames_with_close[htf_norm] = ensure_close_time_utc(htf_feat, htf_norm)
            if htf_norm in self.strategy_config.sr_timeframes:
                sr_pivots_by_tf[htf_norm] = detect_causal_swings(
                    htf_feat,
                    timeframe=htf_norm,
                    left=self.strategy_config.pivot_left,
                    right=self.strategy_config.pivot_right,
                )

        # 2. Align all strictly higher timeframes onto entry_tf by explicit close_time_utc.
        aligned = build_mtf_frame(entry_feat, ltf_timeframe=tf_norm, htf_frames=htf_feat_map)

        # 3. Detect strictly causal swings on entry_tf (and register if entry_tf is an S/R TF).
        entry_swings = detect_causal_swings(
            aligned,
            timeframe=tf_norm,
            left=self.strategy_config.pivot_left,
            right=self.strategy_config.pivot_right,
        )
        if tf_norm in self.strategy_config.sr_timeframes and tf_norm not in sr_pivots_by_tf:
            sr_pivots_by_tf[tf_norm] = entry_swings

        signals: list[TradeSignal] = []
        setup_a_tracker: _SetupATracker | None = None
        setup_b_tracker: _SetupBTracker | None = None
        active_confirmed: _ActiveConfirmedPosition | None = None
        last_confirmed_idx_by_dir: dict[Direction, int] = {}
        last_full_side = 0  # +1 above band_upper, -1 below band_lower

        counter_wick_min = self.strategy_config.counter_color_wick_ratio_min

        n = len(aligned)
        for i in range(n):
            row = aligned.iloc[i]
            close_px = float(row["close"])
            open_px = float(row["open"])
            high_px = float(row["high"])
            low_px = float(row["low"])
            band_upper = row["band_upper"]
            band_lower = row["band_lower"]
            atr_14 = row["atr_14"]
            band_state_raw = row["band_state"]

            if (
                pd.isna(band_upper)
                or pd.isna(band_lower)
                or pd.isna(atr_14)
                or float(atr_14) <= 0.0
                or pd.isna(band_state_raw)
                or (
                    self.strategy_config.require_ema200_warmup
                    and pd.isna(row.get("ema_200"))
                )
            ):
                continue

            up = float(band_upper)
            lo = float(band_lower)
            atr = float(atr_14)
            b_state = int(band_state_raw)
            rvol = float(row["rvol_20"]) if not pd.isna(row["rvol_20"]) else 0.0
            wide_band = bool(row["wide_band_caution"])
            is_choppy = bool(row["is_choppy"])
            bar_close_time = pd.Timestamp(row["close_time_utc"]).to_pydatetime()

            # Check band-breach invalidation on any active confirmed position.
            if active_confirmed is not None:
                pos_dir = active_confirmed.signal.direction
                breached = (pos_dir is Direction.LONG and close_px < lo) or (
                    pos_dir is Direction.SHORT and close_px > up
                )
                if breached:
                    if include_invalidations:
                        inv_sig = active_confirmed.signal.model_copy(
                            update={
                                "timestamp_utc": bar_close_time,
                                "state": SignalState.INVALIDATED,
                                "metadata": {
                                    **active_confirmed.signal.metadata,
                                    "invalidation_reason": "BAND_BREACH_CLOSE",
                                    "invalidation_close": close_px,
                                },
                            }
                        )
                        signals.append(inv_sig)
                    active_confirmed = None

            candidate: tuple[SetupType, SetupTier, Direction, float] | None = None

            # =====================================================================
            # SETUP C: Conditional 5m Impulsive Move Fallback
            # =====================================================================
            if tf_norm == "5m":
                impulse_dir = _check_setup_c_15m_gate(row, self.strategy_config)
                if (
                    impulse_dir is Direction.LONG
                    and low_px <= up
                    and close_px > up
                    and _passes_confirmation_candle_quality(
                        Direction.LONG, open_px, high_px, low_px, close_px, counter_wick_min
                    )
                ):
                    candidate = (
                        SetupType.C_5M_FALLBACK,
                        SetupTier.SEMI_RISKY,
                        Direction.LONG,
                        low_px,
                    )
                elif (
                    impulse_dir is Direction.SHORT
                    and high_px >= lo
                    and close_px < lo
                    and _passes_confirmation_candle_quality(
                        Direction.SHORT, open_px, high_px, low_px, close_px, counter_wick_min
                    )
                ):
                    candidate = (
                        SetupType.C_5M_FALLBACK,
                        SetupTier.SEMI_RISKY,
                        Direction.SHORT,
                        high_px,
                    )

            # =====================================================================
            # SETUPS A & B: Evaluated on 15m / 1h / 4h (or configured entry TFs)
            # =====================================================================
            else:
                prev_open = float(aligned["open"].iloc[i - 1]) if i > 0 else open_px
                prev_close = float(aligned["close"].iloc[i - 1]) if i > 0 else close_px

                # --- Setup B Tracker update (Step 2 Retest + Step 3 Confirmation) ---
                if setup_b_tracker is not None:
                    bars_since_break = i - setup_b_tracker.break_idx
                    b_dir = setup_b_tracker.direction
                    reclaimed_opposite = (b_dir is Direction.LONG and close_px < lo) or (
                        b_dir is Direction.SHORT and close_px > up
                    )
                    if bars_since_break > self.strategy_config.setup_b_retest_max_bars or reclaimed_opposite:
                        setup_b_tracker = None
                    elif bars_since_break >= self.strategy_config.setup_b_retest_min_bars:
                        touched_broken = (
                            (b_dir is Direction.LONG and low_px <= up and close_px >= lo)
                            or (b_dir is Direction.SHORT and high_px >= lo and close_px <= up)
                        )
                        if touched_broken:
                            if not setup_b_tracker.retest_seen:
                                setup_b_tracker.retest_seen = True
                                setup_b_tracker.retest_idx = i
                                setup_b_tracker.retest_bar_extreme = high_px if b_dir is Direction.LONG else low_px
                                setup_b_tracker.retest_swing_extreme = low_px if b_dir is Direction.LONG else high_px
                            else:
                                if b_dir is Direction.LONG:
                                    setup_b_tracker.retest_swing_extreme = min(
                                        setup_b_tracker.retest_swing_extreme, low_px
                                    )
                                else:
                                    setup_b_tracker.retest_swing_extreme = max(
                                        setup_b_tracker.retest_swing_extreme, high_px
                                    )

                        if setup_b_tracker.retest_seen:
                            outside_dir = (b_dir is Direction.LONG and close_px > up) or (
                                b_dir is Direction.SHORT and close_px < lo
                            )
                            broke_retest_extreme = i > setup_b_tracker.retest_idx and (
                                (b_dir is Direction.LONG and close_px > setup_b_tracker.retest_bar_extreme)
                                or (b_dir is Direction.SHORT and close_px < setup_b_tracker.retest_bar_extreme)
                            )
                            wick_r = _wick_ratio(b_dir, open_px, high_px, low_px, close_px)
                            rvol_rejection = rvol >= self.strategy_config.setup_b_rvol_min and (
                                wick_r >= self.strategy_config.setup_a_wick_ratio_min
                                or (b_dir is Direction.LONG and close_px > open_px)
                                or (b_dir is Direction.SHORT and close_px < open_px)
                            )
                            candle_ok = _passes_confirmation_candle_quality(
                                b_dir, open_px, high_px, low_px, close_px, counter_wick_min
                            )
                            if outside_dir and candle_ok and (broke_retest_extreme or rvol_rejection):
                                candidate = (
                                    SetupType.B_BREAK_RETEST,
                                    SetupTier.STANDARD,
                                    b_dir,
                                    setup_b_tracker.retest_swing_extreme,
                                )
                                setup_b_tracker = None

                # --- Setup B Step 1 Break detection (NO ENTRY on Step 1!) ---
                bullish_break = close_px > up and last_full_side == -1
                bearish_break = close_px < lo and last_full_side == 1
                if bullish_break or bearish_break:
                    brk_dir = Direction.LONG if bullish_break else Direction.SHORT
                    setup_b_tracker = _SetupBTracker(direction=brk_dir, break_idx=i)
                    setup_a_tracker = None
                    if include_potential:
                        pot_sig = self._build_signal(
                            symbol=symbol,
                            entry_tf=tf_norm,
                            bar_close_time=bar_close_time,
                            setup_type=SetupType.B_BREAK_RETEST,
                            tier=SetupTier.STANDARD,
                            direction=brk_dir,
                            state=SignalState.POTENTIAL,
                            entry_price=close_px,
                            band_lower=lo,
                            band_upper=up,
                            atr_14=atr,
                            retest_swing_extreme=low_px if brk_dir is Direction.LONG else high_px,
                            wide_band_caution=wide_band,
                            is_choppy=is_choppy,
                            row=row,
                            aligned_entry_df=aligned,
                            htf_frames_with_close=htf_frames_with_close,
                            entry_swings=entry_swings,
                            sr_pivots_by_tf=sr_pivots_by_tf,
                            equity_usd=equity_usd,
                            apply_vetos=False,
                        )
                        signals.append(pot_sig)

                # --- Setup A: Trend Pullback & Single/Double Retest ---
                # Never enter on a Step 1 full-band break bar.
                if candidate is None and not (bullish_break or bearish_break) and b_state in (1, -1):
                    a_dir = Direction.LONG if b_state == 1 else Direction.SHORT
                    whipsaw = _has_vshape_whipsaw(
                        aligned, i, a_dir, self.strategy_config.setup_a_whipsaw_lookback
                    )

                    # Update / expire existing Touch #1 tracker
                    if setup_a_tracker is not None:
                        bars_since_t1 = i - setup_a_tracker.touch1_idx
                        breached_opp = (
                            setup_a_tracker.direction is Direction.LONG and close_px < lo
                        ) or (setup_a_tracker.direction is Direction.SHORT and close_px > up)
                        if (
                            setup_a_tracker.direction is not a_dir
                            or bars_since_t1 > self.strategy_config.setup_a_double_max_bars
                            or breached_opp
                        ):
                            setup_a_tracker = None
                        elif not setup_a_tracker.bounced:
                            bounce_dist = (
                                (high_px - up) if a_dir is Direction.LONG else (lo - low_px)
                            )
                            if bounce_dist >= self.strategy_config.setup_a_double_bounce_atr * atr:
                                setup_a_tracker.bounced = True

                    touched_band_without_breach = (
                        (a_dir is Direction.LONG and low_px <= up and close_px >= lo)
                        or (a_dir is Direction.SHORT and high_px >= lo and close_px <= up)
                    )
                    touched_and_closed_out = (
                        (a_dir is Direction.LONG and low_px <= up and close_px > up)
                        or (a_dir is Direction.SHORT and high_px >= lo and close_px < lo)
                    )
                    wick_r = _wick_ratio(a_dir, open_px, high_px, low_px, close_px)
                    engulfing = _is_engulfing(a_dir, open_px, close_px, prev_open, prev_close)
                    has_rejection = wick_r >= self.strategy_config.setup_a_wick_ratio_min or engulfing
                    candle_ok = _passes_confirmation_candle_quality(
                        a_dir, open_px, high_px, low_px, close_px, counter_wick_min
                    )

                    # Priority 1: Double Retest (A_PLUS)
                    if (
                        not whipsaw
                        and setup_a_tracker is not None
                        and setup_a_tracker.bounced
                        and self.strategy_config.setup_a_double_min_bars
                        <= (i - setup_a_tracker.touch1_idx)
                        <= self.strategy_config.setup_a_double_max_bars
                        and touched_and_closed_out
                        and candle_ok
                    ):
                        swing_ext = (
                            min(setup_a_tracker.touch1_extreme, low_px)
                            if a_dir is Direction.LONG
                            else max(setup_a_tracker.touch1_extreme, high_px)
                        )
                        candidate = (SetupType.A_DOUBLE, SetupTier.A_PLUS, a_dir, swing_ext)
                        setup_a_tracker = None

                    # Priority 2: Single Retest (STANDARD) and/or Touch #1 registration
                    elif not whipsaw and touched_band_without_breach:
                        if setup_a_tracker is None:
                            setup_a_tracker = _SetupATracker(
                                direction=a_dir,
                                touch1_idx=i,
                                touch1_extreme=low_px if a_dir is Direction.LONG else high_px,
                                bounced=False,
                            )
                            if include_potential and not (
                                touched_and_closed_out and has_rejection and candle_ok
                            ):
                                pot_sig = self._build_signal(
                                    symbol=symbol,
                                    entry_tf=tf_norm,
                                    bar_close_time=bar_close_time,
                                    setup_type=SetupType.A_DOUBLE,
                                    tier=SetupTier.A_PLUS,
                                    direction=a_dir,
                                    state=SignalState.POTENTIAL,
                                    entry_price=close_px,
                                    band_lower=lo,
                                    band_upper=up,
                                    atr_14=atr,
                                    retest_swing_extreme=low_px if a_dir is Direction.LONG else high_px,
                                    wide_band_caution=wide_band,
                                    is_choppy=is_choppy,
                                    row=row,
                                    aligned_entry_df=aligned,
                                    htf_frames_with_close=htf_frames_with_close,
                                    entry_swings=entry_swings,
                                    sr_pivots_by_tf=sr_pivots_by_tf,
                                    equity_usd=equity_usd,
                                    apply_vetos=False,
                                )
                                signals.append(pot_sig)

                        if touched_and_closed_out and has_rejection and candle_ok:
                            candidate = (
                                SetupType.A_SINGLE,
                                SetupTier.STANDARD,
                                a_dir,
                                low_px if a_dir is Direction.LONG else high_px,
                            )

                # Update outside-band tracking strictly after processing bar i.
                if close_px > up:
                    last_full_side = 1
                elif close_px < lo:
                    last_full_side = -1

            # =====================================================================
            # Evaluate Candidate through Deterministic Risk, Vetos & Cooldown
            # =====================================================================
            if candidate is not None:
                setup_type, tier, direction, retest_ext = candidate
                evaluated = self._build_signal(
                    symbol=symbol,
                    entry_tf=tf_norm,
                    bar_close_time=bar_close_time,
                    setup_type=setup_type,
                    tier=tier,
                    direction=direction,
                    state=SignalState.CONFIRMED,
                    entry_price=close_px,
                    band_lower=lo,
                    band_upper=up,
                    atr_14=atr,
                    retest_swing_extreme=retest_ext,
                    wide_band_caution=wide_band,
                    is_choppy=is_choppy,
                    row=row,
                    aligned_entry_df=aligned,
                    htf_frames_with_close=htf_frames_with_close,
                    entry_swings=entry_swings,
                    sr_pivots_by_tf=sr_pivots_by_tf,
                    equity_usd=equity_usd,
                    apply_vetos=True,
                )

                # Signal Cooldown check (suppresses next `signal_cooldown_bars` bars after CONFIRMED)
                prev_conf_idx = last_confirmed_idx_by_dir.get(direction)
                if (
                    prev_conf_idx is not None
                    and (i - prev_conf_idx) <= self.strategy_config.signal_cooldown_bars
                ):
                    cooldown_reason = (
                        f"SIGNAL_COOLDOWN: bar_offset={i - prev_conf_idx} <= "
                        f"{self.strategy_config.signal_cooldown_bars}"
                    )
                    evaluated = evaluated.model_copy(
                        update={
                            "state": SignalState.INVALIDATED,
                            "veto_reasons": [*evaluated.veto_reasons, cooldown_reason],
                        }
                    )

                if evaluated.state is SignalState.CONFIRMED:
                    signals.append(evaluated)
                    last_confirmed_idx_by_dir[direction] = i
                    active_confirmed = _ActiveConfirmedPosition(signal=evaluated, opened_idx=i)
                elif include_vetoed:
                    signals.append(evaluated)

        return signals

    def _build_signal(
        self,
        *,
        symbol: str,
        entry_tf: str,
        bar_close_time: datetime,
        setup_type: SetupType,
        tier: SetupTier,
        direction: Direction,
        state: SignalState,
        entry_price: float,
        band_lower: float,
        band_upper: float,
        atr_14: float,
        retest_swing_extreme: float,
        wide_band_caution: bool,
        is_choppy: bool,
        row: pd.Series,
        aligned_entry_df: pd.DataFrame,
        htf_frames_with_close: dict[str, pd.DataFrame],
        entry_swings: list[SwingPivot],
        sr_pivots_by_tf: dict[str, list[SwingPivot]],
        equity_usd: float | None,
        apply_vetos: bool,
    ) -> TradeSignal:
        tp1_obstacles, tp2_targets, zones_by_tf = _collect_causal_obstacles(
            direction=direction,
            entry_tf=entry_tf,
            entry_price=entry_price,
            row=row,
            as_of_time=bar_close_time,
            aligned_entry_df=aligned_entry_df,
            htf_frames_with_close=htf_frames_with_close,
            entry_swings=entry_swings,
            sr_pivots_by_tf=sr_pivots_by_tf,
            strategy_config=self.strategy_config,
        )

        risk_calc = calculate_trade_risk(
            direction=direction,
            entry_tf=entry_tf,
            entry_price=entry_price,
            band_lower=band_lower,
            band_upper=band_upper,
            atr_14=atr_14,
            retest_swing_extreme=retest_swing_extreme,
            tier=tier,
            wide_band_caution=wide_band_caution,
            tp1_obstacles=tp1_obstacles,
            tp2_targets=tp2_targets,
            equity_usd=equity_usd,
            risk_config=self.risk_config,
        )

        bw_atr_raw = row.get("band_width_atr")
        bw_atr = float(bw_atr_raw) if (bw_atr_raw is not None and not pd.isna(bw_atr_raw)) else None

        veto_reasons: list[str] = []
        final_state = state
        if apply_vetos:
            strategy_vetos = _check_strategy_vetos(
                setup_type=setup_type,
                direction=direction,
                entry_tf=entry_tf,
                entry_price=entry_price,
                band_lower=band_lower,
                band_upper=band_upper,
                band_width_atr=bw_atr,
                atr_14=atr_14,
                sl_distance=risk_calc.sl_distance,
                is_choppy=is_choppy,
                row=row,
                strategy_config=self.strategy_config,
            )
            veto_reasons = [*strategy_vetos, *risk_calc.veto_reasons]
            if veto_reasons:
                final_state = SignalState.INVALIDATED

        confluence = compute_htf_confluence_score(row, direction=direction.sign, entry_tf=entry_tf)
        signal_id = format_signal_id(symbol, entry_tf, direction, bar_close_time)

        metadata: dict[str, Any] = {
            "band_lower": round(band_lower, 6),
            "band_upper": round(band_upper, 6),
            "band_width_atr": round(bw_atr, 4) if bw_atr is not None else None,
            "atr_14": round(atr_14, 6),
            "rvol_20": round(float(row["rvol_20"]), 4) if not pd.isna(row.get("rvol_20")) else None,
            "is_choppy": is_choppy,
            "in_band_ratio": (
                round(float(row["in_band_ratio"]), 4) if not pd.isna(row.get("in_band_ratio")) else None
            ),
            "band_flip_count": (
                int(row["band_flip_count"]) if not pd.isna(row.get("band_flip_count")) else None
            ),
            "sl_distance_pct": round(risk_calc.sl_distance_pct, 6),
            "tp1_source": risk_calc.tp1_source,
            "tp2_source": risk_calc.tp2_source,
            "effective_leverage": round(risk_calc.effective_leverage, 4),
            "leverage_capped": risk_calc.leverage_capped,
            "nearby_1h_sr_count": len(zones_by_tf.get("1h", [])),
            "nearby_4h_sr_count": len(zones_by_tf.get("4h", [])),
            "nearby_1d_sr_count": len(zones_by_tf.get("1d", [])),
        }

        return TradeSignal(
            signal_id=signal_id,
            timestamp_utc=bar_close_time,
            symbol=symbol,
            entry_tf=entry_tf,
            setup_type=setup_type,
            direction=direction,
            tier=tier,
            state=final_state,
            entry_price=risk_calc.entry_price,
            sl_price=risk_calc.sl_price,
            tp1_price=risk_calc.tp1_price,
            tp2_price=risk_calc.tp2_price,
            net_rr_tp1=round(risk_calc.net_rr_tp1, 4),
            net_rr_tp2=round(risk_calc.net_rr_tp2, 4),
            effective_risk_pct=risk_calc.effective_risk_pct,
            position_notional_usd=round(risk_calc.position_notional_usd, 2),
            wide_band_caution=wide_band_caution,
            htf_confluence_score=confluence,
            veto_reasons=veto_reasons,
            metadata=metadata,
        )

    def evaluate_intrabar_warning(
        self,
        *,
        symbol: str,
        entry_tf: str,
        closed_df: pd.DataFrame,
        live_candle: dict[str, Any] | pd.Series,
        equity_usd: float | None = None,
    ) -> TradeSignal | None:
        """Evaluate an unclosed (live) candle strictly for ``EARLY_WARNING`` alerts only."""
        if closed_df.empty:
            return None
        if "is_closed" in closed_df.columns and (~closed_df["is_closed"].astype(bool)).any():
            raise ValueError(
                "closed_df passed to evaluate_intrabar_warning must contain only closed candles."
            )

        tf_norm = entry_tf.strip().lower()
        feat = compute_timeframe_features(closed_df, config=self.strategy_config)
        latest = feat.iloc[-1]

        if (
            pd.isna(latest["band_upper"])
            or pd.isna(latest["band_lower"])
            or pd.isna(latest["atr_14"])
            or float(latest["atr_14"]) <= 0.0
            or bool(latest["is_choppy"])
            or (
                self.strategy_config.require_ema200_warmup
                and pd.isna(latest.get("ema_200"))
            )
        ):
            return None

        b_state = int(latest["band_state"])
        if b_state not in (1, -1):
            return None

        up = float(latest["band_upper"])
        lo = float(latest["band_lower"])
        atr = float(latest["atr_14"])
        wide_band = bool(latest["wide_band_caution"])

        live_low = float(live_candle["low"])
        live_high = float(live_candle["high"])
        live_close = float(live_candle["close"])
        live_ts = pd.Timestamp(live_candle["timestamp"])
        if live_ts.tzinfo is None:
            raise ValueError("live_candle['timestamp'] must be timezone-aware (UTC).")
        live_dt = live_ts.tz_convert("UTC").to_pydatetime()

        direction = Direction.LONG if b_state == 1 else Direction.SHORT
        touched = (
            (direction is Direction.LONG and live_low <= up and live_close >= lo)
            or (direction is Direction.SHORT and live_high >= lo and live_close <= up)
        )
        if not touched:
            return None

        risk_calc = calculate_trade_risk(
            direction=direction,
            entry_tf=tf_norm,
            entry_price=live_close,
            band_lower=lo,
            band_upper=up,
            atr_14=atr,
            retest_swing_extreme=live_low if direction is Direction.LONG else live_high,
            tier=SetupTier.STANDARD,
            wide_band_caution=wide_band,
            equity_usd=equity_usd,
            risk_config=self.risk_config,
        )

        return TradeSignal(
            signal_id=format_signal_id(symbol, tf_norm, direction, live_dt),
            timestamp_utc=live_dt,
            symbol=symbol,
            entry_tf=tf_norm,
            setup_type=SetupType.A_SINGLE,
            direction=direction,
            tier=SetupTier.STANDARD,
            state=SignalState.EARLY_WARNING,
            entry_price=risk_calc.entry_price,
            sl_price=risk_calc.sl_price,
            tp1_price=risk_calc.tp1_price,
            tp2_price=risk_calc.tp2_price,
            net_rr_tp1=round(risk_calc.net_rr_tp1, 4),
            net_rr_tp2=round(risk_calc.net_rr_tp2, 4),
            effective_risk_pct=risk_calc.effective_risk_pct,
            position_notional_usd=round(risk_calc.position_notional_usd, 2),
            wide_band_caution=wide_band,
            htf_confluence_score=compute_htf_confluence_score(latest, direction.sign, tf_norm),
            veto_reasons=[],
            metadata={
                "intrabar": True,
                "band_lower": round(lo, 6),
                "band_upper": round(up, 6),
                "atr_14": round(atr, 6),
            },
        )

"""100% deterministic Stop-Loss, Take-Profit, Net R:R, and Position Sizing calculator."""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import BaseModel, Field

from src.config import RiskConfig
from src.strategy.schemas import Direction, SetupTier


class RiskCalculation(BaseModel):
    """Deterministic risk, target, and sizing outputs for a candidate setup."""

    entry_price: float = Field(..., gt=0.0)
    sl_price: float = Field(..., gt=0.0)
    sl_distance: float = Field(..., ge=0.0)
    sl_distance_pct: float = Field(..., ge=0.0)
    tp1_price: float = Field(..., gt=0.0)
    tp2_price: float = Field(..., gt=0.0)
    tp1_source: str
    tp2_source: str
    gross_rr_tp1: float
    gross_rr_tp2: float
    net_rr_tp1: float
    net_rr_tp2: float
    effective_risk_pct: float = Field(..., ge=0.0, le=1.0)
    position_notional_usd: float = Field(..., ge=0.0)
    position_qty: float = Field(..., ge=0.0)
    effective_leverage: float = Field(..., ge=0.0)
    leverage_capped: bool
    veto_reasons: list[str] = Field(default_factory=list)


def compute_net_rr(
    tp_distance_pct: float,
    sl_distance_pct: float,
    round_trip_cost_pct: float,
) -> float:
    """Compute conservative net R:R after round-trip fees + slippage.

    Formula:
        ``net_rr = (tp_distance_pct - c) / (sl_distance_pct + c)``

    If ``tp_distance_pct <= c``, returns ``<= 0.0`` cleanly (guaranteed hard veto).
    If denominator is ``<= 0.0``, returns ``0.0`` without raising ZeroDivisionError.
    """
    denom = sl_distance_pct + round_trip_cost_pct
    if denom <= 0.0:
        return 0.0
    return (tp_distance_pct - round_trip_cost_pct) / denom


def compute_effective_risk_pct(
    tier: SetupTier,
    wide_band_caution: bool,
    risk_config: RiskConfig,
) -> float:
    """Compute stacked fractional risk per trade.

    - Base: ``1.0%`` (``risk_per_trade_pct``)
    - ``SEMI_RISKY`` (Setup C): multiplied by ``0.5`` -> ``0.5%``
    - ``wide_band_caution == True``: multiplied by ``0.5`` -> ``0.5%``
    - Both simultaneously: stacked ``1.0% * 0.5 * 0.5 = 0.25%``
    """
    eff = risk_config.risk_per_trade_pct
    if tier is SetupTier.SEMI_RISKY:
        eff *= risk_config.reduced_risk_multiplier
    if wide_band_caution:
        eff *= risk_config.reduced_risk_multiplier
    return eff


def calculate_trade_risk(
    *,
    direction: Direction,
    entry_tf: str,
    entry_price: float,
    band_lower: float,
    band_upper: float,
    atr_14: float,
    retest_swing_extreme: float,
    tier: SetupTier,
    wide_band_caution: bool,
    tp1_obstacles: Sequence[tuple[str, float]] = (),
    tp2_targets: Sequence[tuple[str, float]] = (),
    equity_usd: float | None = None,
    risk_config: RiskConfig | None = None,
) -> RiskCalculation:
    """Deterministically compute SL, TP1, TP2, net R:R, sizing, and risk vetos.

    Critical honesty invariant for Veto #2:
      - If an opposing causal obstacle sits closer than ``1.5R`` net, ``tp1_price`` is
        placed directly on that obstacle so ``net_rr_tp1 < 1.5`` triggers ``OBSTRUCTION_RR``
        (never clamped upward to bypass the veto).
      - ``1.5R`` net fallback is used ONLY when no opposing obstacle exists in profit direction.
      - ``tp2_price`` is ALWAYS strictly beyond ``tp1_price`` in profit direction.
    """
    cfg = risk_config or RiskConfig()
    equity = cfg.default_equity_usd if equity_usd is None else float(equity_usd)
    if entry_price <= 0.0:
        raise ValueError(f"entry_price must be > 0, got {entry_price}")
    if equity <= 0.0:
        raise ValueError(f"equity_usd must be > 0, got {equity}")
    if atr_14 < 0.0:
        raise ValueError(f"atr_14 must be >= 0, got {atr_14}")

    veto_reasons: list[str] = []
    c = cfg.est_round_trip_cost_pct
    min_positive_price = max(entry_price * 1e-6, 1e-9)

    # 1. Stop-Loss placement (SPEC Section 5.5)
    if direction is Direction.LONG:
        raw_sl = min(
            band_lower - cfg.sl_band_atr_buffer * atr_14,
            retest_swing_extreme - cfg.sl_swing_atr_buffer * atr_14,
        )
        sl_price = max(raw_sl, min_positive_price)
        raw_sl_distance = entry_price - sl_price
    else:
        raw_sl = max(
            band_upper + cfg.sl_band_atr_buffer * atr_14,
            retest_swing_extreme + cfg.sl_swing_atr_buffer * atr_14,
        )
        sl_price = max(raw_sl, min_positive_price)
        raw_sl_distance = sl_price - entry_price

    if raw_sl_distance <= 0.0:
        veto_reasons.append(
            f"INVALID_SL_GEOMETRY: sl_price={sl_price:.6f} is not beyond entry={entry_price:.6f} for {direction.value}"
        )
        sl_distance = 0.0
        sl_distance_pct = 0.0
    else:
        sl_distance = raw_sl_distance
        sl_distance_pct = sl_distance / entry_price

    # 2. Veto #5: Minimum SL Floor
    min_sl_pct = cfg.min_sl_pct_for_timeframe(entry_tf)
    if sl_distance_pct < min_sl_pct:
        veto_reasons.append(
            f"MIN_SL_FLOOR: sl_distance_pct={sl_distance_pct:.4%} < {min_sl_pct:.4%} ({entry_tf})"
        )

    # 3. TP1 placement (honest nearest obstacle; 1.5R net fallback ONLY when clear)
    if direction is Direction.LONG:
        valid_tp1 = [(src, float(px)) for src, px in tp1_obstacles if float(px) > entry_price]
        if valid_tp1:
            tp1_source, tp1_price = min(valid_tp1, key=lambda item: item[1])
        else:
            req_tp1_pct = cfg.min_net_rr_tp1 * (sl_distance_pct + c) + c
            tp1_price = entry_price * (1.0 + max(req_tp1_pct, 1e-4))
            tp1_source = "fallback_1.5R_net"
    else:
        valid_tp1 = [
            (src, float(px))
            for src, px in tp1_obstacles
            if min_positive_price < float(px) < entry_price
        ]
        if valid_tp1:
            tp1_source, tp1_price = max(valid_tp1, key=lambda item: item[1])
        else:
            req_tp1_pct = cfg.min_net_rr_tp1 * (sl_distance_pct + c) + c
            tp1_price = max(entry_price * (1.0 - max(req_tp1_pct, 1e-4)), min_positive_price * 2.0)
            tp1_source = "fallback_1.5R_net"

    # 4. TP2 placement (strictly beyond TP1 in profit direction; net R fallback when clear)
    step_min = max(sl_distance, entry_price * 1e-3)
    req_tp2_pct = cfg.tp2_fallback_r * (sl_distance_pct + c) + c
    if direction is Direction.LONG:
        valid_tp2 = [(src, float(px)) for src, px in tp2_targets if float(px) > tp1_price]
        if valid_tp2:
            tp2_source, tp2_price = min(valid_tp2, key=lambda item: item[1])
        else:
            fallback_tp2 = entry_price * (1.0 + max(req_tp2_pct, 2e-4))
            if fallback_tp2 <= tp1_price:
                fallback_tp2 = tp1_price + step_min
            tp2_price = fallback_tp2
            tp2_source = f"fallback_{cfg.tp2_fallback_r:.1f}R_net"
    else:
        valid_tp2 = [
            (src, float(px))
            for src, px in tp2_targets
            if min_positive_price < float(px) < tp1_price
        ]
        if valid_tp2:
            tp2_source, tp2_price = max(valid_tp2, key=lambda item: item[1])
        else:
            fallback_tp2 = entry_price * (1.0 - max(req_tp2_pct, 2e-4))
            if fallback_tp2 >= tp1_price:
                fallback_tp2 = tp1_price - step_min
            tp2_price = max(fallback_tp2, min_positive_price)
            if tp2_price >= tp1_price:
                tp2_price = max(tp1_price * 0.5, 1e-9)
            tp2_source = f"fallback_{cfg.tp2_fallback_r:.1f}R_net"

    # 5. Gross & Net R:R calculation + Veto #2 (OBSTRUCTION_RR)
    if direction is Direction.LONG:
        tp1_dist = max(0.0, tp1_price - entry_price)
        tp2_dist = max(0.0, tp2_price - entry_price)
    else:
        tp1_dist = max(0.0, entry_price - tp1_price)
        tp2_dist = max(0.0, entry_price - tp2_price)

    tp1_dist_pct = tp1_dist / entry_price
    tp2_dist_pct = tp2_dist / entry_price

    gross_rr_tp1 = (tp1_dist / sl_distance) if sl_distance > 0.0 else 0.0
    gross_rr_tp2 = (tp2_dist / sl_distance) if sl_distance > 0.0 else 0.0

    net_rr_tp1 = compute_net_rr(tp1_dist_pct, sl_distance_pct, c)
    net_rr_tp2 = compute_net_rr(tp2_dist_pct, sl_distance_pct, c)

    _rr_eps = 1e-9
    if net_rr_tp1 + _rr_eps < cfg.min_net_rr_tp1:
        veto_reasons.append(
            f"OBSTRUCTION_RR: net_rr_tp1={net_rr_tp1:.2f} < {cfg.min_net_rr_tp1:.2f} ({tp1_source})"
        )

    required_rr_tp2 = cfg.wide_band_min_net_rr_tp2 if wide_band_caution else cfg.min_net_rr_tp2
    if net_rr_tp2 + _rr_eps < required_rr_tp2:
        qualifier = "wide_band_caution" if wide_band_caution else "standard"
        veto_reasons.append(
            f"OBSTRUCTION_RR: net_rr_tp2={net_rr_tp2:.2f} < {required_rr_tp2:.2f} ({qualifier}, {tp2_source})"
        )

    # 6. Fixed-Fractional Position Sizing + Hard Leverage Cap
    effective_risk_pct = compute_effective_risk_pct(tier, wide_band_caution, cfg)
    denom = sl_distance_pct + c
    raw_notional = (equity * effective_risk_pct / denom) if denom > 0.0 else 0.0
    max_notional = equity * cfg.max_leverage
    leverage_capped = raw_notional > max_notional
    position_notional_usd = min(raw_notional, max_notional)
    position_qty = position_notional_usd / entry_price
    effective_leverage = position_notional_usd / equity

    return RiskCalculation(
        entry_price=entry_price,
        sl_price=sl_price,
        sl_distance=sl_distance,
        sl_distance_pct=sl_distance_pct,
        tp1_price=tp1_price,
        tp2_price=tp2_price,
        tp1_source=tp1_source,
        tp2_source=tp2_source,
        gross_rr_tp1=gross_rr_tp1,
        gross_rr_tp2=gross_rr_tp2,
        net_rr_tp1=net_rr_tp1,
        net_rr_tp2=net_rr_tp2,
        effective_risk_pct=effective_risk_pct,
        position_notional_usd=position_notional_usd,
        position_qty=position_qty,
        effective_leverage=effective_leverage,
        leverage_capped=leverage_capped,
        veto_reasons=veto_reasons,
    )

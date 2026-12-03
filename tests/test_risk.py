"""Unit tests for deterministic risk, stacked multipliers, honest TP1 obstacles, and SL floor."""

from __future__ import annotations

import pytest

from src.config import RiskConfig
from src.risk.calculator import calculate_trade_risk, compute_effective_risk_pct, compute_net_rr
from src.strategy.schemas import Direction, SetupTier


def test_constant_effective_risk_pct_across_sl_distances_and_max_leverage_cap() -> None:
    """Dollar risk at stop-out (incl. round-trip cost) stays constant at 1% equity below max_leverage."""
    cfg = RiskConfig(
        risk_per_trade_pct=0.01,
        est_round_trip_cost_pct=0.0012,
        max_leverage=10.0,
        default_equity_usd=10_000.0,
    )
    equity = 10_000.0

    # Test 3 very different SL widths (all below 10x leverage cap)
    for retest_low in (98_800.0, 97_500.0, 95_000.0):
        res = calculate_trade_risk(
            direction=Direction.LONG,
            entry_tf="15m",
            entry_price=100_000.0,
            band_lower=99_200.0,
            band_upper=99_600.0,
            atr_14=500.0,
            retest_swing_extreme=retest_low,
            tier=SetupTier.STANDARD,
            wide_band_caution=False,
            equity_usd=equity,
            risk_config=cfg,
        )
        assert not res.leverage_capped
        assert res.effective_risk_pct == pytest.approx(0.01)
        # Dollar loss on SL hit + round-trip fees = notional * (sl_pct + cost_pct) == $100.00
        dollar_loss = res.position_notional_usd * (res.sl_distance_pct + cfg.est_round_trip_cost_pct)
        assert dollar_loss == pytest.approx(100.0, rel=1e-9)

    # Ultra-tight stop where raw notional exceeds max_leverage -> hard capped at max_leverage * equity
    cap_cfg = RiskConfig(
        risk_per_trade_pct=0.02,
        est_round_trip_cost_pct=0.0005,
        max_leverage=10.0,
        default_equity_usd=10_000.0,
    )
    tight_res = calculate_trade_risk(
        direction=Direction.LONG,
        entry_tf="15m",
        entry_price=100_000.0,
        band_lower=99_900.0,
        band_upper=99_950.0,
        atr_14=50.0,
        retest_swing_extreme=99_900.0,
        tier=SetupTier.STANDARD,
        wide_band_caution=False,
        equity_usd=equity,
        risk_config=cap_cfg,
    )
    assert tight_res.leverage_capped
    assert tight_res.position_notional_usd == pytest.approx(100_000.0)
    assert tight_res.effective_leverage == pytest.approx(10.0)


def test_stacked_risk_reduction_025_pct_when_semi_risky_and_wide_band() -> None:
    """SEMI_RISKY and wide_band_caution must stack: 1.0% -> 0.5% -> 0.25%."""
    cfg = RiskConfig(risk_per_trade_pct=0.01, reduced_risk_multiplier=0.50)

    assert compute_effective_risk_pct(SetupTier.STANDARD, False, cfg) == pytest.approx(0.01)
    assert compute_effective_risk_pct(SetupTier.SEMI_RISKY, False, cfg) == pytest.approx(0.005)
    assert compute_effective_risk_pct(SetupTier.STANDARD, True, cfg) == pytest.approx(0.005)
    assert compute_effective_risk_pct(SetupTier.SEMI_RISKY, True, cfg) == pytest.approx(0.0025)


def test_honest_tp1_obstacle_triggers_obstruction_veto_without_clamping() -> None:
    """When an opposing 1h band/swing sits closer than 1.5R net, TP1 stays on that obstacle and vetoes."""
    cfg = RiskConfig()
    # Entry = 1000, SL ~ 988 (1.2% risk). Nearby opposing 1h band at 1010 (+1.0% < 1.5R).
    res = calculate_trade_risk(
        direction=Direction.LONG,
        entry_tf="15m",
        entry_price=1000.0,
        band_lower=991.0,
        band_upper=996.0,
        atr_14=10.0,
        retest_swing_extreme=992.0,
        tier=SetupTier.STANDARD,
        wide_band_caution=False,
        tp1_obstacles=[("htf_1h_band_lower", 1010.0)],
        tp2_targets=[("htf_4h_band_lower", 1060.0)],
        risk_config=cfg,
    )
    assert res.tp1_price == pytest.approx(1010.0)
    assert res.tp1_source == "htf_1h_band_lower"
    assert res.tp2_price > res.tp1_price
    assert res.net_rr_tp1 < 1.50
    assert any(v.startswith("OBSTRUCTION_RR: net_rr_tp1=") for v in res.veto_reasons)


def test_tp_within_round_trip_cost_yields_non_positive_rr_and_tp2_strictly_beyond_tp1() -> None:
    """tp_distance_pct <= c must return net_rr <= 0.0 safely and veto; Short tp2 < tp1 always."""
    cfg = RiskConfig(est_round_trip_cost_pct=0.0012)

    assert compute_net_rr(0.0012, 0.01, 0.0012) == pytest.approx(0.0)
    assert compute_net_rr(0.0005, 0.01, 0.0012) < 0.0
    assert compute_net_rr(0.02, 0.0, 0.0) == pytest.approx(0.0)

    # Short setup with obstacle barely 0.05% below entry (<= 0.12% round-trip cost)
    short_res = calculate_trade_risk(
        direction=Direction.SHORT,
        entry_tf="15m",
        entry_price=1000.0,
        band_lower=1004.0,
        band_upper=1008.0,
        atr_14=10.0,
        retest_swing_extreme=1007.0,
        tier=SetupTier.STANDARD,
        wide_band_caution=True,
        tp1_obstacles=[("15m_swing_low", 999.5)],
        tp2_targets=[],
        risk_config=cfg,
    )
    assert short_res.net_rr_tp1 < 0.0
    assert short_res.tp2_price < short_res.tp1_price
    assert short_res.effective_risk_pct == pytest.approx(0.005)
    assert any("OBSTRUCTION_RR" in v for v in short_res.veto_reasons)


def test_min_sl_pct_floor_blocks_tight_stops_by_timeframe_group() -> None:
    """SL < 0.35% rejected on 5m/15m; SL = 0.42% passes 15m but rejected (< 0.50%) on 1h."""
    cfg = RiskConfig()

    # ~0.42% SL distance at entry=1000 (sl ~ 995.8)
    res_15m = calculate_trade_risk(
        direction=Direction.LONG,
        entry_tf="15m",
        entry_price=1000.0,
        band_lower=996.4,
        band_upper=998.0,
        atr_14=2.0,
        retest_swing_extreme=997.0,
        tier=SetupTier.STANDARD,
        wide_band_caution=False,
        risk_config=cfg,
    )
    assert 0.0035 <= res_15m.sl_distance_pct < 0.0050
    assert not any(v.startswith("MIN_SL_FLOOR") for v in res_15m.veto_reasons)

    res_1h = calculate_trade_risk(
        direction=Direction.LONG,
        entry_tf="1h",
        entry_price=1000.0,
        band_lower=996.4,
        band_upper=998.0,
        atr_14=2.0,
        retest_swing_extreme=997.0,
        tier=SetupTier.STANDARD,
        wide_band_caution=False,
        risk_config=cfg,
    )
    assert any(v.startswith("MIN_SL_FLOOR") for v in res_1h.veto_reasons)

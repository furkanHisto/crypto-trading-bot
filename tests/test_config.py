"""Unit tests for Pydantic v2 config loader, StrategyConfig, RiskConfig, and timeframe helpers."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.config import (
    BacktestConfig,
    ResearchBasketConfig,
    RiskConfig,
    StrategyConfig,
    load_settings,
    timeframe_to_ms,
    timeframe_to_timedelta,
)


def test_load_default_settings_yaml() -> None:
    settings = load_settings("config/settings.yaml", env_path=None)
    assert settings.exchange_id == "okx"
    assert settings.symbols == ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"]
    assert settings.timeframes == ["5m", "15m", "1h", "4h", "1d", "1w"]
    assert settings.warmup_bars >= 1_000
    assert settings.data_dir == Path("data/parquet")

    # Phase 2 StrategyConfig defaults loaded from YAML
    assert settings.strategy.atr_period == 14
    assert settings.strategy.rvol_period == 20
    assert settings.strategy.wide_band_atr_threshold == 1.35
    assert settings.strategy.min_band_width_atr_setup_a == 0.15
    assert settings.strategy.pivot_left == 3
    assert settings.strategy.pivot_right == 3
    assert settings.strategy.sr_cluster_atr_tolerance == 0.35
    assert settings.strategy.sr_max_zone_breaches == 3
    assert settings.strategy.sr_max_age_bars == {"1h": 200, "4h": 180, "1d": 180}
    assert settings.strategy.counter_color_wick_ratio_min == 0.45
    assert settings.strategy.signal_cooldown_bars == 3
    assert settings.strategy.setup_a_double_max_bars == 12
    assert settings.strategy.allow_countertrend is False

    # Phase 2 RiskConfig defaults loaded from YAML
    assert settings.risk.risk_per_trade_pct == 0.01
    assert settings.risk.reduced_risk_multiplier == 0.50
    assert settings.risk.min_net_rr_tp1 == 1.50
    assert settings.risk.min_net_rr_tp2 == 2.00
    assert settings.risk.wide_band_min_net_rr_tp2 == 2.50
    assert settings.risk.est_round_trip_cost_pct == 0.0012
    assert settings.risk.max_leverage == 10.0
    assert settings.risk.min_sl_pct_for_timeframe("5m") == 0.0035
    assert settings.risk.min_sl_pct_for_timeframe("15m") == 0.0035
    assert settings.risk.min_sl_pct_for_timeframe("1h") == 0.0050
    assert settings.risk.min_sl_pct_for_timeframe("4h") == 0.0050

    # Phase 3 BacktestConfig & extended history target defaults loaded from YAML
    assert settings.backtest.initial_equity_usd == 10_000.0
    assert settings.backtest.taker_fee_pct == 0.0005
    assert settings.backtest.maker_fee_pct == 0.0002
    assert settings.backtest.slippage_pct == 0.0002
    assert settings.backtest.tp1_partial_pct == 0.50
    assert settings.backtest.breakeven_fee_buffer_pct == 0.0012
    assert settings.backtest.runner_band_invalidation_exit is True
    assert settings.backtest.max_concurrent_positions_per_symbol_tf == 1
    assert settings.backtest.oos_split_ratio == 0.30
    assert settings.backtest.limit_order_ttl_bars == 2
    assert settings.target_bars_for_timeframe("5m", extended=True) == 17_280
    assert settings.target_bars_for_timeframe("15m", extended=True) == 17_280
    assert settings.target_bars_for_timeframe("1h", extended=True) == 8_760
    assert settings.target_bars_for_timeframe("4h", extended=True) == 4_380
    assert settings.target_bars_for_timeframe("1d", extended=True) == 1_095
    assert settings.target_bars_for_timeframe("1w", extended=True) == 2_000
    assert settings.target_bars_for_timeframe("5m", extended=False) == settings.warmup_bars
    assert settings.exchange_options.funding_max_records == 3_500


def test_backtest_config_backward_compatibility_and_validation(tmp_path: Path) -> None:
    """YAML files written before Phase 3 (without `backtest:`) must still load cleanly."""
    legacy_yaml = tmp_path / "legacy.yaml"
    legacy_yaml.write_text(
        "exchange_id: okx\nsymbols: [BTC/USDT:USDT]\ntimeframes: [15m, 1h]\nwarmup_bars: 1000\n",
        encoding="utf-8",
    )
    loaded = load_settings(legacy_yaml, env_path=None)
    assert loaded.backtest == BacktestConfig()

    with pytest.raises(ValidationError):
        BacktestConfig(tp1_partial_pct=1.0)
    with pytest.raises(ValidationError):
        BacktestConfig(oos_split_ratio=0.0)
    with pytest.raises(ValidationError):
        BacktestConfig(limit_order_ttl_bars=0)
    with pytest.raises(ValidationError):
        BacktestConfig(initial_equity_usd=0.0)


def test_timeframe_conversions() -> None:
    assert timeframe_to_timedelta("5m") == timedelta(minutes=5)
    assert timeframe_to_timedelta("15m") == timedelta(minutes=15)
    assert timeframe_to_timedelta("1h") == timedelta(hours=1)
    assert timeframe_to_timedelta("4h") == timedelta(hours=4)
    assert timeframe_to_timedelta("1d") == timedelta(days=1)
    assert timeframe_to_timedelta("1w") == timedelta(weeks=1)
    assert timeframe_to_ms("1h") == 3_600_000

    with pytest.raises(ValueError):
        timeframe_to_timedelta("2x")


def test_invalid_config_rejected(tmp_path: Path) -> None:
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text(
        "exchange_id: okx\nsymbols: [BTC/USDT:USDT]\ntimeframes: [99z]\nwarmup_bars: 50\n",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        load_settings(bad_yaml, env_path=None)

    with pytest.raises(ValidationError):
        RiskConfig(min_net_rr_tp1=2.5, min_net_rr_tp2=2.0)

    with pytest.raises(ValidationError):
        StrategyConfig(setup_a_double_min_bars=10, setup_a_double_max_bars=5)


def test_research_basket_config_and_backward_compatibility(tmp_path: Path) -> None:
    """Track 1A research_basket loads cleanly without altering legacy defaults."""
    settings = load_settings("config/settings.yaml", env_path=None)
    assert settings.research_basket.symbols == [
        "BTC/USDT:USDT",
        "ETH/USDT:USDT",
        "SOL/USDT:USDT",
        "BNB/USDT:USDT",
        "XRP/USDT:USDT",
        "LINK/USDT:USDT",
        "AVAX/USDT:USDT",
    ]
    assert settings.research_basket.timeframes == ["4h", "1d"]
    assert settings.research_basket.target_bars_for_timeframe("4h") == 8_760
    assert settings.research_basket.target_bars_for_timeframe("1d") == 1_660
    assert settings.research_basket.target_bars_for_timeframe("1w", fallback=500) == 500

    # Legacy YAML without `research_basket:` remains 100% backward compatible.
    legacy_yaml = tmp_path / "legacy_no_basket.yaml"
    legacy_yaml.write_text(
        "exchange_id: okx\nsymbols: [BTC/USDT:USDT]\ntimeframes: [4h, 1d]\nwarmup_bars: 1000\n",
        encoding="utf-8",
    )
    loaded = load_settings(legacy_yaml, env_path=None)
    assert loaded.research_basket == ResearchBasketConfig()

    with pytest.raises(ValidationError):
        ResearchBasketConfig(symbols=[])
    with pytest.raises(ValidationError):
        ResearchBasketConfig(timeframes=["99z"])
    with pytest.raises(ValidationError):
        ResearchBasketConfig(history_target_bars={"4h": 0})


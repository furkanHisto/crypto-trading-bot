"""Unit tests for Pydantic v2 config loader and timeframe helpers."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.config import load_settings, timeframe_to_ms, timeframe_to_timedelta


def test_load_default_settings_yaml() -> None:
    settings = load_settings("config/settings.yaml", env_path=None)
    assert settings.exchange_id == "okx"
    assert settings.symbols == ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"]
    assert settings.timeframes == ["5m", "15m", "1h", "4h", "1d", "1w"]
    assert settings.warmup_bars >= 1_000
    assert settings.data_dir == Path("data/parquet")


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

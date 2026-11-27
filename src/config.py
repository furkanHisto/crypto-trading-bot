"""Pydantic v2 configuration loader and timeframe utilities."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator

_TIMEFRAME_PATTERN = re.compile(r"^([1-9]\d*)([mhdw])$")
_UNIT_SECONDS: dict[str, int] = {
    "m": 60,
    "h": 3_600,
    "d": 86_400,
    "w": 604_800,
}


def timeframe_to_timedelta(timeframe: str) -> timedelta:
    """Convert a CCXT-style timeframe string (e.g. '15m', '4h', '1d', '1w') to timedelta."""
    tf = timeframe.strip().lower()
    match = _TIMEFRAME_PATTERN.match(tf)
    if not match:
        raise ValueError(
            f"Unsupported timeframe '{timeframe}'. Expected format like '5m', '15m', '1h', '4h', '1d', '1w'."
        )
    amount = int(match.group(1))
    unit = match.group(2)
    return timedelta(seconds=amount * _UNIT_SECONDS[unit])


def timeframe_to_ms(timeframe: str) -> int:
    """Convert a timeframe string to milliseconds."""
    return int(timeframe_to_timedelta(timeframe).total_seconds() * 1000)


class ExchangeOptions(BaseModel):
    """Exchange connection, pagination, and retry configuration."""

    default_type: str = Field(default="swap", min_length=1)
    enable_rate_limit: bool = True
    request_timeout_ms: int = Field(default=30_000, ge=1_000)
    max_retries: int = Field(default=5, ge=0, le=20)
    retry_backoff_seconds: float = Field(default=1.5, gt=0.0)
    ohlcv_batch_limit: int = Field(default=100, ge=10, le=1_500)
    funding_batch_limit: int = Field(default=100, ge=10, le=1_000)
    funding_max_records: int = Field(default=1_000, ge=1)


class Settings(BaseModel):
    """Top-level Phase 1 application settings loaded from config/settings.yaml."""

    exchange_id: str = Field(..., min_length=1)
    symbols: list[str] = Field(..., min_length=1)
    timeframes: list[str] = Field(..., min_length=1)
    warmup_bars: int = Field(default=1_000, ge=200)
    data_dir: Path = Field(default=Path("data/parquet"))
    exchange_options: ExchangeOptions = Field(default_factory=ExchangeOptions)

    @field_validator("exchange_id")
    @classmethod
    def _normalize_exchange_id(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not cleaned:
            raise ValueError("exchange_id must not be empty.")
        return cleaned

    @field_validator("symbols")
    @classmethod
    def _validate_symbols(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for sym in values:
            s = sym.strip()
            if not s:
                raise ValueError("Symbol entries must not be empty.")
            if s not in seen:
                seen.add(s)
                cleaned.append(s)
        if not cleaned:
            raise ValueError("symbols must contain at least one market symbol.")
        return cleaned

    @field_validator("timeframes")
    @classmethod
    def _validate_timeframes(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for tf in values:
            normalized = tf.strip().lower()
            timeframe_to_timedelta(normalized)
            if normalized not in seen:
                seen.add(normalized)
                cleaned.append(normalized)
        if not cleaned:
            raise ValueError("timeframes must contain at least one valid timeframe.")
        return cleaned


def load_settings(
    config_path: str | Path = "config/settings.yaml",
    env_path: str | Path | None = ".env",
) -> Settings:
    """Load and validate application settings from a YAML file (and optional .env)."""
    if env_path is not None:
        env_file = Path(env_path)
        if env_file.exists():
            load_dotenv(dotenv_path=env_file, override=False)

    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Configuration file not found: {path}")

    with path.open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)

    if not isinstance(raw, dict):
        raise TypeError(f"Configuration file {path} must contain a YAML mapping.")

    return Settings.model_validate(raw)

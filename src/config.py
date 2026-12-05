"""Pydantic v2 configuration loader and timeframe utilities."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from typing import Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator, model_validator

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
    funding_max_records: int = Field(default=3_500, ge=1)


class StrategyConfig(BaseModel):
    """Phase 2 deterministic strategy, causal structure, and filter thresholds."""

    atr_period: int = Field(default=14, ge=2)
    rvol_period: int = Field(default=20, ge=2)
    wide_band_atr_threshold: float = Field(default=1.35, gt=0.0)
    min_band_width_atr_setup_a: float = Field(default=0.15, ge=0.0)

    # Rolling chop / cleanliness diagnostics
    chop_window: int = Field(default=20, ge=5)
    chop_in_band_ratio: float = Field(default=0.45, gt=0.0, le=1.0)
    chop_flip_count: int = Field(default=4, ge=1)
    chop_slope_lookback: int = Field(default=5, ge=1)
    chop_slope_atr_min: float = Field(default=0.25, ge=0.0)
    chop_slope_in_band_ratio: float = Field(default=0.30, gt=0.0, le=1.0)

    # Causal swing detection & S/R zone clustering + hygiene
    pivot_left: int = Field(default=3, ge=1)
    pivot_right: int = Field(default=3, ge=1)
    sr_cluster_atr_tolerance: float = Field(default=0.35, gt=0.0)
    sr_max_zone_breaches: int = Field(default=3, ge=1)
    sr_max_age_bars: dict[str, int] = Field(
        default_factory=lambda: {"1h": 200, "4h": 180, "1d": 180}
    )
    sr_timeframes: list[str] = Field(default_factory=lambda: ["1h", "4h", "1d"])
    entry_timeframes: list[str] = Field(default_factory=lambda: ["15m", "1h", "4h"])

    # Confirmation candle quality, cooldown & Setup A / B / C thresholds
    counter_color_wick_ratio_min: float = Field(default=0.45, gt=0.0, le=1.0)
    signal_cooldown_bars: int = Field(default=3, ge=0)
    setup_a_whipsaw_lookback: int = Field(default=3, ge=1)
    setup_a_wick_ratio_min: float = Field(default=0.35, ge=0.0, le=1.0)
    setup_a_double_bounce_atr: float = Field(default=0.40, gt=0.0)
    setup_a_double_min_bars: int = Field(default=2, ge=1)
    setup_a_double_max_bars: int = Field(default=12, ge=2)
    setup_b_retest_min_bars: int = Field(default=1, ge=1)
    setup_b_retest_max_bars: int = Field(default=10, ge=1)
    setup_b_rvol_min: float = Field(default=1.10, gt=0.0)
    setup_c_15m_extension_atr: float = Field(default=1.20, gt=0.0)

    # Veto thresholds
    anti_chase_max_atr: float = Field(default=1.00, gt=0.0)
    htf_band_trap_sl_multiple: float = Field(default=1.50, gt=0.0)
    allow_countertrend: bool = False

    @field_validator("sr_max_age_bars")
    @classmethod
    def _validate_sr_max_age_bars(cls, values: dict[str, int]) -> dict[str, int]:
        cleaned: dict[str, int] = {}
        for tf, max_bars in values.items():
            norm = str(tf).strip().lower()
            timeframe_to_timedelta(norm)
            if int(max_bars) < 1:
                raise ValueError(f"sr_max_age_bars[{norm}] must be >= 1.")
            cleaned[norm] = int(max_bars)
        return cleaned

    @field_validator("sr_timeframes", "entry_timeframes")
    @classmethod
    def _validate_tf_list(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for tf in values:
            normalized = tf.strip().lower()
            timeframe_to_timedelta(normalized)
            if normalized not in seen:
                seen.add(normalized)
                cleaned.append(normalized)
        if not cleaned:
            raise ValueError("Timeframe list must not be empty.")
        return cleaned

    @model_validator(mode="after")
    def _validate_bar_windows(self) -> StrategyConfig:
        if self.setup_a_double_min_bars > self.setup_a_double_max_bars:
            raise ValueError("setup_a_double_min_bars must be <= setup_a_double_max_bars.")
        if self.setup_b_retest_min_bars > self.setup_b_retest_max_bars:
            raise ValueError("setup_b_retest_min_bars must be <= setup_b_retest_max_bars.")
        return self


class RiskConfig(BaseModel):
    """Phase 2 deterministic SL, TP, net R:R, and fixed-fractional position sizing config."""

    risk_per_trade_pct: float = Field(default=0.01, gt=0.0, le=0.10)
    reduced_risk_multiplier: float = Field(default=0.50, gt=0.0, le=1.0)
    sl_band_atr_buffer: float = Field(default=0.30, ge=0.0)
    sl_swing_atr_buffer: float = Field(default=0.15, ge=0.0)
    min_sl_pct_ltf: float = Field(default=0.0035, gt=0.0, le=0.25)
    min_sl_pct_htf: float = Field(default=0.0050, gt=0.0, le=0.25)
    est_round_trip_cost_pct: float = Field(default=0.0012, ge=0.0, le=0.05)
    min_net_rr_tp1: float = Field(default=1.50, gt=0.0)
    min_net_rr_tp2: float = Field(default=2.00, gt=0.0)
    wide_band_min_net_rr_tp2: float = Field(default=2.50, gt=0.0)
    tp2_fallback_r: float = Field(default=3.00, gt=0.0)
    max_leverage: float = Field(default=10.0, gt=0.0, le=100.0)
    default_equity_usd: float = Field(default=10_000.0, gt=0.0)

    def min_sl_pct_for_timeframe(self, timeframe: str) -> float:
        """Return minimum allowed SL distance fraction for the given timeframe group."""
        tf_ms = timeframe_to_ms(timeframe)
        if tf_ms <= timeframe_to_ms("15m"):
            return self.min_sl_pct_ltf
        return self.min_sl_pct_htf

    @model_validator(mode="after")
    def _validate_rr_order(self) -> RiskConfig:
        if self.min_net_rr_tp2 < self.min_net_rr_tp1:
            raise ValueError("min_net_rr_tp2 must be >= min_net_rr_tp1.")
        if self.wide_band_min_net_rr_tp2 < self.min_net_rr_tp2:
            raise ValueError("wide_band_min_net_rr_tp2 must be >= min_net_rr_tp2.")
        return self


class BacktestConfig(BaseModel):
    """Phase 3 deterministic event-driven backtester configuration."""

    initial_equity_usd: float = Field(default=10_000.0, gt=0.0)
    taker_fee_pct: float = Field(default=0.0005, ge=0.0, le=0.05)
    maker_fee_pct: float = Field(default=0.0002, ge=0.0, le=0.05)
    slippage_pct: float = Field(default=0.0002, ge=0.0, le=0.05)
    tp1_partial_pct: float = Field(default=0.50, gt=0.0, lt=1.0)
    breakeven_fee_buffer_pct: float = Field(default=0.0012, ge=0.0, le=0.05)
    runner_band_invalidation_exit: bool = True
    max_concurrent_positions_per_symbol_tf: int = Field(default=1, ge=1)
    oos_split_ratio: float = Field(default=0.30, gt=0.0, lt=1.0)
    limit_order_ttl_bars: int = Field(default=2, ge=1, le=20)


DEFAULT_HISTORY_TARGET_BARS: dict[str, int] = {
    "5m": 17_280,
    "15m": 17_280,
    "1h": 8_760,
    "4h": 4_380,
    "1d": 1_095,
    "1w": 2_000,
}

DEFAULT_RESEARCH_BASKET_SYMBOLS: list[str] = [
    "BTC/USDT:USDT",
    "ETH/USDT:USDT",
    "SOL/USDT:USDT",
    "BNB/USDT:USDT",
    "XRP/USDT:USDT",
    "LINK/USDT:USDT",
    "AVAX/USDT:USDT",
]

DEFAULT_RESEARCH_BASKET_TIMEFRAMES: list[str] = ["4h", "1d"]

DEFAULT_RESEARCH_BASKET_TARGET_BARS: dict[str, int] = {
    "4h": 8_760,
    "1d": 1_660,
}


class ResearchBasketConfig(BaseModel):
    """Isolated multi-asset perpetual basket configuration for Track 1A research."""

    symbols: list[str] = Field(
        default_factory=lambda: list(DEFAULT_RESEARCH_BASKET_SYMBOLS),
        min_length=1,
    )
    timeframes: list[str] = Field(
        default_factory=lambda: list(DEFAULT_RESEARCH_BASKET_TIMEFRAMES),
        min_length=1,
    )
    history_target_bars: dict[str, int] = Field(
        default_factory=lambda: dict(DEFAULT_RESEARCH_BASKET_TARGET_BARS)
    )

    @field_validator("symbols")
    @classmethod
    def _validate_symbols(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for sym in values:
            s = sym.strip()
            if not s:
                raise ValueError("Research basket symbol entries must not be empty.")
            if s not in seen:
                seen.add(s)
                cleaned.append(s)
        if not cleaned:
            raise ValueError("research_basket.symbols must contain at least one symbol.")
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
            raise ValueError("research_basket.timeframes must contain at least one valid timeframe.")
        return cleaned

    @field_validator("history_target_bars")
    @classmethod
    def _validate_history_target_bars(cls, values: dict[str, int]) -> dict[str, int]:
        cleaned: dict[str, int] = {}
        for tf, target in values.items():
            norm = str(tf).strip().lower()
            timeframe_to_timedelta(norm)
            if int(target) < 1:
                raise ValueError(f"research_basket.history_target_bars[{norm}] must be >= 1.")
            cleaned[norm] = int(target)
        return cleaned

    def target_bars_for_timeframe(self, timeframe: str, fallback: int = 1_000) -> int:
        """Return target closed bar count for a research-basket timeframe."""
        norm = timeframe.strip().lower()
        return self.history_target_bars.get(norm, fallback)


class Track1AConfig(BaseModel):
    """Frozen Phase 5A configuration for autonomous Track 1A (``trend_breakout_v1``)."""

    strategy_id: str = Field(default="trend_breakout_v1", min_length=1)
    timeframe: str = Field(default="1d", min_length=1)
    entry_lookback: int = Field(default=40, ge=2)
    atr_sl_mult: float = Field(default=3.0, gt=0.0)
    macro_ema_period: int = Field(default=200, ge=2)
    exit_mode: Literal["chandelier", "donchian_half"] = Field(default="donchian_half")
    risk_per_trade_pct: float = Field(default=0.01, gt=0.0, le=0.10)
    max_leverage: float = Field(default=10.0, gt=0.0, le=100.0)
    min_sl_pct: float = Field(default=0.005, gt=0.0, le=0.25)
    taker_fee_pct: float = Field(default=0.0005, ge=0.0, le=0.05)
    slippage_pct: float = Field(default=0.0002, ge=0.0, le=0.05)
    initial_equity_usd: float = Field(default=10_000.0, gt=0.0)
    max_concurrent_positions_per_symbol: int = Field(default=1, ge=1, le=1)
    ai_enabled: bool = Field(default=False)
    symbols: list[str] = Field(
        default_factory=lambda: list(DEFAULT_RESEARCH_BASKET_SYMBOLS),
        min_length=1,
    )

    @field_validator("strategy_id")
    @classmethod
    def _validate_strategy_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("track1a.strategy_id must not be empty.")
        return cleaned

    @field_validator("timeframe")
    @classmethod
    def _validate_timeframe(cls, value: str) -> str:
        norm = value.strip().lower()
        timeframe_to_timedelta(norm)
        return norm

    @field_validator("ai_enabled")
    @classmethod
    def _enforce_ai_disabled(cls, value: bool) -> bool:
        if value:
            raise ValueError(
                "AI filter is disabled by design on Track 1A (trend_breakout_v1) "
                "to preserve fat-tail breakout expectancy."
            )
        return value

    @field_validator("symbols")
    @classmethod
    def _validate_symbols(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for sym in values:
            s = sym.strip()
            if not s:
                raise ValueError("track1a.symbols entries must not be empty.")
            if s not in seen:
                seen.add(s)
                cleaned.append(s)
        if not cleaned:
            raise ValueError("track1a.symbols must contain at least one symbol.")
        return cleaned


class PaperTradingConfig(BaseModel):
    """Shared SQLite paper-trading state and ledger configuration."""

    db_path: Path = Field(default=Path("data/state/bot_state.db"))
    busy_timeout_ms: int = Field(default=5_000, ge=100, le=60_000)


class TelegramConfig(BaseModel):
    """Shared Telegram alert notifier configuration (never stores secrets in YAML)."""

    model_config = {"extra": "forbid"}

    enabled: bool = False
    timeout_seconds: float = Field(default=10.0, gt=0.0, le=60.0)
    parse_mode: Literal["HTML", "NONE"] = Field(default="HTML")
    send_heartbeat: bool = True
    send_stop_trailed: bool = True


class Settings(BaseModel):
    """Top-level application settings loaded from config/settings.yaml."""

    exchange_id: str = Field(..., min_length=1)
    symbols: list[str] = Field(..., min_length=1)
    timeframes: list[str] = Field(..., min_length=1)
    warmup_bars: int = Field(default=1_000, ge=200)
    history_target_bars: dict[str, int] = Field(
        default_factory=lambda: dict(DEFAULT_HISTORY_TARGET_BARS)
    )
    data_dir: Path = Field(default=Path("data/parquet"))
    exchange_options: ExchangeOptions = Field(default_factory=ExchangeOptions)
    strategy: StrategyConfig = Field(default_factory=StrategyConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    backtest: BacktestConfig = Field(default_factory=BacktestConfig)
    research_basket: ResearchBasketConfig = Field(default_factory=ResearchBasketConfig)
    track1a: Track1AConfig = Field(default_factory=Track1AConfig)
    paper_trading: PaperTradingConfig = Field(default_factory=PaperTradingConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)

    @field_validator("history_target_bars")
    @classmethod
    def _validate_history_target_bars(cls, values: dict[str, int]) -> dict[str, int]:
        cleaned: dict[str, int] = {}
        for tf, target in values.items():
            norm = str(tf).strip().lower()
            timeframe_to_timedelta(norm)
            if int(target) < 1:
                raise ValueError(f"history_target_bars[{norm}] must be >= 1.")
            cleaned[norm] = int(target)
        return cleaned

    def target_bars_for_timeframe(self, timeframe: str, extended: bool = False) -> int:
        """Return target closed bar count for a timeframe (warmup vs. extended profile)."""
        if not extended:
            return self.warmup_bars
        norm = timeframe.strip().lower()
        return self.history_target_bars.get(norm, self.warmup_bars)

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

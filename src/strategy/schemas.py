"""Pydantic v2 schemas for deterministic Phase 2 trade signals and state machine."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class Direction(StrEnum):
    """Trade direction."""

    LONG = "LONG"
    SHORT = "SHORT"

    @property
    def sign(self) -> int:
        return 1 if self is Direction.LONG else -1


class SignalState(StrEnum):
    """Signal lifecycle states per SPEC.md Section 5.6."""

    EARLY_WARNING = "EARLY_WARNING"
    POTENTIAL = "POTENTIAL"
    CONFIRMED = "CONFIRMED"
    INVALIDATED = "INVALIDATED"


class SetupType(StrEnum):
    """Deterministic setup classification."""

    A_SINGLE = "A_SINGLE"
    A_DOUBLE = "A_DOUBLE"
    B_BREAK_RETEST = "B_BREAK_RETEST"
    C_5M_FALLBACK = "C_5M_FALLBACK"


class SetupTier(StrEnum):
    """Deterministic setup quality tier."""

    A_PLUS = "A_PLUS"
    STANDARD = "STANDARD"
    SEMI_RISKY = "SEMI_RISKY"


def format_signal_id(
    symbol: str,
    entry_tf: str,
    direction: Direction | str,
    timestamp_utc: datetime,
) -> str:
    """Build deterministic ``signal_id`` matching SPEC.md Section 8.

    Example: ``("BTC/USDT:USDT", "15m", Direction.LONG, 2026-11-26T12:00Z)``
    -> ``"BTCUSDT_15M_LONG_20261126T1200"``.
    """
    base_pair = symbol.split(":", maxsplit=1)[0]
    compact_symbol = re.sub(r"[^A-Za-z0-9]+", "", base_pair).upper()
    if not compact_symbol:
        raise ValueError(f"Cannot build signal_id from empty symbol: '{symbol}'")

    tf_upper = entry_tf.strip().upper()
    dir_val = Direction(direction).value
    ts = timestamp_utc
    if ts.tzinfo is None:
        raise ValueError("timestamp_utc must be timezone-aware (UTC).")
    ts_str = ts.astimezone(UTC).strftime("%Y%m%dT%H%M")
    return f"{compact_symbol}_{tf_upper}_{dir_val}_{ts_str}"


class TradeSignal(BaseModel):
    """Strictly typed output emitted by the deterministic Phase 2 Strategy Engine."""

    signal_id: str = Field(..., min_length=1)
    timestamp_utc: datetime
    symbol: str = Field(..., min_length=1)
    entry_tf: str = Field(..., min_length=1)
    setup_type: SetupType
    direction: Direction
    tier: SetupTier
    state: SignalState
    entry_price: float = Field(..., gt=0.0)
    sl_price: float = Field(..., gt=0.0)
    tp1_price: float = Field(..., gt=0.0)
    tp2_price: float = Field(..., gt=0.0)
    net_rr_tp1: float
    net_rr_tp2: float
    effective_risk_pct: float = Field(..., ge=0.0, le=1.0)
    position_notional_usd: float = Field(..., ge=0.0)
    wide_band_caution: bool
    htf_confluence_score: float = Field(..., ge=0.0, le=100.0)
    veto_reasons: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

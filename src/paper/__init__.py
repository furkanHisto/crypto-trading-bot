"""Deterministic paper-trading execution runners isolated by ``strategy_id``."""

from src.paper.track1a_runner import (
    FILL_SOURCE_NEXT_BAR_OPEN,
    FILL_SOURCE_SIGNAL_CLOSE_FALLBACK,
    CycleResult,
    format_portfolio_status,
    run_track1a_cycle,
)

__all__ = [
    "FILL_SOURCE_NEXT_BAR_OPEN",
    "FILL_SOURCE_SIGNAL_CLOSE_FALLBACK",
    "CycleResult",
    "format_portfolio_status",
    "run_track1a_cycle",
]

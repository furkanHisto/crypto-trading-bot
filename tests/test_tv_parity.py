"""TradingView CSV parity tests (must fail whenever post-warmup relative error >= 1e-4)."""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from scripts.verify_tv_parity import DEFAULT_MAX_REL_ERROR, verify_tv_csv_parity


def _pine_reference_csv(path: Path, n_bars: int = 600) -> Path:
    """Generate a deterministic TradingView-style CSV using exact Pine Script v5 equations."""
    rng = np.random.default_rng(42)
    returns = rng.normal(loc=0.0005, scale=0.015, size=n_bars)
    closes = 50_000.0 * np.exp(np.cumsum(returns))

    def _exact_pine_ema(vals: np.ndarray, length: int) -> np.ndarray:
        out = np.full(len(vals), np.nan, dtype=np.float64)
        alpha = 2.0 / (length + 1.0)
        ema = float(np.mean(vals[:length]))
        out[length - 1] = ema
        for i in range(length, len(vals)):
            ema = alpha * vals[i] + (1.0 - alpha) * ema
            out[i] = ema
        return out

    def _exact_pine_sma(vals: np.ndarray, length: int) -> np.ndarray:
        out = np.full(len(vals), np.nan, dtype=np.float64)
        for i in range(length - 1, len(vals)):
            out[i] = float(np.mean(vals[i - length + 1 : i + 1]))
        return out

    timestamps = pd.date_range("2025-01-01", periods=n_bars, freq="1h", tz="UTC")
    df = pd.DataFrame(
        {
            "time": [t.isoformat() for t in timestamps],
            "close": closes,
            "EMA": _exact_pine_ema(closes, 34),
            "SMA": _exact_pine_sma(closes, 21),
            "EMA200": _exact_pine_ema(closes, 200),
        }
    )
    df.to_csv(path, index=False)
    return path


def test_tv_parity_passes_within_threshold(tmp_path: Path) -> None:
    """Parity check passes when relative error after warmup is strictly < 1e-4 (0.01%)."""
    csv_path = _pine_reference_csv(tmp_path / "tv_reference.csv", n_bars=600)
    report = verify_tv_csv_parity(
        csv_path=csv_path,
        warmup_bars=300,
        max_rel_error=DEFAULT_MAX_REL_ERROR,
    )
    assert report.passed
    for key in ("ema_34", "sma_21", "ema_200"):
        assert report.metrics[key].passed
        assert report.metrics[key].compared_rows == 300
        assert report.metrics[key].max_rel_error < 1e-4


@pytest.mark.parametrize("target_col,indicator_key", [("EMA", "ema_34"), ("SMA", "sma_21"), ("EMA200", "ema_200")])
def test_tv_parity_fails_at_or_above_1e_4(
    tmp_path: Path,
    target_col: str,
    indicator_key: str,
) -> None:
    """Parity test MUST fail as soon as relative error after warmup reaches >= 1e-4 (0.01%)."""
    csv_path = _pine_reference_csv(tmp_path / f"tv_drift_{indicator_key}.csv", n_bars=600)
    df = pd.read_csv(csv_path)

    # Inject an exact 1.05e-4 (0.0105%) relative error on a single post-warmup bar.
    df.loc[450, target_col] = df.loc[450, target_col] * (1.0 + 1.05e-4)
    df.to_csv(csv_path, index=False)

    report = verify_tv_csv_parity(
        csv_path=csv_path,
        warmup_bars=300,
        max_rel_error=DEFAULT_MAX_REL_ERROR,
    )
    assert not report.passed
    assert not report.metrics[indicator_key].passed
    assert report.metrics[indicator_key].max_rel_error >= 1e-4


def test_optional_user_exported_tv_csv_parity() -> None:
    """If TV_PARITY_CSV env var points to an exported TradingView CSV, enforce < 1e-4 parity."""
    env_csv = os.getenv("TV_PARITY_CSV", "").strip()
    if not env_csv:
        pytest.skip("Set TV_PARITY_CSV=<path-to-tv-export.csv> to verify against live TradingView CSV.")

    report = verify_tv_csv_parity(
        csv_path=env_csv,
        warmup_bars=300,
        max_rel_error=DEFAULT_MAX_REL_ERROR,
    )
    assert report.passed, (
        f"TradingView parity failed on {env_csv}: "
        + ", ".join(
            f"{k}={m.max_rel_error:.6e}" for k, m in report.metrics.items()
        )
    )

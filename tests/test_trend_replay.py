"""Tests for the paper replay of the daily trend strategy (src/paper/trend_replay.py)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.paper.trend_replay import DAY_MS, DAY_NS, TrendParams, build_ledger, replay_symbol

P = TrendParams(n=10, k=3.0, ema=20)
NO_FUNDING = pd.DataFrame({"time": pd.Series(dtype="int64"), "rate": pd.Series(dtype="float64")})


def candles(closes: list[float], wick: float = 0.5) -> pd.DataFrame:
    c = np.asarray(closes, dtype=float)
    o = np.concatenate([[c[0]], c[:-1]])
    return pd.DataFrame(
        {
            "open_time": np.arange(len(c), dtype=np.int64) * DAY_MS,
            "open": o,
            "high": np.maximum(o, c) + wick,
            "low": np.minimum(o, c) - wick,
            "close": c,
            "volume": 1.0,
        }
    )


def random_walk(n: int = 500, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    return candles(list(100 * np.exp(np.cumsum(rng.normal(0, 0.03, n)))), wick=0.8)


FLAT_THEN_UP = [100.0] * 30 + [104.0, 106.0, 108.0, 110.0, 112.0]


def test_long_enters_at_next_open_with_stop_three_atr_below_signal_close():
    df = candles(FLAT_THEN_UP)
    r = replay_symbol("T", df, NO_FUNDING, P, 0)
    pos = r.position
    assert pos is not None and pos["dir"] == 1 and r.trades == []
    assert pos["signal_day"].value == 30 * DAY_NS  # first close above the 10-day high
    assert pos["entry_time"].value == 31 * DAY_NS
    assert pos["entry"] == pytest.approx(104.0 * (1 + P.slippage))  # open of day 31
    h, lo, c = (df[x].to_numpy() for x in ("high", "low", "close"))
    tr = np.maximum(h - lo, np.maximum(np.abs(h - np.roll(c, 1)), np.abs(lo - np.roll(c, 1))))
    tr[0] = h[0] - lo[0]
    atr = pd.Series(tr).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
    assert pos["initial_stop"] == pytest.approx(104.0 - 3 * atr[30])


def test_signal_on_last_candle_is_pending_not_a_position():
    r = replay_symbol("T", candles(FLAT_THEN_UP[:31]), NO_FUNDING, P, 0)
    assert r.position is None and r.trades == []
    assert r.pending["dir"] == 1 and r.pending["entry_day"].value == 31 * DAY_NS


def test_nothing_before_start_date():
    df = candles(FLAT_THEN_UP)
    late = replay_symbol("T", df, NO_FUNDING, P, 40 * DAY_NS)
    assert late.position is None and late.pending is None and late.trades == []
    # Start on day 33: the signal of day 32 (entry at the open of day 33) is the first one.
    r = replay_symbol("T", df, NO_FUNDING, P, 33 * DAY_NS)
    assert r.position["entry_time"].value == 33 * DAY_NS


def test_trailing_stop_closes_trade_and_costs_are_charged():
    closes = FLAT_THEN_UP + [114.0, 116.0, 118.0, 120.0, 122.0, 124.0, 100.0, 100.0]
    r = replay_symbol("T", candles(closes), NO_FUNDING, P, 0)
    assert len(r.trades) == 1 and r.position is None
    t = r.trades[0]
    assert t["reason"] == "TRAIL"
    assert t["r_net"] == pytest.approx(t["r_gross"] - t["cost_r"])
    assert t["cost_r"] > 0


def test_no_look_ahead_closed_trades_are_a_prefix():
    df = random_walk()
    full = replay_symbol("T", df, NO_FUNDING, P, 0).trades
    part = replay_symbol("T", df.iloc[:350].reset_index(drop=True), NO_FUNDING, P, 0).trades
    assert len(full) > len(part) > 3
    for a, b in zip(part, full, strict=False):
        assert a["entry_time"] == b["entry_time"] and a["r_net"] == pytest.approx(b["r_net"])


def test_missing_day_skips_the_coin_with_a_warning():
    df = random_walk().drop(index=200).reset_index(drop=True)
    r = replay_symbol("T", df, NO_FUNDING, P, 0)
    assert r.trades == [] and r.position is None and len(r.warnings) == 1


def test_ledger_sizes_each_trade_on_realised_equity():
    a = replay_symbol("A", random_walk(seed=1), NO_FUNDING, P, 0)
    b = replay_symbol("B", random_walk(seed=2), NO_FUNDING, P, 0)
    closed, _opened, equity = build_ledger([a, b], 10_000.0, 0.01)
    assert equity == pytest.approx(10_000.0 + closed["pnl_usd"].sum())
    first = closed.sort_values("entry_time").iloc[0]
    assert first["risk_usd"] == pytest.approx(100.0)
    np.testing.assert_allclose(closed["pnl_usd"], closed["r_net"] * closed["risk_usd"])
    # A trade entered after an earlier one closed risks 1% of the new balance.
    later = closed[closed["entry_time"].map(lambda t: t.value) > closed["exit_ns"].min()].iloc[0]
    before = closed[closed["exit_ns"] <= later["entry_time"].value]["pnl_usd"].sum()
    assert later["risk_usd"] == pytest.approx((10_000.0 + before) * 0.01)

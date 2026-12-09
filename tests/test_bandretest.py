"""Tests for the band-retest strategy (src/bandretest)."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from src.bandretest.engine import Params, run_stream, symbol_from_5m
from src.bandretest.levels import find_pivots, find_swings, weekly_touch_zones, weekly_zones

FIVE_MIN_MS = 300_000
# No filters / targets so a test isolates the entry and stop logic.
PLAIN = replace(Params(), htf_inside_filter=False, zone_filter=False, min_rr=0.0)


def make_5m(closes_15m: list[float], overrides: dict[int, dict] | None = None) -> pd.DataFrame:
    """Three flat 5m candles per 15m close; ``overrides[i]`` sets high/low of 15m candle ``i``.

    The override is applied to the middle 5m candle so the 15m candle gets that wick.
    """
    rows = []
    prev = closes_15m[0]
    for i, c in enumerate(closes_15m):
        ov = (overrides or {}).get(i, {})
        for k in range(3):
            o = prev if k == 0 else c
            hi, lo = max(o, c), min(o, c)
            if k == 1:
                hi, lo = max(hi, ov.get("high", hi)), min(lo, ov.get("low", lo))
            rows.append(
                {
                    "open_time": (i * 3 + k) * FIVE_MIN_MS,
                    "open": o,
                    "high": hi,
                    "low": lo,
                    "close": c,
                    "volume": 1.0,
                }
            )
        prev = c
    return pd.DataFrame(rows)


def base_path() -> list[float]:
    """40 flat candles, a dip below the band, then a breakout above it that holds."""
    return [100.0] * 40 + [97.0] * 6 + [103.0] * 4


def run(closes, overrides=None, params=PLAIN):
    sd = symbol_from_5m("TEST", make_5m(closes, overrides))
    trades, stats = run_stream(sd, "15m", params)
    return sd, trades, stats


def test_no_entry_on_breakout_candle_and_none_without_retest():
    _, trades, _ = run(base_path() + [103.0] * 5)
    assert trades == []


def test_retest_long_fills_at_band_edge_of_last_closed_candle():
    closes = base_path() + [103.0]
    j = len(closes) - 1  # this candle wicks down into the band
    sd, trades, _ = run(closes, {j: {"low": 99.0}})
    e = sd.tfs["15m"]
    assert len(trades) == 1
    t = trades[0]
    assert t["dir"] == 1
    assert t["entry"] == pytest.approx(e.upper[j - 1])  # band of the previous, closed candle
    assert t["retest_no"] == 1
    expected_sl = max(e.lower[j - 1] * (1 - PLAIN.sl_buffer_pct), t["entry"] * (1 - PLAIN.sl_max_pct))
    assert t["sl"] == pytest.approx(expected_sl)


CLOSE_STRICT = replace(PLAIN, entry_mode="close", confirm_max_bars=0)
INSIDE_CLOSE = 99.8  # a close at this price lands inside the band right after base_path()


def test_close_strict_enters_at_next_open_after_wick_that_closes_outside():
    closes = base_path() + [103.0, 103.0]
    j = len(closes) - 2  # wicks into the band, closes back above it
    sd, trades, _ = run(closes, {j: {"low": 99.0}}, CLOSE_STRICT)
    assert len(trades) == 1
    assert trades[0]["entry"] == pytest.approx(103.0)
    assert trades[0]["entry_ns"] == sd.tfs["15m"].open_ns[j + 1]


def test_close_strict_skips_candle_that_closes_inside_band():
    closes = base_path() + [INSIDE_CLOSE, 103.0, 103.0]
    j = len(closes) - 3
    sd, trades, _ = run(closes, params=CLOSE_STRICT)
    e = sd.tfs["15m"]
    assert e.lower[j] <= INSIDE_CLOSE <= e.upper[j]
    assert trades == []
    _, touch_trades, _ = run(closes)  # the touch bot does take it
    assert len(touch_trades) == 1


def test_inside_close_voids_setup_and_next_close_outside_is_new_breakout():
    closes = base_path() + [INSIDE_CLOSE, 103.0, 103.0, 103.0]
    j = len(closes) - 4
    wicks = {j: {"low": 99.0}, j + 3: {"low": 99.0}}  # first trade is stopped at once
    _, plain, _ = run(closes, wicks)
    _, void, _ = run(closes, wicks, replace(PLAIN, inside_close_voids=True))
    assert [t["retest_no"] for t in plain] == [1, 2]
    assert [t["retest_no"] for t in void] == [1, 1]  # count restarts after the new breakout


def test_close_in_band_ignores_wick_and_enters_after_close_inside():
    close_in = replace(PLAIN, entry_mode="close_in")
    closes = base_path() + [103.0, 103.0, 103.0]
    _, trades, _ = run(closes, {len(closes) - 3: {"low": 99.0}}, close_in)
    assert trades == []

    closes = base_path() + [INSIDE_CLOSE, 103.0]
    j = len(closes) - 2
    sd, trades, _ = run(closes, params=close_in)
    assert len(trades) == 1
    assert trades[0]["dir"] == 1
    assert trades[0]["entry"] == pytest.approx(INSIDE_CLOSE)
    assert trades[0]["entry_ns"] == sd.tfs["15m"].open_ns[j + 1]


FULL_CANDLE = replace(PLAIN, breakout_mode="full_candle")
FULL_BODY = replace(PLAIN, breakout_mode="full_body")
CROSS = 46  # candle of base_path() that crosses the band from below and closes above it


def test_full_candle_breakout_ignores_crossing_candle_and_touching_candle():
    closes = base_path() + [103.0]
    wicks = {CROSS + 1: {"low": 99.0}, CROSS + 4: {"low": 99.0}}
    sd, close_trades, close_stats = run(closes, wicks)
    e = sd.tfs["15m"]
    assert close_stats["breakouts"] == [(CROSS, 1)]
    assert [t["retest_no"] for t in close_trades] == [1, 2]  # trades the candle after the cross

    _, trades, stats = run(closes, wicks, FULL_CANDLE)
    assert stats["breakouts"] == [(CROSS + 2, 1)]  # first candle wholly above the band
    assert len(trades) == 1
    assert trades[0]["retest_no"] == 1
    assert trades[0]["entry_ns"] >= e.open_ns[CROSS + 4]


def test_full_body_breakout_allows_a_wick_into_the_band():
    closes = base_path() + [103.0]
    wicks = {CROSS + 1: {"low": 99.0}}
    _, _, stats = run(closes, wicks, FULL_BODY)
    assert stats["breakouts"] == [(CROSS + 1, 1)]


def test_full_candle_close_on_wrong_side_ends_setup_until_new_whole_candle():
    # Confirmed up, then a close below the band, then one candle crossing back up and a wick.
    closes = base_path() + [97.0, 103.0, 103.0]
    wicks = {len(closes) - 1: {"low": 99.0}}
    sd, close_trades, _ = run(closes, wicks)
    last = sd.tfs["15m"].open_ns[len(closes) - 1]
    assert any(t["entry_ns"] >= last for t in close_trades)

    _, trades, stats = run(closes, wicks, FULL_CANDLE)
    assert stats["breakouts"] == [(CROSS + 1, 1)]
    assert not any(t["entry_ns"] >= last for t in trades)


def _retest_then(path_after: list[float]) -> tuple[list[float], dict]:
    """Breakout, a retest wick that does not reach the stop, then ``path_after``."""
    closes = base_path() + [103.0] + path_after
    return closes, {CROSS + 4: {"low": 99.9}}


def test_fixed_take_profit_closes_whole_trade_at_cap():
    closes, wicks = _retest_then([104.0, 104.0])
    _, trades, _ = run(closes, wicks, replace(PLAIN, tp_r_cap=1.0))
    t = trades[0]
    assert t["reason"] == "TP"
    assert t["target"] == pytest.approx(t["entry"] + (t["entry"] - t["sl"]))
    assert t["r_gross"] == pytest.approx(1.0)


def test_partial_at_one_r_locks_half_when_price_returns_to_entry():
    # Up to well past +1R, then all the way back down through the entry.
    closes, wicks = _retest_then([104.0, 90.0])
    _, plain, _ = run(closes, wicks, replace(PLAIN, trail_band=False))
    _, part, _ = run(closes, wicks, replace(PLAIN, trail_band=False, partial_r=1.0))
    assert plain[0]["reason"] == "BE"
    assert plain[0]["r_gross"] == pytest.approx(0.0)
    assert part[0]["reason"] == "BE"
    assert part[0]["r_gross"] == pytest.approx(0.5)


def test_two_step_takes_half_at_target_and_runner_falls_back_to_entry():
    closes, wicks = _retest_then([104.0, 90.0])
    two = replace(PLAIN, trail_band=False, tp_r_cap=1.0, two_step=True)
    sd = symbol_from_5m("TEST", make_5m(closes, wicks))
    trades, _ = run_stream(sd, "15m", two, record=True)
    t = trades[0]
    assert t["reason"] == "BE"  # the runner, stopped at the entry
    assert t["r_gross"] == pytest.approx(0.5)  # +1R on half, 0R on the other half
    assert [fr for _, _, fr in t["exits"]] == [0.5, 0.5]
    assert t["exits"][0][1] == pytest.approx(t["target"])
    assert t["exits"][1][1] == pytest.approx(t["entry"])


def test_runner_lock_keeps_half_of_the_way_to_the_target_for_the_runner():
    closes, wicks = _retest_then([104.0, 90.0])
    two = replace(PLAIN, trail_band=False, tp_r_cap=1.0, two_step=True, runner_lock=0.5)
    sd = symbol_from_5m("TEST", make_5m(closes, wicks))
    t = run_stream(sd, "15m", two, record=True)[0][0]
    assert t["reason"] == "LOCK"
    assert t["exits"][1][1] == pytest.approx((t["entry"] + t["target"]) / 2)
    assert t["r_gross"] == pytest.approx(0.75)  # +1R on half, +0.5R on the other half


def test_runner_trail_tight_follows_the_entry_band_like_the_first_half():
    closes, wicks = _retest_then([104.0] * 30 + [90.0])
    wide = replace(PLAIN, two_step=True, two_step_tp=False)
    sd = symbol_from_5m("TEST", make_5m(closes, wicks))
    a = run_stream(sd, "15m", wide, record=True)[0][0]
    b = run_stream(sd, "15m", replace(wide, runner_trail="tight"), record=True)[0][0]
    assert b["exits"][0][1] == pytest.approx(b["exits"][1][1])  # both halves share one stop
    assert b["exits"][1][1] >= a["exits"][1][1]  # never looser than the wide trail
    assert b["exits"][0][1] == pytest.approx(a["exits"][0][1])  # first half unchanged


def test_two_step_initial_stop_closes_whole_position():
    closes, wicks = _retest_then([90.0])
    _, trades, _ = run(closes, wicks, replace(PLAIN, two_step=True, be_trigger_r=1e9))
    assert trades[0]["reason"] == "SL"
    assert trades[0]["r_gross"] == pytest.approx(-1.0)


def test_two_step_runner_open_at_end_of_data_closes_at_last_price():
    closes, wicks = _retest_then([104.0, 105.0])
    two = replace(PLAIN, trail_band=False, tp_r_cap=1.0, two_step=True)
    sd = symbol_from_5m("TEST", make_5m(closes, wicks))
    trades, _ = run_stream(sd, "15m", two, record=True)
    t = trades[0]
    assert t["reason"] == "EOD"
    assert t["exits"][1][1] == pytest.approx(105.0)
    assert t["exit_ns"] == sd.tfs["5m"].close_ns[-1]


def test_stop_never_further_than_one_percent():
    # A violent swing makes the band several percent wide.
    closes = [100.0] * 40 + [80.0] * 8 + [130.0] * 4 + [130.0]
    j = len(closes) - 1
    sd, trades, _ = run(closes, {j: {"low": 100.0}})
    e = sd.tfs["15m"]
    t = trades[0]
    # The band is wide here (far side more than 1% away), so the cap must bind.
    assert e.lower[j - 1] < t["entry"] * 0.99
    assert t["sl_pct"] == pytest.approx(0.01)


def test_fill_candle_that_also_hits_stop_is_a_full_loss():
    closes = base_path() + [103.0]
    j = len(closes) - 1
    _, trades, _ = run(closes, {j: {"low": 90.0}})  # wick through band AND stop
    t = trades[0]
    assert t["reason"] == "SL"
    assert t["r_gross"] == pytest.approx(-1.0)
    assert t["r_net"] < -1.0  # fees and slippage come on top


def test_retest_after_window_is_ignored():
    closes = base_path() + [103.0] * (PLAIN.retest_window + 2)
    j = len(closes) - 1
    _, trades, _ = run(closes, {j: {"low": 99.0}})
    assert trades == []


def test_retest_window_zero_means_no_limit():
    closes = base_path() + [103.0] * (PLAIN.retest_window + 2)
    j = len(closes) - 1
    sd, trades, _ = run(closes, {j: {"low": 99.0}}, replace(PLAIN, retest_window=0))
    assert len(trades) == 1
    # The trade remembers the breakout it belongs to: the first close above the band.
    assert trades[0]["break_ns"] == sd.tfs["15m"].close_ns[len(base_path()) - 4]


def test_gate_only_allows_the_given_direction_at_the_entry_candle():
    closes = base_path() + [103.0]
    j = len(closes) - 1
    sd = symbol_from_5m("TEST", make_5m(closes, {j: {"low": 99.8}}))
    n = len(sd.tfs["15m"].c)
    for value, expected in ((1, 1), (-1, 0), (0, 0)):
        trades, stats = run_stream(sd, "15m", PLAIN, gate=np.full(n, value))
        assert len(trades) == expected
        assert stats["skip_gate"] == 1 - expected


def test_close_through_band_flips_setup_to_short():
    # Breakout up, then a candle closes below the band: new breakout down, short on retest.
    closes = base_path() + [96.0, 96.0, 96.0]
    j = len(closes) - 1
    sd, trades, _ = run(closes, {j: {"high": 101.5}})
    shorts = [t for t in trades if t["dir"] == -1]
    assert len(shorts) == 1
    assert shorts[0]["entry"] == pytest.approx(sd.tfs["15m"].lower[j - 1])


def test_min_retest_no_skips_the_first_retest_and_takes_the_second():
    closes = base_path() + [INSIDE_CLOSE, 103.0, 103.0, 103.0]
    j = len(closes) - 4
    wicks = {j: {"low": 99.0}, j + 3: {"low": 99.0}}
    _, plain, _ = run(closes, wicks)
    _, second, stats = run(closes, wicks, replace(PLAIN, min_retest_no=2))
    assert [t["retest_no"] for t in second] == [2]
    assert second[0]["entry_ns"] == plain[1]["entry_ns"]
    assert stats["retests"] == 2  # the first retest is still counted, just not traded


def test_daily_entry_timeframe_fills_at_daily_band_edge():
    """Same path as the 15m tests, one close per day: the retest is traded on the daily band."""
    closes = base_path() + [103.0]
    rows = []
    prev = closes[0]
    for day, c in enumerate(closes):
        for k in range(288):
            o = prev if k == 0 else c
            lo = 99.8 if (day == len(closes) - 1 and k == 100) else min(o, c)
            rows.append({"open_time": (day * 288 + k) * FIVE_MIN_MS, "open": o,
                         "high": max(o, c), "low": lo, "close": c, "volume": 1.0})
        prev = c
    sd = symbol_from_5m("TEST", pd.DataFrame(rows))
    trades, _ = run_stream(sd, "1d", replace(PLAIN, sl_max_pct=0.10))
    assert len(trades) == 1
    t = trades[0]
    j = len(closes) - 1
    assert (t["tf"], t["dir"]) == ("1d", 1)
    assert t["entry"] == pytest.approx(sd.tfs["1d"].upper[j - 1])
    assert t["entry_ns"] == (j * 288 + 100) * FIVE_MIN_MS * 1_000_000


def test_new_retest_needs_a_candle_that_does_not_touch():
    closes = base_path() + [103.0, 103.0]
    j = len(closes) - 1
    # Two consecutive touching candles count as one retest.
    _, _, stats = run(closes, {j - 1: {"low": 99.8}, j: {"low": 99.8}})
    assert stats["retests"] == 1


def test_costs_match_fee_schedule():
    closes = base_path() + [103.0] + [106.0] * 3
    j = len(base_path())
    p = replace(PLAIN, be_trigger_r=1e9)
    _, trades, _ = run(closes, {j: {"low": 99.8}}, p)
    t = trades[0]
    # No target available in this synthetic series, so the trade runs to end of data.
    assert t["reason"] == "EOD"
    dist = t["entry"] - t["sl"]
    gross = (t["exit_price"] - t["entry"]) / dist
    cost = (t["entry"] * p.maker_fee + t["exit_price"] * (p.taker_fee + p.slippage)) / dist
    assert t["r_gross"] == pytest.approx(gross)
    assert t["r_net"] == pytest.approx(gross - cost)


_SL2 = {"sl_min_pct": 0.02, "sl_max_pct": 0.02}
LOOKAHEAD_CASES = {
    "plain": PLAIN,
    "close_entry": replace(PLAIN, entry_mode="close", confirm_max_bars=0),
    "full_candle": replace(PLAIN, breakout_mode="full_candle"),
    "two_step": replace(PLAIN, breakout_mode="full_candle", two_step=True, **_SL2),
    "structural": replace(PLAIN, breakout_mode="full_candle", exit_policy="structural", **_SL2),
    "all_filters": replace(
        Params(), breakout_mode="full_candle", two_step=True, zone_touch=True,
        zone_flip_filter=True, **_SL2,
    ),
}


@pytest.mark.parametrize("name", list(LOOKAHEAD_CASES))
def test_no_look_ahead_truncating_future_keeps_past_trades(name):
    """Trades closed before a cut-off must be identical with and without the data after it."""
    params = LOOKAHEAD_CASES[name]
    rng = np.random.default_rng(7)
    closes = (100 * np.exp(np.cumsum(rng.normal(0, 0.004, 6000)))).tolist()
    full = make_5m(closes)
    cut = 4000 * 3
    tr_full, _ = run_stream(symbol_from_5m("TEST", full), "15m", params)
    tr_cut, _ = run_stream(symbol_from_5m("TEST", full.iloc[:cut]), "15m", params)
    cut_ns = cut * FIVE_MIN_MS * 1_000_000

    def key(t):
        return (t["entry_ns"], t["dir"], round(t["entry"], 8), round(t["sl"], 8),
                t["exit_ns"], t["reason"], round(t["r_gross"], 8))

    past_full = [key(t) for t in tr_full if t["exit_ns"] < cut_ns]
    past_cut = [key(t) for t in tr_cut if t["exit_ns"] < cut_ns]
    assert len(past_full) >= 3  # enough trades for the comparison to mean something
    assert past_full == past_cut


def test_pivot_only_visible_after_right_side_confirmation():
    high = np.array([1, 2, 3, 9, 3, 2, 1, 1, 1], dtype=float)
    low = high - 0.5
    close = high - 0.25
    close_ns = (np.arange(len(high)) + 1) * 10
    piv = find_pivots(high, low, close, close_ns, left=2, right=2)
    tops = piv.price[piv.is_high]
    assert tops.tolist() == [9.0]
    assert piv.active_from_ns[piv.is_high][0] == close_ns[3 + 2]
    assert piv.active(close_ns[4])[0].size == 0  # not yet confirmed


def test_swings_by_size_alternate_and_are_only_visible_after_the_move_away():
    close = np.array([10, 11, 12, 13, 12.5, 11, 9, 8, 8.5, 10.5, 12, 14], dtype=float)
    high, low = close + 0.2, close - 0.2
    close_ns = (np.arange(len(close)) + 1) * 10
    atr = np.full(len(close), 1.0)
    sw = find_swings(high, low, close, close_ns, atr, 2.0, expire_on_break=False)
    assert sw.price.tolist() == [9.8, 13.2, 7.8]
    assert sw.is_high.tolist() == [False, True, False]
    # Top at candle 3: confirmed by the first close 2 ATR below it (candle 5, close 11).
    assert sw.active_from_ns.tolist() == [close_ns[2], close_ns[5], close_ns[9]]
    # Cutting off the future does not change what was already visible.
    cut = find_swings(high[:8], low[:8], close[:8], close_ns[:8], atr[:8], 2.0, expire_on_break=False)
    assert cut.price.tolist() == [9.8, 13.2]
    assert cut.active_from_ns.tolist() == [close_ns[2], close_ns[5]]


def test_weekly_zone_needs_two_touches_and_is_causal():
    high = np.array([1, 2, 10, 2, 1, 2, 10.1, 2, 1, 1], dtype=float)
    low = high - 0.5
    close = high - 0.25
    close_ns = (np.arange(len(high)) + 1) * 10
    piv = find_pivots(high, low, close, close_ns, left=2, right=2, expire_on_break=False)
    zones = weekly_zones(piv, half_width_pct=0.0, cluster_pct=0.02, min_touches=2)
    lo_before, _ = zones.active(close_ns[7])  # second top not yet confirmed
    lo_after, hi_after = zones.active(close_ns[8])
    assert not any(abs(v - 10.0) < 0.2 for v in lo_before)
    assert any(abs(a - 10.0) < 1e-9 and abs(b - 10.1) < 1e-9 for a, b in zip(lo_after, hi_after))


def test_weekly_touch_zone_needs_no_pivot_is_causal_and_expires():
    week = 7 * 24 * 3600 * 10**9
    # Week 1 spikes to 80, week 2 turns at 100.0, week 8 turns at 100.1: same level.
    low = np.array([120.0, 80.0, 100.0, 110.0, 115.0, 118.0, 116.0, 112.0, 100.1, 105.0])
    high = low + np.array([30.0, 31.0, 32.5, 33.0, 34.5, 36.0, 37.5, 39.0, 41.0, 43.0])
    close_ns = (np.arange(len(low), dtype=np.int64) + 1) * week
    z = weekly_touch_zones(high, low, close_ns, 0.0025, 4, 52, 26, 0.005)
    assert len(z.low) == 1
    assert z.low[0] == pytest.approx(100.0 * 0.995)
    assert z.high[0] == pytest.approx(100.1 * 1.005)
    assert z.active_from_ns[0] == close_ns[8]  # only once the second week has closed
    assert z.active(int(close_ns[8]) - 1)[0].size == 0
    assert z.active(int(close_ns[8]))[0].size == 1
    assert z.active(int(close_ns[8]) + 26 * week)[0].size == 0  # expired



def test_structural_exit_break_even_needs_a_close_and_adds_fee_buffer():
    struct = replace(PLAIN, exit_policy="structural", st_partial_r=1e9)
    # A wick far above +1.5R that closes back near the entry must not arm break-even.
    closes, wicks = _retest_then([103.0, 90.0])
    wicks[CROSS + 5] = {"high": 110.0}
    sd = symbol_from_5m("TEST", make_5m(closes, wicks))
    e = sd.tfs["15m"]
    trades, _ = run_stream(sd, "15m", struct, record=True)
    t = trades[0]
    # The entry candle itself closes at 103, more than 1.5R up, so break-even is armed there.
    assert t["reason"] == "BE"
    assert t["exits"][0][1] == pytest.approx(t["entry"] * 1.001)
    assert t["stops"][1][0] == e.close_ns[CROSS + 4]  # moved at the candle close, not before


def test_structural_exit_takes_half_at_partial_and_stop_never_loosens():
    struct = replace(PLAIN, exit_policy="structural")
    closes, wicks = _retest_then([104.0, 105.0, 106.0, 104.5, 107.0, 108.0, 90.0])
    sd = symbol_from_5m("TEST", make_5m(closes, wicks))
    trades, _ = run_stream(sd, "15m", struct, record=True)
    t = trades[0]
    assert t["exits"][0][2] == 0.5
    assert t["exits"][0][1] == pytest.approx(t["entry"] + 2.0 * (t["entry"] - t["sl"]))
    levels = [a for _, a, _ in t["stops"]]
    assert levels == sorted(levels)  # long: the stop only ever moves up
    assert t["r_gross"] > 1.0


def test_target_levels_day_and_swing_only_use_daily_tops_and_bottoms_as_target():
    rng = np.random.default_rng(7)
    closes = (100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.004, 96 * 60)))).tolist()  # 60 days
    sd = symbol_from_5m("TEST", make_5m(closes))
    kinds_all = {t["target_kind"] for t in run_stream(sd, "15m", PLAIN)[0]}
    kinds_day = {t["target_kind"] for t in run_stream(sd, "15m", replace(PLAIN, target_levels="day"))[0]}
    assert kinds_all - {"top_1d", ""}  # normally bands and 4h swings are targets too
    assert "top_1d" in kinds_day
    assert kinds_day <= {"top_1d", ""}
    kinds_swing = {t["target_kind"] for t in run_stream(sd, "15m", replace(PLAIN, target_levels="swing"))[0]}
    assert "swing_1d" in kinds_swing
    assert kinds_swing <= {"swing_1d", ""}


def test_entry_depth_half_fills_in_the_middle_of_the_band_and_ignores_a_shallow_touch():
    closes = base_path() + [103.0, 103.0]
    j = len(closes) - 2
    sd = symbol_from_5m("TEST", make_5m(closes))
    e = sd.tfs["15m"]
    mid = (e.upper[j - 1] + e.lower[j - 1]) / 2
    shallow = {j: {"low": (e.upper[j - 1] + mid) / 2}}  # touches the edge, not the middle
    deep = {j: {"low": mid - 0.01}}
    half = replace(PLAIN, entry_depth=0.5)
    assert len(run(closes, shallow, PLAIN)[1]) == 1
    assert run(closes, shallow, half)[1] == []
    t = run(closes, deep, half)[1][0]
    assert t["entry"] == pytest.approx(mid)
    assert t["sl"] < t["entry"]


def test_peak_trail_follows_the_best_price_and_keeps_profit_when_price_falls_back():
    closes, wicks = _retest_then([104.0, 106.0, 90.0])
    flat = replace(PLAIN, trail_band=False, sl_min_pct=0.02, sl_max_pct=0.02)
    sd = symbol_from_5m("TEST", make_5m(closes, wicks))
    old = run_stream(sd, "15m", flat, record=True)[0][0]
    new = run_stream(sd, "15m", replace(flat, peak_trail_r=1.0), record=True)[0][0]
    dist = old["entry"] - old["sl"]
    assert old["reason"] == "BE" and old["r_gross"] == pytest.approx(0.0)
    assert new["reason"] == "PEAK"
    assert new["exit_price"] == pytest.approx(106.0 - dist)  # 1R behind the highest price
    moves = [s[1] for s in new["stops"]]
    assert moves == sorted(moves)  # the stop never moves backwards


def test_tp_band_stop_puts_the_runner_stop_in_the_middle_of_the_band_after_the_target():
    closes, wicks = _retest_then([104.0] * 30 + [90.0])
    two = replace(PLAIN, trail_band=False, tp_r_cap=1.0, two_step=True)
    sd = symbol_from_5m("TEST", make_5m(closes, wicks))
    e = sd.tfs["15m"]
    old = run_stream(sd, "15m", two, record=True)[0][0]
    new = run_stream(sd, "15m", replace(two, tp_band_stop=0.5), record=True)[0][0]
    last = len(closes) - 2  # last closed candle before the drop
    assert old["reason"] == "BE"  # without the rule the runner falls back to the entry
    assert new["reason"] == "BAND"
    assert new["exits"][0][1] == pytest.approx(new["target"])  # first half unchanged
    assert new["exits"][1][1] == pytest.approx((e.upper[last] + e.lower[last]) / 2)
    assert new["exits"][1][1] > new["entry"]
    runner = [s[2] for s in new["stops"]]
    assert runner == sorted(runner)  # never backwards


LADDER = replace(PLAIN, trail_band=False, sl_min_pct=0.02, sl_max_pct=0.02,
                 ladder_r=(1.0, 2.0), ladder_frac=(0.5, 0.25))


def test_ladder_closes_half_at_1r_a_quarter_at_2r_and_the_rest_at_the_entry_when_price_falls_back():
    closes, wicks = _retest_then([105.0, 90.0])
    sd = symbol_from_5m("TEST", make_5m(closes, wicks))
    t = run_stream(sd, "15m", LADDER, record=True)[0][0]
    dist = t["entry"] - t["sl"]
    assert [fr for _, _, fr in t["exits"]] == [0.5, 0.25, 0.25]
    assert [px for _, px, _ in t["exits"]] == pytest.approx(
        [t["entry"] + dist, t["entry"] + 2 * dist, t["entry"]])
    assert t["reason"] == "BE"
    assert t["r_gross"] == pytest.approx(0.5 * 1 + 0.25 * 2)
    # Both profit-takes are limit orders: only the last quarter pays the taker fee and slippage.
    stop_only = run_stream(sd, "15m", replace(LADDER, ladder_r=(), ladder_frac=()), record=True)[0][0]
    assert t["cost_r"] < stop_only["cost_r"]


def test_ladder_level_beyond_the_target_is_dropped_and_the_target_closes_the_rest():
    closes, wicks = _retest_then([106.0, 106.0])
    sd = symbol_from_5m("TEST", make_5m(closes, wicks))
    t = run_stream(sd, "15m", replace(LADDER, tp_r_cap=1.5), record=True)[0][0]
    dist = t["entry"] - t["sl"]
    assert t["reason"] == "TP"
    assert [fr for _, _, fr in t["exits"]] == [0.5, 0.5]
    assert [px for _, px, _ in t["exits"]] == pytest.approx([t["entry"] + dist, t["entry"] + 1.5 * dist])
    assert t["r_gross"] == pytest.approx(0.5 * 1 + 0.5 * 1.5)


def test_ladder_stop_follows_the_middle_of_the_band_after_the_first_profit_take():
    closes, wicks = _retest_then([104.0] * 30 + [90.0])
    sd = symbol_from_5m("TEST", make_5m(closes, wicks))
    e = sd.tfs["15m"]
    t = run_stream(sd, "15m", replace(LADDER, ladder_r=(1.0, 5.0), tp_band_stop=0.5), record=True)[0][0]
    last = len(closes) - 2
    assert t["reason"] == "BAND"
    assert [fr for _, _, fr in t["exits"]] == [0.5, 0.5]
    assert t["exits"][1][1] == pytest.approx((e.upper[last] + e.lower[last]) / 2)
    moves = [s[1] for s in t["stops"]]
    assert moves == sorted(moves)

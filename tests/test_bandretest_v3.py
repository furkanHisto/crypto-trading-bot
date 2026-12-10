"""Round "v3" of the daily band retest: the breakout fix, the five modules, no look-ahead."""

from __future__ import annotations

import json
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from scripts import run_bandretest_paper as paper
from scripts.research import ablation_1d_v3 as abl
from src.bandretest import filters
from src.bandretest.engine import (
    LONG_BIT,
    SHORT_BIT,
    Params,
    build_tf,
    resample,
    run_stream,
    symbol_from_5m,
)
from src.bandretest.levels import wilder_atr
from src.bandretest.macro_events import load_macro_events, parse_macro_events

DAY_MS = 86_400_000
FIVE_MIN_MS = 300_000
HOUR_MS = 3_600_000
# No filters / targets so a test isolates the entry and stop logic.
PLAIN = replace(Params(), htf_inside_filter=False, zone_filter=False, min_rr=0.0)


def make_daily(closes: list[float], overrides: dict[int, dict] | None = None) -> pd.DataFrame:
    """Three 5m candles at the start of each day; ``overrides[i]`` gives day ``i`` a wick."""
    rows = []
    prev = closes[0]
    for i, c in enumerate(closes):
        ov = (overrides or {}).get(i, {})
        for k in range(3):
            o = prev if k == 0 else c
            hi, lo = max(o, c), min(o, c)
            if k == 1:
                hi, lo = max(hi, ov.get("high", hi)), min(lo, ov.get("low", lo))
            rows.append({"open_time": i * DAY_MS + k * FIVE_MIN_MS, "open": o, "high": hi,
                         "low": lo, "close": c, "volume": 1.0})
        prev = c
    return pd.DataFrame(rows)


# 40 flat days, six days below the band, then day 46 goes from 97 to 103 in one candle: it
# cuts through the band and closes above it. Day 47 is the first day that opens above the band.
CUT_DAY = 46
PATH = [100.0] * 40 + [97.0] * 6 + [103.0] * 8


def run_daily(overrides=None, params=PLAIN, **kw):
    sd = symbol_from_5m("TEST", make_daily(PATH, overrides))
    trades, stats = run_stream(sd, "1d", params, **kw)
    return sd, trades, stats


def day_of(trade: dict) -> int:
    return int(trade["entry_ns"] // 1_000_000 // DAY_MS)


# ----------------------------------------------------------------- the breakout fix on 1d


def test_old_daily_rule_trades_the_retest_right_after_a_candle_that_cuts_through_the_band():
    sd, trades, stats = run_daily({CUT_DAY + 1: {"low": 99.0}})
    e = sd.tfs["1d"]
    assert e.l[CUT_DAY] < e.lower[CUT_DAY] and e.c[CUT_DAY] > e.upper[CUT_DAY]  # it cuts through
    assert stats["breakouts"] == [(CUT_DAY, 1)]
    assert [day_of(t) for t in trades] == [CUT_DAY + 1]  # the fake-out long of the example


def test_fixed_daily_rule_needs_a_whole_candle_beyond_the_band_before_a_retest_counts():
    fixed = replace(PLAIN, breakout_mode="full_candle")
    # The candle that cuts through is no breakout, and neither is the next one that dips back in.
    sd, trades, stats = run_daily({CUT_DAY + 1: {"low": 99.0}}, fixed)
    e = sd.tfs["1d"]
    assert trades == []
    assert stats["breakouts"] == [(CUT_DAY + 2, 1)]  # the first whole candle above the band
    assert e.l[CUT_DAY + 2] > e.upper[CUT_DAY + 2]
    # A retest after that whole candle is traded, at the band of the last closed candle.
    sd, trades, _ = run_daily({CUT_DAY + 1: {"low": 99.0}, CUT_DAY + 3: {"low": 99.0}}, fixed)
    assert [day_of(t) for t in trades] == [CUT_DAY + 3]
    assert trades[0]["entry"] == pytest.approx(sd.tfs["1d"].upper[CUT_DAY + 2])


def test_gap_rule_on_1d_wants_one_more_candle_clear_of_the_band():
    gap = replace(PLAIN, breakout_mode="full_candle", first_retest_needs_gap=True)
    wicks = {CUT_DAY + 1: {"low": 99.0}, CUT_DAY + 3: {"low": 99.0}, CUT_DAY + 5: {"low": 99.0}}
    _, trades, _ = run_daily(wicks, gap)
    # Breakout on day 48; day 49 touches at once (no gap yet), day 50 is clear, day 51 counts.
    assert [day_of(t) for t in trades] == [CUT_DAY + 5]


def test_baseline_is_the_frozen_paper_setup_with_only_the_breakout_rule_changed():
    assert abl.OLD == paper.PARAMS_B
    assert replace(abl.BASE, breakout_mode="close") == abl.OLD
    b = abl.BASE
    assert (b.breakout_mode, b.first_retest_needs_gap, b.sl_min_pct, b.sl_max_pct) == ("full_candle", False, 0.02, 0.10)
    assert (b.two_step, b.runner_trail, b.target_levels, b.tp_band_stop, b.ladder_r) == (True, "wide", "swing", -1.0, ())
    assert abl.ATR_STOP == {"sl_atr_mult": 2.5, "sl_atr_period": 14, "sl_min_pct": 0.015, "sl_max_pct": 0.15}
    assert abl.PRIMARY == ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "ZECUSDT")
    assert len(abl.CONTROL) == 8 and not set(abl.CONTROL) & set(abl.PRIMARY)


# ----------------------------------------------------------------- engine switches

RETEST = {CUT_DAY + 1: {"low": 99.3}}  # touches the band edge without reaching the stop


def test_atr_stop_uses_the_atr_of_the_last_closed_candle_and_respects_the_bounds():
    sd, trades, _ = run_daily(RETEST, replace(PLAIN, sl_atr_mult=2.5, sl_max_pct=0.5))
    e = sd.tfs["1d"]
    atr = wilder_atr(e.h, e.l, e.c, 14)
    t = trades[0]
    assert day_of(t) == CUT_DAY + 1
    assert t["entry"] - t["sl"] == pytest.approx(2.5 * atr[CUT_DAY])  # not the entry day's own ATR
    assert atr[CUT_DAY + 1] != pytest.approx(atr[CUT_DAY])
    _, capped, _ = run_daily(RETEST, replace(PLAIN, sl_atr_mult=2.5, sl_max_pct=0.01))
    assert capped[0]["sl_pct"] == pytest.approx(0.01)
    _, floored, _ = run_daily(RETEST, replace(PLAIN, sl_atr_mult=0.01, sl_min_pct=0.015, sl_max_pct=0.15))
    assert floored[0]["sl_pct"] == pytest.approx(0.015)


def test_veto_blocks_only_the_flagged_direction_on_the_flagged_candle():
    n = len(PATH)
    mask = np.zeros(n, dtype=np.int8)
    mask[CUT_DAY + 1] = SHORT_BIT
    assert len(run_daily(RETEST, veto=mask)[1]) == 1  # a long is not a short
    mask[CUT_DAY + 1] = LONG_BIT
    _, trades, stats = run_daily(RETEST, veto=mask)
    assert trades == [] and stats["skip_veto"] == 1
    mask[:] = 0
    mask[CUT_DAY] = mask[CUT_DAY + 2] = LONG_BIT  # other candles do not matter
    assert len(run_daily(RETEST, veto=mask)[1]) == 1


def test_counter_trade_has_no_runner_half_risk_and_needs_a_target():
    n = len(PATH)
    mask = np.zeros(n, dtype=np.int8)
    mask[CUT_DAY + 1] = LONG_BIT
    two = replace(PLAIN, two_step=True, tp_r_cap=2.0, tp_fixed_only=True, counter_risk_mult=0.5)
    _, normal, _ = run_daily(RETEST, two, record=True)
    _, counter, _ = run_daily(RETEST, two, record=True, counter=mask)
    assert normal[0]["exits"][0][2] == 0.5 and normal[0]["risk_mult"] == 1.0
    assert not normal[0]["counter"] and len(normal[0]["exits"]) == 2  # the runner goes on
    assert [fr for _, _, fr in counter[0]["exits"]] == [1.0]  # everything out at the target
    assert counter[0]["exits"][0][1] == pytest.approx(counter[0]["target"])
    assert counter[0]["counter"] and counter[0]["risk_mult"] == 0.5 and counter[0]["reason"] == "TP"
    # Without a target there is nothing to close the whole position at: no trade.
    _, none, stats = run_daily(RETEST, replace(PLAIN, two_step=True), counter=mask)
    assert none == [] and stats["skip_counter"] == 1


# ----------------------------------------------------------------- filters: meaning


def random_days(seed: int, n: int = 420, vol: float = 0.035, start: float = 100.0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = start * np.exp(np.cumsum(rng.normal(0.0, vol, n)))
    open_ = np.concatenate([[start], close[:-1]])
    high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.02, n))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.02, n))
    return pd.DataFrame({"open_time": np.arange(n) * DAY_MS, "open": open_, "high": high,
                         "low": low, "close": close, "volume": 1.0})


def random_funding(seed: int, n_days: int) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    t = np.arange(n_days * 3) * 8 * HOUR_MS + 7  # a few ms after 00:00, 08:00, 16:00, as on Binance
    return pd.DataFrame({"time": t, "rate": rng.normal(0.0002, 0.0006, len(t))})


class FakeSD:
    """Only what ``funding_mean_8h`` reads from a SymbolData."""

    def __init__(self, funding: pd.DataFrame):
        self.fund_ns = funding["time"].to_numpy(dtype=np.int64) * 1_000_000
        self.fund_cum = np.concatenate([[0.0], np.cumsum(funding["rate"].to_numpy())])


def test_every_filter_reads_the_last_closed_candle_and_nothing_later():
    alt_df, btc_df = random_days(1), random_days(2, start=20000.0)
    fund = random_funding(3, len(alt_df))
    e, btc = build_tf(alt_df, "1d"), build_tf(btc_df, "1d")
    rng = np.random.default_rng(0)
    j = int(rng.integers(250, 400))  # the candle a trade would be opened in; j - 1 is closed

    width = (e.upper - e.lower) / e.c
    wide = width[j - 1] > np.quantile(width[j - 90 : j], 0.75)
    assert filters.band_width_veto(e)[j] == (filters.BOTH if wide else 0)

    pays = fund[fund["time"] <= j * DAY_MS].tail(9)["rate"]  # nine payments up to the close of j - 1
    assert filters.funding_mean_8h(FakeSD(fund), e)[j - 1] == pytest.approx(pays.mean())
    expect = LONG_BIT if pays.mean() > 0.0005 else SHORT_BIT if pays.mean() < -0.0005 else 0
    assert filters.funding_veto(FakeSD(fund), e)[j] == expect

    ratio = pd.Series(alt_df["close"] / btc_df["close"])
    ema, sma = ratio.ewm(span=34, adjust=False).mean(), ratio.rolling(21).mean()
    up, lo = max(ema[j - 1], sma[j - 1]), min(ema[j - 1], sma[j - 1])
    expect = SHORT_BIT if ratio[j - 1] > up else LONG_BIT if ratio[j - 1] < lo else filters.BOTH
    assert filters.ratio_veto(e, btc)[j] == expect

    ema200 = alt_df["close"].ewm(span=200, adjust=False).mean()
    assert filters.ema_regime(e)[j] == (1 if alt_df["close"][j - 1] > ema200[j - 1] else -1)
    assert filters.ema_regime(e)[199] == 0 and filters.ema_regime(e)[200] != 0  # 200 candles first
    assert list(filters.regime_mask(np.array([1, -1, 0]))) == [SHORT_BIT, LONG_BIT, 0]


def all_masks(alt_df, btc_df, fund) -> dict[str, np.ndarray]:
    e, btc = build_tf(alt_df, "1d"), build_tf(btc_df, "1d")
    sd = FakeSD(fund)
    return {
        "band_width": filters.band_width_veto(e),
        "funding": filters.funding_veto(sd, e),
        "ratio": filters.ratio_veto(e, btc),
        "regime": filters.ema_regime(e),
        "atr": np.nan_to_num(wilder_atr(e.h, e.l, e.c, 14), nan=-1.0),
    }


@pytest.mark.parametrize("cut", [205, 260, 333, 419])
def test_cut_off_filters_do_not_change_when_later_data_is_removed_or_altered(cut):
    """The explicit look-ahead test: what a filter says at the open of candle ``cut`` (and
    before) must be the same with all later candles and funding payments cut off or changed."""
    alt_df, btc_df = random_days(11), random_days(12, start=20000.0)
    fund = random_funding(13, len(alt_df))
    full = all_masks(alt_df, btc_df, fund)
    for name, m in full.items():  # the test would prove nothing on filters that never fire
        assert len(set(m[201:].tolist())) > 1, name

    cut_ms = cut * DAY_MS  # open of candle ``cut``: candles 0 .. cut-1 are closed
    short = all_masks(alt_df[:cut], btc_df[:cut], fund[fund["time"] <= cut_ms])
    poisoned_alt, poisoned_btc, poisoned_fund = alt_df.copy(), btc_df.copy(), fund.copy()
    poisoned_alt.loc[cut:, ["open", "high", "low", "close"]] *= 7.0
    poisoned_btc.loc[cut:, ["open", "high", "low", "close"]] *= 0.2
    poisoned_fund.loc[poisoned_fund["time"] > cut_ms, "rate"] = 0.05
    poison = all_masks(poisoned_alt, poisoned_btc, poisoned_fund)
    for name, m in full.items():
        if name == "atr":  # known at a candle's close: candles 0 .. cut-1
            assert np.array_equal(m[:cut], short[name]), name
            assert np.array_equal(m[:cut], poison[name][:cut]), name
        else:  # known at a candle's open: candles 0 .. cut
            assert np.array_equal(m[:cut], short[name]), name
            assert np.array_equal(m[: cut + 1], poison[name][: cut + 1]), name
    assert not np.array_equal(full["atr"], poison["atr"])  # the altered candles do reach later values


# ----------------------------------------------------------------- whole pipeline: cut-off


def random_5m(seed: int, days: int, start: float) -> pd.DataFrame:
    """One candle per hour (on the 5m grid), a random walk with fat days now and then."""
    rng = np.random.default_rng(seed)
    n = days * 24
    step = rng.normal(0.0, 0.007, n) + rng.normal(0.0, 0.03, n) * (rng.random(n) < 0.02)
    close = start * np.exp(np.cumsum(step))
    open_ = np.concatenate([[start], close[:-1]])
    high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.004, n))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.004, n))
    return pd.DataFrame({"open_time": np.arange(n) * HOUR_MS, "open": open_, "high": high,
                         "low": low, "close": close, "volume": 1.0})


KEYS = ("entry_ns", "dir", "entry", "sl", "target", "exit_ns", "reason", "r_net", "risk_mult", "counter")


def pipeline_trades(alt5: pd.DataFrame, btc5: pd.DataFrame, fund: pd.DataFrame, mods) -> list[tuple]:
    sd = symbol_from_5m("ALTUSDT", alt5, fund)
    m = abl.masks(sd, build_tf(resample(btc5, "1d"), "1d"))
    p, veto, counter = abl.build(abl.BASE, mods, m)
    trades, _ = run_stream(sd, "1d", p, veto=veto, counter=counter)
    return [tuple(None if isinstance(t[k], float) and np.isnan(t[k]) else t[k] for k in KEYS) for t in trades]


@pytest.mark.parametrize("mods", [(), ("A",), ("B", "C", "D", "E1"), ("A", "B", "C", "D", "E2")])
def test_cut_off_backtest_makes_the_same_trades_as_the_full_one_up_to_the_cut(mods):
    days, cut_day = 900, 640
    alt5, btc5 = random_5m(21, days, 50.0), random_5m(22, days, 20000.0)
    fund = random_funding(23, days)
    cut_ms = cut_day * DAY_MS
    full = pipeline_trades(alt5, btc5, fund, mods)
    short = pipeline_trades(alt5[alt5["open_time"] < cut_ms], btc5[btc5["open_time"] < cut_ms],
                            fund[fund["time"] <= cut_ms], mods)
    cut_ns = cut_ms * 1_000_000
    done_full = [t for t in full if t[5] <= cut_ns]
    done_short = [t for t in short if t[6] != "EOD"]
    assert len(done_full) >= 8  # enough trades on both sides of the cut for the test to bite
    assert len(full) - len(done_full) >= 3
    assert done_full == done_short
    # A trade still open at the cut was opened the same way; only its end is unknown there.
    assert [t[:5] for t in short if t[6] == "EOD"] == [t[:5] for t in full if t[0] < cut_ns < t[5]]


# ----------------------------------------------------------------- report numbers


def frame(rows: list[tuple]) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=["variant", "symbol", "entry_time", "exit_ns", "r_net", "risk_mult"])
    return abl.prep(df)


def test_report_numbers_weigh_risk_and_measure_drawdown_in_exit_order():
    df = frame([
        ("x", "BTCUSDT", "2021-01-05", 1, 2.0, 1.0),
        ("x", "BTCUSDT", "2021-02-05", 3, -1.0, 1.0),
        ("x", "ETHUSDT", "2021-02-07", 2, -1.0, 0.5),  # half risk: counts as -0.5
        ("x", "ETHUSDT", "2024-03-01", 4, 4.0, 1.0),
    ])
    assert list(df["r"]) == [2.0, -1.0, -0.5, 4.0]
    assert abl.max_drawdown(df) == pytest.approx(1.5)  # +2, then -0.5 and -1
    assert len(abl.pick(df, "x", ("BTCUSDT", "ETHUSDT"), abl.IS)) == 3
    assert len(abl.pick(df, "x", ("BTCUSDT",), abl.OOS)) == 0
    assert abl.month_bootstrap(df) is None  # too few trades for an interval


def test_combination_takes_only_modules_that_raise_in_sample_total_with_and_without_zec():
    def rows(variant: str, btc: float, zec: float) -> list[tuple]:
        return [(variant, "BTCUSDT", "2021-06-01", 1, btc, 1.0), (variant, "ZECUSDT", "2021-06-01", 2, zec, 1.0),
                (variant, "BTCUSDT", "2025-06-01", 3, 100.0 if variant == "+D" else 0.0, 1.0),  # out of sample
                (variant, "ADAUSDT", "2021-06-01", 4, 100.0 if variant == "+C" else 0.0, 1.0)]  # control coin
    data = rows(abl.V_OLD, 0, 0) + rows(abl.V_BASE, 10, 10)
    data += rows("+A", 11, 11)      # better with and without ZEC
    data += rows("+B", 5, 30)       # better only thanks to ZEC
    data += rows("+C", 9, 9)        # only the control coins like it
    data += rows("+D", 10, 10)      # only 2024-2026 likes it
    data += rows("+E1", 12, 12) + rows("+E2", 12, 13)  # both work: the larger total wins
    alone, chosen, totals = abl.select_modules(frame(data))
    assert alone == ["A", "E1", "E2"] and chosen == ["A", "E2"]
    assert totals[abl.V_BASE] == {abl.G_ZEC: 20.0, abl.G_NOZEC: 10.0}


# ----------------------------------------------------------------- macro events


def calendar(events: list[dict]) -> dict:
    return {"version": 1, "rule": {"risk_multiplier": 0.5, "symbols": ["SOLUSDT", "ZECUSDT"]}, "events": events}


def test_macro_template_in_the_repo_is_valid_and_holds_no_events():
    cal = load_macro_events("config/macro_events.json")
    assert cal.events == () and cal.risk_multiplier == 0.5 and cal.symbols == {"SOLUSDT", "ZECUSDT"}
    assert cal.risk_factor("SOLUSDT", pd.Timestamp("2027-01-01", tz="UTC")) == 1.0


def test_macro_event_halves_risk_for_the_listed_coins_on_its_utc_day_only(tmp_path):
    path = tmp_path / "macro.json"
    path.write_text(json.dumps(calendar([
        {"type": "FOMC", "time_utc": "2030-03-20T18:00:00Z", "source": "https://example.org/fomc"},
        {"type": "CPI", "time_utc": "2030-03-12T12:30:00Z", "source": "https://example.org/cpi"},
    ])))
    cal = load_macro_events(path)
    assert [e.kind for e in cal.events] == ["CPI", "FOMC"]  # sorted by time

    def at(text: str) -> pd.Timestamp:
        return pd.Timestamp(text, tz="UTC")

    assert cal.risk_factor("SOLUSDT", at("2030-03-20 00:05")) == 0.5
    assert cal.risk_factor("ZECUSDT", at("2030-03-20 23:55")) == 0.5
    assert cal.risk_factor("BTCUSDT", at("2030-03-20 18:00")) == 1.0  # not a listed coin
    assert cal.risk_factor("SOLUSDT", at("2030-03-21 00:00")) == 1.0  # the day after
    # 20:30 in New York on the 19th is already the 20th in UTC.
    assert cal.risk_factor("SOLUSDT", pd.Timestamp("2030-03-19 20:30", tz="America/New_York")) == 0.5
    with pytest.raises(ValueError, match="time zone"):
        cal.risk_factor("SOLUSDT", pd.Timestamp("2030-03-20 12:00"))


@pytest.mark.parametrize("event, message", [
    ({"type": "NFP", "time_utc": "2030-03-20T18:00:00Z", "source": "https://example.org"}, "type"),
    ({"type": "FOMC", "time_utc": "2030-03-20 18:00", "source": "https://example.org"}, "time_utc"),
    ({"type": "FOMC", "time_utc": "geen-datumZ", "source": "https://example.org"}, "time_utc"),
    ({"type": "FOMC", "time_utc": "2030-03-20T18:00:00Z"}, "source"),
    ({"type": "FOMC", "time_utc": "2030-03-20T18:00:00Z", "source": "van horen zeggen"}, "source"),
])
def test_macro_event_without_a_valid_type_time_or_source_is_refused(event, message):
    with pytest.raises(ValueError, match=message):
        parse_macro_events(calendar([event]))


def test_macro_calendar_refuses_duplicates_and_a_bad_rule():
    ev = {"type": "CPI", "time_utc": "2030-03-12T12:30:00Z", "source": "https://example.org/cpi"}
    with pytest.raises(ValueError, match="twice"):
        parse_macro_events(calendar([ev, dict(ev)]))
    bad = calendar([])
    bad["rule"]["risk_multiplier"] = 1.5
    with pytest.raises(ValueError, match="risk_multiplier"):
        parse_macro_events(bad)
    with pytest.raises(ValueError, match="version"):
        parse_macro_events({"version": 2, "rule": {}, "events": []})

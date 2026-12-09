"""The paper test must keep trading the rules that were frozen on 2026-12-09."""

from dataclasses import replace

from scripts import run_bandretest_paper as paper
from scripts.research import btc_setup_score as gates
from scripts.research.entry_stop_variants import variant
from src.bandretest.engine import Params


def test_paper_rules_are_the_variants_that_were_backtested():
    assert paper.PARAMS_A == variant("5m groot 24u", "rand", "trap_midden_mz")
    assert paper.PARAMS_B == variant("1d groot doel", "rand", "nu")
    assert paper.SETUPS["A"][0] == "5m" and paper.SETUPS["A"][2] == "big_24h"
    assert paper.SETUPS["B"][0] == "1d" and paper.SETUPS["B"][2] is None


def test_paper_rules_are_spelled_out_and_do_not_move_with_the_defaults():
    a, b = paper.PARAMS_A, paper.PARAMS_B
    assert (a.breakout_mode, a.sl_min_pct, a.sl_max_pct) == ("full_candle", 0.02, 0.02)
    assert (a.ladder_r, a.ladder_frac, a.tp_band_stop) == ((1.0, 2.0), (0.5, 0.25), 0.5)
    assert (a.zone_touch, a.zone_filter, a.zone_flip_filter, a.htf_inside_filter) == (False, True, True, True)
    assert (a.min_rr, a.max_retests, a.retest_window, a.entry_depth, a.be_trigger_r) == (1.0, 3, 12, 0.0, 1.0)
    assert (b.breakout_mode, b.sl_min_pct, b.sl_max_pct, b.retest_window) == ("close", 0.02, 0.10, 0)
    assert (b.two_step, b.target_levels, b.swing_atr_k, b.ladder_r, b.tp_band_stop) == (True, "swing", 2.0, (), -1.0)
    assert (b.zone_filter, b.zone_flip_filter, b.htf_inside_filter) == (False, False, False)
    # Costs and the rest come from the defaults; a changed default must be a deliberate edit here.
    assert replace(Params(), maker_fee=0.0002, taker_fee=0.0006, slippage=0.0003) == Params()


def test_the_really_big_daily_candle_rule_is_unchanged():
    assert (gates.BIG_QUANTILE, gates.BIG_LOOKBACK, gates.BIG_ATR, gates.BIG_HOURS) == (0.95, 365, 1.5, 24)
    assert str(paper.PAPER_START.date()) == "2026-12-06"

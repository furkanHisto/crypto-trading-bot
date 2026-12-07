"""Backtest of the band-retest strategy on Binance USDT-M perp history.

One fixed baseline plus variants that each change exactly ONE setting. Variants are
compared on the in-sample period only; the out-of-sample period is reserved for a
single final check of the configuration chosen in-sample.

Usage:
    python scripts/run_bandretest_backtest.py                      # in-sample variant table
    python scripts/run_bandretest_backtest.py --period oos --variants base
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.bandretest.engine import ENTRY_TFS, Params, load_symbol, run_stream, trades_frame

DEFAULT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "ZECUSDT"]
IS_END = "2025-01-01"

BASE = Params()
VARIANTS: dict[str, Params] = {
    "base": BASE,
    "entry_close": replace(BASE, entry_mode="close"),
    "sl_buf_0.3%": replace(BASE, sl_buffer_pct=0.003),
    "sl_min_0.5%": replace(BASE, sl_min_pct=0.005),
    "tp_half_trail": replace(BASE, tp_mode="half_trail"),
    "min_rr_off": replace(BASE, min_rr=0.0),
    "min_rr_1.5": replace(BASE, min_rr=1.5),
    "retests_unlimited": replace(BASE, max_retests=0),
    "htf_filter_off": replace(BASE, htf_inside_filter=False),
    "zone_filter_off": replace(BASE, zone_filter=False),
    "no_be_no_trail": replace(BASE, be_trigger_r=1e9),
    "first_retest_gap": replace(BASE, first_retest_needs_gap=True),
    "first_retest_gap_sl2%": replace(
        BASE, first_retest_needs_gap=True, sl_min_pct=0.02, sl_max_pct=0.02
    ),
    "clean_break_12": replace(BASE, min_bars_prev_side=12),
    "clean_break_24": replace(BASE, min_bars_prev_side=24),
    "clean_break_12_sl2%": replace(BASE, min_bars_prev_side=12, sl_min_pct=0.02, sl_max_pct=0.02),
    "clean_break_24_sl2%": replace(BASE, min_bars_prev_side=24, sl_min_pct=0.02, sl_max_pct=0.02),
    # Candle-close rules. "strict" = the candle that touches the band must itself close
    # outside it on the breakout side; a close inside the band means no trade.
    "close_strict": replace(BASE, entry_mode="close", confirm_max_bars=0),
    "close_strict_sl2%": replace(
        BASE, entry_mode="close", confirm_max_bars=0, sl_min_pct=0.02, sl_max_pct=0.02
    ),
    "close_strict_void": replace(
        BASE, entry_mode="close", confirm_max_bars=0, inside_close_voids=True
    ),
    "close_strict_void_sl2%": replace(
        BASE, entry_mode="close", confirm_max_bars=0, inside_close_voids=True,
        sl_min_pct=0.02, sl_max_pct=0.02,
    ),
    "touch_void": replace(BASE, inside_close_voids=True),
    "touch_void_sl2%": replace(BASE, inside_close_voids=True, sl_min_pct=0.02, sl_max_pct=0.02),
    "close_in_band": replace(BASE, entry_mode="close_in"),
    "close_in_band_sl2%": replace(BASE, entry_mode="close_in", sl_min_pct=0.02, sl_max_pct=0.02),
    # Breakout only once a whole candle lies beyond the band (not the candle that crosses it).
    "full_candle": replace(BASE, breakout_mode="full_candle"),
    "full_candle_sl2%": replace(
        BASE, breakout_mode="full_candle", sl_min_pct=0.02, sl_max_pct=0.02
    ),
    "full_body": replace(BASE, breakout_mode="full_body"),
    "full_body_sl2%": replace(BASE, breakout_mode="full_body", sl_min_pct=0.02, sl_max_pct=0.02),
    # Take-profit choices on top of the whole-candle breakout.
    **{
        f"fc_{name}{suffix}": replace(BASE, breakout_mode="full_candle", **tp, **sl)
        for suffix, sl in (("", {}), ("_sl2%", {"sl_min_pct": 0.02, "sl_max_pct": 0.02}))
        for name, tp in (
            ("tp1R", {"tp_r_cap": 1.0}),
            ("tp1.5R", {"tp_r_cap": 1.5}),
            ("tp2R", {"tp_r_cap": 2.0}),
            ("half@1R", {"partial_r": 1.0}),
        )
    },
    # Stop in two steps on top of the whole-candle breakout: half out at the target or the
    # tight trailing stop, the other half on a wider trailing stop (higher-timeframe band).
    **{
        f"fc_{name}{suffix}": replace(BASE, breakout_mode="full_candle", **ex, **sl)
        for suffix, sl in (("", {}), ("_sl2%", {"sl_min_pct": 0.02, "sl_max_pct": 0.02}))
        for name, ex in (
            ("half_trail", {"tp_mode": "half_trail"}),
            ("two_step", {"two_step": True}),
            ("two_step_no_tp", {"two_step": True, "two_step_tp": False}),
        )
    },
    # Broken weekly support counts as resistance (and the reverse).
    "fc_flip_sl2%": replace(
        BASE, breakout_mode="full_candle", zone_flip_filter=True,
        sl_min_pct=0.02, sl_max_pct=0.02,
    ),
    "fc_two_step_flip_sl2%": replace(
        BASE, breakout_mode="full_candle", zone_flip_filter=True, two_step=True,
        sl_min_pct=0.02, sl_max_pct=0.02,
    ),
    # Grid of fixed stop and fixed target distances on the same entries (whole-candle
    # breakout): no break-even, no trailing, no obstacle targets. Shows whether any
    # stop/target placement has an edge. Name: grid_s<stop %>_t<target in R>.
    **{
        f"grid_s{sl_pct:g}_t{r:g}": replace(
            BASE, breakout_mode="full_candle", sl_min_pct=sl_pct / 100, sl_max_pct=sl_pct / 100,
            tp_r_cap=r, tp_fixed_only=True, min_rr=0.0, be_trigger_r=1e9,
        )
        for sl_pct in (1.0, 2.0, 3.0)
        for r in (0.5, 1.0, 1.5, 2.0, 3.0, 5.0)
    },
    # Extra weekly zones from two weekly lows/highs on almost the same price ("touch"),
    # with and without the broken-zone rule, on the two best exit versions.
    **{
        f"fc{ex_name}{z_name}_sl2%": replace(
            BASE, breakout_mode="full_candle", sl_min_pct=0.02, sl_max_pct=0.02, **ex, **z
        )
        for ex_name, ex in (("", {}), ("_two_step", {"two_step": True}))
        for z_name, z in (
            ("_touch", {"zone_touch": True}),
            ("_touch_flip", {"zone_touch": True, "zone_flip_filter": True}),
        )
    },
    # Exit policy "structural" (break-even at 1.5R, half out at 2R, swing/ATR trail, climax).
    "fc_struct": replace(BASE, breakout_mode="full_candle", exit_policy="structural", min_rr=0.0),
    "fc_struct_sl2%": replace(
        BASE, breakout_mode="full_candle", exit_policy="structural", min_rr=0.0,
        sl_min_pct=0.02, sl_max_pct=0.02,
    ),
    "fc_struct_touch_flip_sl2%": replace(
        BASE, breakout_mode="full_candle", exit_policy="structural", min_rr=0.0,
        sl_min_pct=0.02, sl_max_pct=0.02, zone_touch=True, zone_flip_filter=True,
    ),
    # Trend filter on the daily band, on the version checked out-of-sample.
    "fc_two_step_touch_flip_trend_sl2%": replace(
        BASE, breakout_mode="full_candle", sl_min_pct=0.02, sl_max_pct=0.02, two_step=True,
        zone_touch=True, zone_flip_filter=True, trend_filter_1d=True,
    ),
    # Stricter retest: skip the first retest, enter on the second (r2only) or on the
    # second and third (r2), on the version checked out-of-sample.
    "fc_two_step_touch_flip_r2_sl2%": replace(
        BASE, breakout_mode="full_candle", sl_min_pct=0.02, sl_max_pct=0.02, two_step=True,
        zone_touch=True, zone_flip_filter=True, min_retest_no=2,
    ),
    "fc_two_step_touch_flip_r2only_sl2%": replace(
        BASE, breakout_mode="full_candle", sl_min_pct=0.02, sl_max_pct=0.02, two_step=True,
        zone_touch=True, zone_flip_filter=True, min_retest_no=2, max_retests=2,
    ),
    # Wider stops: fixed distance from the entry (entry is at the band edge).
    "sl_fixed_1%": replace(BASE, sl_min_pct=0.01, sl_max_pct=0.01),
    "sl_fixed_2%": replace(BASE, sl_min_pct=0.02, sl_max_pct=0.02),
    "sl_band+2%": replace(BASE, sl_buffer_pct=0.02, sl_max_pct=0.05),
    "sl_fixed_2%_half_trail": replace(BASE, sl_min_pct=0.02, sl_max_pct=0.02, tp_mode="half_trail"),
    "sl_fixed_2%_rr_off": replace(BASE, sl_min_pct=0.02, sl_max_pct=0.02, min_rr=0.0),
    "sl_fixed_2%_no_filters": replace(
        BASE, sl_min_pct=0.02, sl_max_pct=0.02, min_rr=0.0,
        htf_inside_filter=False, zone_filter=False,
    ),
}


def _run_symbol(args: tuple[str, str, dict[str, Params]]) -> pd.DataFrame:
    data_dir, symbol, variants = args
    sd = load_symbol(data_dir, symbol)
    frames = []
    for name, p in variants.items():
        for tf in ENTRY_TFS:
            trades, _ = run_stream(sd, tf, p)
            df = trades_frame(trades)
            if not df.empty:
                df["variant"] = name
                frames.append(df)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def summarize(df: pd.DataFrame) -> pd.Series:
    r = df["r_net"].to_numpy()
    wins, losses = r[r > 0].sum(), -r[r < 0].sum()
    cum = np.cumsum(r)
    dd = (np.maximum.accumulate(np.concatenate([[0.0], cum])) - np.concatenate([[0.0], cum])).max()
    return pd.Series(
        {
            "trades": len(r),
            "win%": 100.0 * (r > 0).mean(),
            "avgR_gross": df["r_gross"].mean(),
            "cost_R": df["cost_r"].mean(),
            "avgR_net": r.mean(),
            "totR_net": r.sum(),
            "PF": wins / losses if losses > 0 else np.inf,
            "maxDD_R": dd,
            "avg_sl%": 100.0 * df["sl_pct"].mean(),
        }
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data/binance")
    ap.add_argument("--symbols", nargs="+", default=DEFAULT_SYMBOLS)
    ap.add_argument("--variants", nargs="+", default=list(VARIANTS))
    ap.add_argument("--period", choices=["is", "oos", "all"], default="is")
    ap.add_argument("--out", default=None, help="Optional CSV path for all trades")
    a = ap.parse_args()

    variants = {k: VARIANTS[k] for k in a.variants}
    with ProcessPoolExecutor(max_workers=4) as pool:
        frames = list(pool.map(_run_symbol, [(a.data_dir, s, variants) for s in a.symbols]))
    df = pd.concat(frames, ignore_index=True).sort_values("entry_ns").reset_index(drop=True)
    cut = pd.Timestamp(IS_END, tz="UTC")
    if a.period == "is":
        df = df[df["entry_time"] < cut]
    elif a.period == "oos":
        df = df[df["entry_time"] >= cut]
    if a.out:
        df.to_csv(a.out, index=False)

    pd.set_option("display.width", 220)
    pd.set_option("display.float_format", lambda v: f"{v:,.2f}")
    print(f"\nPeriod: {a.period.upper()}  {df['entry_time'].min():%Y-%m-%d} .. {df['entry_time'].max():%Y-%m-%d}")
    print("R = result as a multiple of the amount risked on the trade (after fees, slippage, funding)\n")
    for tf in ENTRY_TFS:
        sub = df[df["tf"] == tf]
        tab = sub.groupby("variant", sort=False).apply(summarize, include_groups=False)
        print(f"=== Timeframe {tf} - all symbols ===")
        print(tab.reindex(a.variants).to_string(), "\n")
    if len(a.variants) == 1:
        sub = df[df["variant"] == a.variants[0]]
        print("=== Per symbol and timeframe ===")
        print(sub.groupby(["symbol", "tf"]).apply(summarize, include_groups=False).to_string(), "\n")
        print("=== Per year ===")
        print(sub.groupby([sub["entry_time"].dt.year, "tf"]).apply(summarize, include_groups=False).to_string(), "\n")
        print("=== Per exit reason ===")
        print(sub.groupby(["tf", "reason"])["r_net"].agg(["count", "mean", "sum"]).to_string())


if __name__ == "__main__":
    main()

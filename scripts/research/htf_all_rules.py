"""All rules discussed so far, on the 1h and 4h charts, for the four coins the user trades.

Request of 2026-12-09: "test alle regels en verbeteringen nu ook op de 4h en 1h, enkel op BTC,
ETH, SOL en BNB". Every combination of the five choices below is run, so that the effect of
each rule can be read on its own and together with the others.

venster (when may the bot enter):
    altijd   : every band retest.
    groot_5d : only in the direction of a "really big" daily candle, that day and 5 days after.
    groot_24u: only the first 24 hours after the daily move became really big.
doel (target and weekly zones):
    zones_nu     : nearest of the higher-timeframe bands, 4h/1d tops and bottoms, weekly zones.
    minder_zones : the same without the weekly zones made of two matching wicks.
    dagtop       : only big daily tops/bottoms as target; weekly zones do not block a trade.
uitstap (exit):
    nu           : first half at the target, second half trails wide; stop to the entry at +1R.
    na_doel_band : as nu; once the target is hit the stop follows the middle of the band.
    trap_band    : 50% out at +1R, 25% at +2R, the rest at the target; stop to the entry at
                   +1R, then it follows the middle of the band.
    trap_ruim    : the same ladder with the wide trailing stop.
instap (entry): rand (edge of the band) or midden (middle of the band).
wacht (how long a breakout stays valid): 12 (the retest must come within 12 candles, as it
    was) or geen_limiet (until the band breaks the other way, as on the daily chart). Added
    because after a really big daily candle price often needs more than 12 four-hour candles
    to come back to the 4h band.

Usage:
    python scripts/research/htf_all_rules.py run --out trades.csv
    python scripts/research/htf_all_rules.py report --trades trades.csv
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from itertools import product
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.research.btc_setup_score import M, build_gates, day_ctx
from scripts.research.daily_band_strategy import line
from scripts.research.entry_stop_variants import LADDER
from src.bandretest.engine import Params, load_symbol, run_stream, trades_frame

COINS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT")
TFS = ("1h", "4h")
VENSTER = {"altijd": None, "groot_5d": "intra_big", "groot_24u": "big_24h"}
DOEL = {
    "zones_nu": {},
    "minder_zones": {"zone_touch": False},
    "dagtop": {"zone_filter": False, "zone_flip_filter": False, "target_levels": "swing"},
}
UITSTAP = {
    "nu": {},
    "na_doel_band": {"tp_band_stop": 0.5},
    "trap_band": {**LADDER, "tp_band_stop": 0.5},
    "trap_ruim": dict(LADDER),
}
INSTAP = {"rand": 0.0, "midden": 0.5}
WACHT = {"12": 12, "geen_limiet": 0}
DIMS = ("venster", "doel", "uitstap", "instap", "wacht")
BASE = {"venster": "altijd", "doel": "zones_nu", "uitstap": "nu", "instap": "rand", "wacht": "12"}


def params(doel: str, uitstap: str, instap: str, wacht: str = "12") -> Params:
    return replace(M, **DOEL[doel], **UITSTAP[uitstap], entry_depth=INSTAP[instap],
                   retest_window=WACHT[wacht])


def _run_symbol(args: tuple[str, str]) -> pd.DataFrame:
    data_dir, symbol = args
    sd = load_symbol(data_dir, symbol)
    ctx = day_ctx(sd.tfs["1d"])
    frames = []
    for tf in TFS:
        gates = build_gates(sd, ctx, tf)
        for venster, doel, uitstap, instap, wacht in product(VENSTER, DOEL, UITSTAP, INSTAP, WACHT):
            gate = gates[VENSTER[venster]] if VENSTER[venster] else None
            df = trades_frame(run_stream(sd, tf, params(doel, uitstap, instap, wacht), gate=gate)[0])
            if len(df):
                df = df.assign(venster=venster, doel=doel, uitstap=uitstap, instap=instap, wacht=wacht)
                frames.append(df)
    return pd.concat(frames, ignore_index=True)


def cmd_run(a: argparse.Namespace) -> None:
    with ProcessPoolExecutor(max_workers=a.workers) as ex:
        res = list(ex.map(_run_symbol, [(a.data_dir, s) for s in a.symbols.split(",")]))
    pd.concat(res, ignore_index=True).to_csv(a.out, index=False)
    print(f"wrote {a.out}")


def pick(df: pd.DataFrame, tf: str, **choice: str) -> pd.DataFrame:
    m = df.tf == tf
    for k, v in choice.items():
        m &= df[k] == v
    return df[m]


def cmd_report(a: argparse.Namespace) -> None:
    df = pd.read_csv(a.trades, parse_dates=["entry_time", "exit_time"], dtype={"wacht": str})
    for tf in TFS:
        print(f"\n================ {tf} — BTC, ETH, SOL, BNB ================")
        print("\nRule by rule, each added to the ones above:")
        steps = [
            ("zoals het was", {}),
            ("+ minder zones", {"doel": "minder_zones"}),
            ("+ trap, stop midden band", {"uitstap": "trap_band"}),
            ("+ alleen na grote dagcandle (5 dagen)", {"venster": "groot_5d"}),
            ("+ alleen de eerste 24 uur", {"venster": "groot_24u"}),
            ("+ instap in het midden", {"instap": "midden"}),
            ("(rand) + geen limiet op de wachttijd", {"instap": "rand", "wacht": "geen_limiet"}),
            ("  idem, venster 5 dagen", {"venster": "groot_5d"}),
        ]
        cur = dict(BASE)
        for label, change in steps:
            cur.update(change)
            d = pick(df, tf, **cur)
            print(f"  {label:40s} {line(d) if len(d) else 'geen trades'}")
        print("\nEach rule on its own (everything else as it was):")
        for dim in DIMS:
            opts = df[dim].unique()
            for opt in [o for o in (VENSTER | DOEL | UITSTAP | INSTAP | WACHT) if o in opts and o != BASE[dim]]:
                d = pick(df, tf, **{**BASE, dim: opt})
                print(f"  {dim:8s} {opt:13s} {line(d) if len(d) else 'geen trades'}")
        print("\nAverage R of each choice over all combinations of the other choices (n = trades):")
        for dim in DIMS:
            g = df[df.tf == tf].groupby(dim).r_net.agg(["size", "mean"])
            print("  " + dim + ": " + " | ".join(f"{k} {v['mean']:+.3f} ({int(v['size'])})" for k, v in g.iterrows()))
        cells = (df[df.tf == tf].groupby(list(DIMS)).r_net.agg(["size", "mean", "sum"]).reset_index())
        big = cells[cells["size"] >= 40].sort_values("mean")
        print(f"\n{len(cells)} combinations, {len(big)} with at least 40 trades; "
              f"{(big['mean'] > 0).sum()} of those above zero.")
        print("Best 6 and worst 3 (at least 40 trades):")
        for _, c in pd.concat([big.tail(6).iloc[::-1], big.head(3)]).iterrows():
            d = pick(df, tf, **{k: c[k] for k in DIMS})
            print(f"  {c['venster']:9s} {c['doel']:12s} {c['uitstap']:12s} {c['instap']:6s} {c['wacht']:11s} {line(d)}")
        print("\nPer coin and per period, three combinations:")
        combos = {
            "zoals het was": BASE,
            "alle regels (24u, minder zones, trap_band, rand)":
                {"venster": "groot_24u", "doel": "minder_zones", "uitstap": "trap_band", "instap": "rand", "wacht": "12"},
            "alle regels met 5 dagen":
                {"venster": "groot_5d", "doel": "minder_zones", "uitstap": "trap_band", "instap": "rand", "wacht": "12"},
            "alle regels met 5 dagen, geen limiet op de wachttijd":
                {"venster": "groot_5d", "doel": "minder_zones", "uitstap": "trap_band", "instap": "rand",
                 "wacht": "geen_limiet"},
        }
        for label, choice in combos.items():
            d = pick(df, tf, **choice)
            coin = " ".join(f"{s[:3]} {g.r_net.mean():+.2f} ({len(g)})" for s, g in d.groupby("symbol"))
            a_, b_ = d[d.entry_time < "2023-01-01"], d[d.entry_time >= "2023-01-01"]
            per = (f"2020-22 {a_.r_net.mean():+.2f} ({len(a_)})  2023+ {b_.r_net.mean():+.2f} ({len(b_)})"
                   if len(d) else "")
            print(f"  {label}\n     {coin}\n     {per}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--data-dir", default="data/binance")
    r.add_argument("--out", required=True)
    r.add_argument("--workers", type=int, default=4)
    r.add_argument("--symbols", default=",".join(COINS), help="default: the four traded coins")
    r.set_defaults(func=cmd_run)
    q = sub.add_parser("report")
    q.add_argument("--trades", required=True)
    q.set_defaults(func=cmd_report)
    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()

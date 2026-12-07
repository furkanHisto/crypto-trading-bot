"""Do band-retest trades taken in sideways markets do worse?

Sorts the trades of an existing backtest by six "sideways" measures, each computed on
closed candles known at the moment of entry, and compares the average result of the
lowest, middle and highest third. The split points come from the first file only and
are then applied unchanged to the second file (other coins).

Usage:
    python scripts/run_bandretest_backtest.py --period is --variants "fc_two_step_touch_flip_sl2%" --out is.csv
    python scripts/run_bandretest_backtest.py --period all --variants "fc_two_step_touch_flip_sl2%" \\
        --symbols ADAUSDT DOGEUSDT LINKUSDT LTCUSDT AVAXUSDT DOTUSDT BCHUSDT TRXUSDT --out other.csv
    python scripts/research/sideways_buckets.py is.csv other.csv [--measure-tf entry|filter|1d]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.bandretest.data import load_klines, tf_to_ns

DATA = Path("data/binance")
L = 48  # look-back in candles
MEASURE_TF = {
    "entry": {},
    "filter": {"15m": "4h", "1h": "4h", "4h": "1d"},
    "1d": {"15m": "1d", "1h": "1d", "4h": "1d"},
}
HTF: dict[str, str] = {}


def features(symbol, tf):
    df = load_klines(DATA, symbol, tf)
    h, lo, c = (df[x].to_numpy(float) for x in ("high", "low", "close"))
    close_ns = df["open_time"].to_numpy(np.int64) * 1_000_000 + tf_to_ns(tf)
    cs = pd.Series(c)
    ema, sma = cs.ewm(span=34, adjust=False).mean().to_numpy(), cs.rolling(21).mean().to_numpy()
    up, dn = np.maximum(ema, sma), np.minimum(ema, sma)
    side = np.where(c > up, 1.0, np.where(c < dn, -1.0, np.nan))
    side = pd.Series(side).ffill().fillna(0).to_numpy()
    flip = np.concatenate([[0], (np.diff(side) != 0).astype(float)])
    flips = pd.Series(flip).rolling(L).sum().to_numpy()
    step = np.abs(np.diff(c, prepend=c[0]))
    er = np.abs(c - np.roll(c, L)) / pd.Series(step).rolling(L).sum().to_numpy()
    er[:L] = np.nan
    pc = np.roll(c, 1)
    tr = np.maximum(h - lo, np.maximum(abs(h - pc), abs(lo - pc)))
    atr = pd.Series(tr).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
    upm, dnm = h - np.roll(h, 1), np.roll(lo, 1) - lo
    pdm = np.where((upm > dnm) & (upm > 0), upm, 0.0)
    ndm = np.where((dnm > upm) & (dnm > 0), dnm, 0.0)
    sm = lambda x: pd.Series(x).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
    pdi, ndi = 100 * sm(pdm) / atr, 100 * sm(ndm) / atr
    adx = sm(100 * np.abs(pdi - ndi) / np.maximum(pdi + ndi, 1e-12))
    mid = (up + dn) / 2
    slope = np.abs(mid - np.roll(mid, 12)) / atr
    inside = pd.Series(((c <= up) & (c >= dn)).astype(float)).rolling(L).mean().to_numpy()
    rng = (pd.Series(h).rolling(L).max() - pd.Series(lo).rolling(L).min()).to_numpy() / atr
    return close_ns, {
        "wissels48": flips,
        "efficientie48": er,
        "adx14": adx,
        "bandhelling": slope,
        "in_band48": inside,
        "range48_atr": rng,
    }


def attach(tr):
    out = []
    for (sym, tf), g in tr.groupby(["symbol", "tf"]):
        close_ns, f = features(sym, HTF.get(tf, tf))
        idx = np.searchsorted(close_ns, g["entry_ns"].to_numpy(), "right") - 1
        g = g.copy()
        for k, v in f.items():
            g[k] = v[idx]
        out.append(g)
    return pd.concat(out)


def stat(r):
    return f"{r.mean():+.3f} ±{1.96 * r.std(ddof=1) / np.sqrt(len(r)):.2f} (n={len(r)})"


def load(path: str, variant: str | None) -> pd.DataFrame:
    t = pd.read_csv(path, usecols=["symbol", "tf", "dir", "entry_ns", "r_net", "variant"])
    return attach(t[t["variant"] == variant] if variant else t)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("first"), ap.add_argument("second")
    ap.add_argument("--variant", default=None)
    ap.add_argument("--measure-tf", choices=list(MEASURE_TF), default="entry")
    a = ap.parse_args()
    HTF.update(MEASURE_TF[a.measure_tf])
    first, second = load(a.first, a.variant), load(a.second, a.variant)
    feats = ["wissels48", "efficientie48", "adx14", "bandhelling", "in_band48", "range48_atr"]
    for tf in ("15m", "1h", "4h"):
        x, y = first[first.tf == tf], second[second.tf == tf]
        print(f"\n=== {tf}: alles eerste {stat(x.r_net)} | tweede {stat(y.r_net)}")
        for f in feats:
            q1, q2 = x[f].quantile([1 / 3, 2 / 3])
            if q1 == q2:
                q1, q2 = x[f].quantile(0.25), x[f].quantile(0.75)
            print(f"{f}  (grenzen {q1:.2f} / {q2:.2f})")
            for name, d in (("eerste", x), ("tweede", y)):
                lo_, mi, hi = d[d[f] <= q1], d[(d[f] > q1) & (d[f] <= q2)], d[d[f] > q2]
                print(
                    f"  {name:6s} laag {stat(lo_.r_net)} | midden {stat(mi.r_net)} | hoog {stat(hi.r_net)}"
                )


if __name__ == "__main__":
    main()

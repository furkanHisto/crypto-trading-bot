"""Daily crypto volatility, a home-made counterpart of the VIX.

The VIX is *implied* volatility (from option prices). For crypto the closest thing is
Deribit's DVOL index (BTC and ETH, from 2021); pass ``--dvol`` to add it when the host
www.deribit.com is reachable. Without options data this script measures *realised*
volatility from the daily candles already in ``data/binance``:

* ``rv30``: standard deviation of the last 30 daily log returns, annualised (x sqrt(365)), in %.
* ``market_rv30``: the median ``rv30`` over all coins with data on that day.
* ``market_range14``: median over coins of the 14-day average daily range (high-low)/close, in %.
* ``rank_365d``: where today's ``market_rv30`` stands among the previous 365 days (0..1),
  using past days only, so a bot could compute it live.
* ``high_vol``: ``rank_365d`` >= 0.8.

Usage:
    python scripts/research/volatility_index.py --out crypto_volatility_daily.csv [--dvol]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.bandretest.data import load_klines

EXCLUDE = {"XAUUSDT", "XAGUSDT"}
DVOL_URL = "https://www.deribit.com/api/v2/public/get_volatility_index_data"


def realised(data_dir: Path) -> pd.DataFrame:
    rv, rng, close = {}, {}, {}
    for p in sorted(data_dir.iterdir()):
        if p.name in EXCLUDE or not (p / "1d.parquet").exists():
            continue
        df = load_klines(data_dir, p.name, "1d")
        idx = pd.to_datetime(df["open_time"], unit="ms", utc=True)
        c = pd.Series(df["close"].to_numpy(dtype=float), index=idx)
        ret = np.log(c).diff()
        rv[p.name] = ret.rolling(30).std() * np.sqrt(365) * 100
        day_range = pd.Series((df["high"] - df["low"]).to_numpy(dtype=float), index=idx) / c * 100
        rng[p.name] = day_range.rolling(14).mean()
        close[p.name] = c
    rv, rng = pd.DataFrame(rv), pd.DataFrame(rng)
    enough = rv.notna().sum(axis=1) >= 10
    out = pd.DataFrame(
        {
            "btc_close": close["BTCUSDT"],
            "btc_rv30": rv["BTCUSDT"],
            "eth_rv30": rv["ETHUSDT"],
            "market_rv30": rv.median(axis=1).where(enough),
            "market_range14": rng.median(axis=1).where(enough),
            "coins": rv.notna().sum(axis=1),
        }
    )
    m = out["market_rv30"]
    out["rank_365d"] = m.rolling(366, min_periods=180).apply(
        lambda w: (w[:-1] < w[-1]).mean(), raw=True
    )
    out["high_vol"] = out["rank_365d"] >= 0.8
    return out.dropna(subset=["market_rv30"])


def dvol(currency: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.Series:
    """Daily close of Deribit's implied-volatility index (its history starts in 2021)."""
    rows, stop = [], int(end.timestamp() * 1000)
    begin = int(max(start, pd.Timestamp("2021-03-01", tz="UTC")).timestamp() * 1000)
    while stop > begin:
        r = requests.get(
            DVOL_URL,
            params={
                "currency": currency,
                "start_timestamp": begin,
                "end_timestamp": stop,
                "resolution": "1D",
            },
            timeout=30,
        )
        r.raise_for_status()
        res = r.json()["result"]
        rows += res["data"]
        if not res.get("continuation") or not res["data"]:
            break
        stop = int(res["continuation"])
    s = pd.Series({pd.Timestamp(t, unit="ms", tz="UTC"): close for t, _o, _h, _l, close in rows})
    return s.sort_index()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data/binance")
    ap.add_argument("--out", required=True)
    ap.add_argument("--dvol", action="store_true", help="add Deribit DVOL for BTC and ETH")
    a = ap.parse_args()
    out = realised(Path(a.data_dir))
    if a.dvol:
        for cur in ("BTC", "ETH"):
            out[f"{cur.lower()}_dvol"] = dvol(
                cur, out.index[0], out.index[-1] + pd.Timedelta(days=1)
            )
    out.index.name = "date"
    out.round(3).to_csv(a.out, date_format="%Y-%m-%d")
    print(f"{len(out)} dagen, {out.index[0]:%Y-%m-%d} t/m {out.index[-1]:%Y-%m-%d} -> {a.out}")


if __name__ == "__main__":
    main()

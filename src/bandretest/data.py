"""Historical USDT-M perpetual data from the public Binance archive (data.binance.vision).

The archive serves monthly (and daily, for the current month) zipped CSV files of
klines and funding rates. It is the most complete free source of perp history:
it reaches back to 2020 for the large coins and carries full funding-rate history,
unlike the ~3 month window of the OKX REST API.

Files are stored as Parquet under ``data/binance/{SYMBOL}/{tf}.parquet`` (git-ignored).
"""

from __future__ import annotations

import io
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import requests

BASE_URL = "https://data.binance.vision/data/futures/um"
DEFAULT_DATA_DIR = Path("data/binance")

KLINE_COLUMNS = [
    "open_time",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "close_time",
    "quote_volume",
    "count",
    "taker_buy_volume",
    "taker_buy_quote_volume",
    "ignore",
]

TF_MINUTES = {"5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440, "1w": 10080}


def tf_to_ns(tf: str) -> int:
    return TF_MINUTES[tf] * 60 * 1_000_000_000


def _month_range(start: date, end: date) -> list[str]:
    out: list[str] = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def _fetch_zip_csv(url: str, session: requests.Session) -> pd.DataFrame | None:
    for attempt in range(4):
        try:
            resp = session.get(url, timeout=60)
        except requests.RequestException:
            if attempt == 3:
                raise
            continue
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            name = zf.namelist()[0]
            raw = zf.read(name).decode("utf-8")
        first = raw.split("\n", 1)[0]
        has_header = not first[:1].isdigit()
        return pd.read_csv(io.StringIO(raw), header=0 if has_header else None)
    return None


def _kline_urls(symbol: str, tf: str, start: date, end: date) -> list[str]:
    months = _month_range(start, end)
    urls = [f"{BASE_URL}/monthly/klines/{symbol}/{tf}/{symbol}-{tf}-{m}.zip" for m in months]
    # The archive publishes the running month only as daily files.
    cur = date(end.year, end.month, 1)
    d = cur
    while d <= end:
        urls.append(
            f"{BASE_URL}/daily/klines/{symbol}/{tf}/{symbol}-{tf}-{d.isoformat()}.zip"
        )
        d = date.fromordinal(d.toordinal() + 1)
    return urls


def download_klines(
    symbol: str,
    tf: str,
    start: date,
    end: date,
    *,
    session: requests.Session | None = None,
    workers: int = 12,
) -> pd.DataFrame:
    """Download closed klines for ``symbol``/``tf`` between ``start`` and ``end`` (inclusive)."""
    sess = session or requests.Session()
    urls = _kline_urls(symbol, tf, start, end)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        frames = [f for f in pool.map(lambda u: _fetch_zip_csv(u, sess), urls) if f is not None]
    if not frames:
        return pd.DataFrame(columns=["open_time", "open", "high", "low", "close", "volume"])
    return fill_gaps(_normalise_klines(frames), symbol, tf, session=sess)


def _normalise_klines(frames: list[pd.DataFrame]) -> pd.DataFrame:
    norm = []
    for f in frames:
        f = f.iloc[:, : len(KLINE_COLUMNS)].copy()
        f.columns = KLINE_COLUMNS[: f.shape[1]]
        norm.append(f[["open_time", "open", "high", "low", "close", "volume"]])
    df = pd.concat(norm, ignore_index=True)
    df["open_time"] = df["open_time"].astype("int64")
    # A few archive files use microseconds; normalise everything to milliseconds.
    df.loc[df["open_time"] > 10**14, "open_time"] //= 1000
    df = df.drop_duplicates("open_time").sort_values("open_time").reset_index(drop=True)
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = df[c].astype("float64")
    return df


def fill_gaps(
    df: pd.DataFrame,
    symbol: str,
    tf: str,
    *,
    session: requests.Session | None = None,
    max_days: int = 62,
) -> pd.DataFrame:
    """Fetch the daily archive files for days that are missing from ``df``.

    Some monthly archive files are incomplete (for 30 coins the files of February and April
    2022 lack three and two days) while the daily files for those days exist. Gaps longer
    than ``max_days`` (a coin that was delisted for a while) are left alone.
    """
    if len(df) < 2:
        return df
    step = TF_MINUTES[tf] * 60_000
    ot = df["open_time"].to_numpy(dtype="int64")
    days: set[date] = set()
    for i in (ot[1:] - ot[:-1] > step).nonzero()[0]:
        first = pd.Timestamp(int(ot[i]) + step, unit="ms").date()
        last = pd.Timestamp(int(ot[i + 1]) - step, unit="ms").date()
        if (last - first).days < max_days:
            d = first
            while d <= last:
                days.add(d)
                d = date.fromordinal(d.toordinal() + 1)
    if not days:
        return df
    sess = session or requests.Session()
    urls = [
        f"{BASE_URL}/daily/klines/{symbol}/{tf}/{symbol}-{tf}-{d.isoformat()}.zip"
        for d in sorted(days)
    ]
    with ThreadPoolExecutor(max_workers=12) as pool:
        frames = [f for f in pool.map(lambda u: _fetch_zip_csv(u, sess), urls) if f is not None]
    if not frames:
        return df
    extra = _normalise_klines(frames)
    out = pd.concat([df[extra.columns], extra], ignore_index=True)
    return out.drop_duplicates("open_time").sort_values("open_time").reset_index(drop=True)


def download_funding(
    symbol: str,
    start: date,
    end: date,
    *,
    session: requests.Session | None = None,
    workers: int = 12,
) -> pd.DataFrame:
    """Download the funding-rate history (monthly files only; the running month is absent)."""
    sess = session or requests.Session()
    months = _month_range(start, end)
    urls = [
        f"{BASE_URL}/monthly/fundingRate/{symbol}/{symbol}-fundingRate-{m}.zip" for m in months
    ]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        frames = [f for f in pool.map(lambda u: _fetch_zip_csv(u, sess), urls) if f is not None]
    if not frames:
        return pd.DataFrame(columns=["time", "rate"])
    df = pd.concat(frames, ignore_index=True)
    df = df.rename(columns={"calc_time": "time", "last_funding_rate": "rate"})
    df = df[["time", "rate"]].copy()
    df["time"] = df["time"].astype("int64")
    df["rate"] = df["rate"].astype("float64")
    return df.drop_duplicates("time").sort_values("time").reset_index(drop=True)


def parquet_path(data_dir: Path, symbol: str, name: str) -> Path:
    return Path(data_dir) / symbol / f"{name}.parquet"


def save(df: pd.DataFrame, data_dir: Path, symbol: str, name: str) -> Path:
    path = parquet_path(data_dir, symbol, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path, index=False)
    return path


def load_klines(data_dir: Path, symbol: str, tf: str) -> pd.DataFrame:
    """Load stored klines and drop any candle that was not closed at download time."""
    df = pd.read_parquet(parquet_path(data_dir, symbol, tf))
    return df.reset_index(drop=True)


def load_funding(data_dir: Path, symbol: str) -> pd.DataFrame:
    path = parquet_path(data_dir, symbol, "funding")
    if not path.exists():
        return pd.DataFrame({"time": np.array([], dtype="int64"), "rate": np.array([], dtype="float64")})
    return pd.read_parquet(path)

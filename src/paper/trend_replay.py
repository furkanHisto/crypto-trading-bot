"""Paper trading of the daily trend strategy (``trend_breakout_v1``) as a pure replay.

There is no stored state. Every run downloads the daily candles again, replays the rules
from the paper start date and rewrites the report. The outcome depends only on the data,
the config and the start date, so a missed or repeated run can never corrupt the ledger.

Rules (same as ``scripts/research/verify_trend_breakout_binance.py``, which was checked
against the original spec):

* Daily closed candles. Signal at close[i]: LONG if close > highest high of the previous
  ``n`` days and close > EMA ``ema``; SHORT mirrored.
* Entry at the open of the next day. Initial stop = close[i] -/+ ``k`` x ATR14 (Wilder).
* Trailing stop: lowest low / highest high of the last ``n // 2`` days, known at the close,
  active the next day, only ever moved in the trade's favour.
* One position per coin. Taker fee and slippage on both sides, real funding.

Paper only: this module places no orders and holds no exchange credentials.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, timedelta

import numpy as np
import pandas as pd
import requests

from src.bandretest.data import BASE_URL, KLINE_COLUMNS, _fetch_zip_csv, _month_range

DAY_MS = 86_400_000
DAY_NS = DAY_MS * 1_000_000


@dataclass(frozen=True)
class TrendParams:
    n: int = 40
    k: float = 3.0
    ema: int = 200
    taker_fee: float = 0.0006
    slippage: float = 0.0003
    min_sl_pct: float = 0.005


@dataclass
class SymbolReplay:
    symbol: str
    trades: list[dict] = field(default_factory=list)  # closed trades
    position: dict | None = None  # open position, marked at the last close
    pending: dict | None = None  # signal on the last closed candle, entry at the next open
    watch: dict | None = None  # where the last close sits relative to the breakout levels
    warnings: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- data


def _daily_urls(symbol: str, month: str, end: date) -> list[str]:
    y, m = int(month[:4]), int(month[5:])
    d, out = date(y, m, 1), []
    while d.month == m and d <= end:
        out.append(f"{BASE_URL}/daily/klines/{symbol}/1d/{symbol}-1d-{d.isoformat()}.zip")
        d += timedelta(days=1)
    return out


def fetch_daily(
    symbol: str, start: date, end: date, session: requests.Session | None = None
) -> pd.DataFrame:
    """Daily candles from the Binance public archive, ``start`` .. ``end`` inclusive.

    Complete months come from the monthly files. A month whose monthly file is not published
    yet (the running month, and the previous one in the first days of a month) comes from the
    daily files.
    """
    sess = session or requests.Session()
    months = _month_range(start, end)
    with ThreadPoolExecutor(max_workers=12) as pool:
        monthly = list(
            pool.map(
                lambda m: _fetch_zip_csv(
                    f"{BASE_URL}/monthly/klines/{symbol}/1d/{symbol}-1d-{m}.zip", sess
                ),
                months,
            )
        )
        missing = [m for m, f in zip(months, monthly, strict=True) if f is None][-2:]
        urls = [u for m in missing for u in _daily_urls(symbol, m, end)]
        daily = list(pool.map(lambda u: _fetch_zip_csv(u, sess), urls))
    frames = [f for f in monthly + daily if f is not None]
    cols = ["open_time", "open", "high", "low", "close", "volume"]
    if not frames:
        return pd.DataFrame(columns=cols)
    norm = []
    for f in frames:
        f = f.iloc[:, : len(KLINE_COLUMNS)].copy()
        f.columns = KLINE_COLUMNS[: f.shape[1]]
        norm.append(f[cols])
    df = pd.concat(norm, ignore_index=True)
    df["open_time"] = df["open_time"].astype("int64")
    df.loc[df["open_time"] > 10**14, "open_time"] //= 1000  # some files use microseconds
    df = df.drop_duplicates("open_time").sort_values("open_time").reset_index(drop=True)
    for c in cols[1:]:
        df[c] = df[c].astype("float64")
    lo = pd.Timestamp(start, tz="UTC").value // 1_000_000
    hi = pd.Timestamp(end, tz="UTC").value // 1_000_000
    return df[(df["open_time"] >= lo) & (df["open_time"] <= hi)].reset_index(drop=True)


def fetch_funding(
    symbol: str, start: date, end: date, session: requests.Session | None = None
) -> pd.DataFrame:
    """Funding rates from the archive. Only complete months exist; the running month is absent."""
    sess = session or requests.Session()
    urls = [
        f"{BASE_URL}/monthly/fundingRate/{symbol}/{symbol}-fundingRate-{m}.zip"
        for m in _month_range(start, end)
    ]
    with ThreadPoolExecutor(max_workers=12) as pool:
        frames = [f for f in pool.map(lambda u: _fetch_zip_csv(u, sess), urls) if f is not None]
    if not frames:
        return pd.DataFrame(columns=["time", "rate"])
    df = pd.concat(frames, ignore_index=True)
    df = df.rename(columns={"calc_time": "time", "last_funding_rate": "rate"})[["time", "rate"]]
    df["time"] = df["time"].astype("int64")
    df["rate"] = df["rate"].astype("float64")
    return df.drop_duplicates("time").sort_values("time").reset_index(drop=True)


# --------------------------------------------------------------------------- replay


def replay_symbol(
    symbol: str,
    df: pd.DataFrame,
    funding: pd.DataFrame,
    p: TrendParams,
    start_ns: int,
    *,
    check_gaps: bool = True,
) -> SymbolReplay:
    """Replay one coin. Only entries at or after ``start_ns`` (a day open) are taken.

    A coin with a missing day in its candles is skipped with a warning (``check_gaps``).
    """
    out = SymbolReplay(symbol)
    size = len(df)
    warm = max(p.ema, p.n)
    if size < warm + 2:
        out.warnings.append(f"{symbol}: te weinig historie ({size} dagen)")
        return out
    o, h, lo, c = (df[x].to_numpy(dtype=float) for x in ("open", "high", "low", "close"))
    open_ns = df["open_time"].to_numpy(dtype=np.int64) * 1_000_000
    if check_gaps and (np.diff(open_ns) != DAY_NS).any():
        gap = int(np.argmax(np.diff(open_ns) != DAY_NS))
        day = pd.Timestamp(open_ns[gap], tz="UTC").date()
        out.warnings.append(f"{symbol}: gat in de dagdata na {day}; munt overgeslagen")
        return out
    f_ns = funding["time"].to_numpy(dtype=np.int64) * 1_000_000
    f_cum = np.concatenate([[0.0], np.cumsum(funding["rate"].to_numpy(dtype=float))])
    f_last = int(f_ns[-1]) if f_ns.size else 0

    def funding_sum(a_ns: int, b_ns: int) -> float:
        return float(
            f_cum[np.searchsorted(f_ns, b_ns, "left")] - f_cum[np.searchsorted(f_ns, a_ns, "left")]
        )

    prev_c = np.roll(c, 1)
    tr = np.maximum(h - lo, np.maximum(np.abs(h - prev_c), np.abs(lo - prev_c)))
    tr[0] = h[0] - lo[0]
    atr = pd.Series(tr).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
    ema = pd.Series(c).ewm(span=p.ema, adjust=False).mean().to_numpy()
    hs, ls = pd.Series(h), pd.Series(lo)
    don_hi = hs.rolling(p.n).max().shift(1).to_numpy()  # max(high[i-n..i-1])
    don_lo = ls.rolling(p.n).min().shift(1).to_numpy()
    m = max(5, p.n // 2)
    exit_lo = ls.rolling(m).min().to_numpy()  # known at close[b], active on b+1
    exit_hi = hs.rolling(m).max().to_numpy()

    def signal(i: int) -> int:
        if c[i] > don_hi[i] and c[i] > ema[i]:
            return 1
        if c[i] < don_lo[i] and c[i] < ema[i]:
            return -1
        return 0

    # First signal candle: the one whose next open is the first day of the paper period.
    i = max(warm, int(np.searchsorted(open_ns, start_ns, "left")) - 1)
    in_position = False
    while i < size - 1:
        d = signal(i)
        if d == 0:
            i += 1
            continue
        sl = c[i] - d * p.k * atr[i]
        raw_entry = o[i + 1]
        fill = raw_entry * (1 + d * p.slippage)
        dist = (fill - sl) * d
        if sl <= 0 or dist < p.min_sl_pct * fill:
            i += 1
            continue
        stop, b, closed = sl, i + 1, False
        raw_exit = c[-1]
        while b < size:
            if (lo[b] <= stop) if d == 1 else (h[b] >= stop):
                raw_exit = min(o[b], stop) if d == 1 else max(o[b], stop)
                if b == i + 1:  # entry day: filled at the open, the stop is hit later
                    raw_exit = stop
                closed = True
                break
            cand = exit_lo[b] if d == 1 else exit_hi[b]
            if np.isfinite(cand) and (cand - stop) * d > 0:
                stop = cand
            b += 1
        entry_ns = int(open_ns[i + 1])
        base = {
            "symbol": symbol,
            "dir": d,
            "signal_day": pd.Timestamp(open_ns[i], tz="UTC"),
            "entry_time": pd.Timestamp(entry_ns, tz="UTC"),
            "entry": fill,
            "initial_stop": sl,
            "dist": dist,
            "sl_pct": dist / fill,
        }
        if closed:
            exit_ns = int(open_ns[b]) + DAY_NS // 2
            exit_fill = raw_exit * (1 - d * p.slippage)
            gross = d * (raw_exit - raw_entry)
            costs = (fill + exit_fill) * p.taker_fee + (raw_entry + raw_exit) * p.slippage
            fund = -d * fill * funding_sum(entry_ns, exit_ns)
            out.trades.append(
                {
                    **base,
                    "exit_time": pd.Timestamp(open_ns[b], tz="UTC"),
                    "exit_ns": exit_ns,
                    "exit": exit_fill,
                    "reason": "TRAIL" if (stop - sl) * d > 0 else "INITIAL_SL",
                    "r_gross": gross / dist,
                    "cost_r": costs / dist,
                    "funding_r": fund / dist,
                    "r_net": (gross - costs + fund) / dist,
                    "funding_complete": f_last >= exit_ns - DAY_NS,
                }
            )
            i = b + 1
            continue
        # Still open after the last closed candle: mark it at that close.
        mark_ns = int(open_ns[-1]) + DAY_NS
        gross = d * (c[-1] - raw_entry)
        costs = fill * p.taker_fee + raw_entry * p.slippage  # entry side only so far
        fund = -d * fill * funding_sum(entry_ns, mark_ns)
        out.position = {
            **base,
            "stop": stop,
            "last_close": float(c[-1]),
            "days": size - 1 - i,
            "r_open": (gross - costs + fund) / dist,
            "r_at_stop": (d * (stop - raw_entry) - costs) / dist,
            "funding_complete": f_last >= mark_ns - DAY_NS,
        }
        in_position = True
        break

    last = size - 1
    if not in_position and i <= last and open_ns[last] + DAY_NS >= start_ns:
        d = signal(last)
        sl = c[last] - d * p.k * atr[last]
        if d != 0 and sl > 0 and (c[last] - sl) * d >= p.min_sl_pct * c[last]:
            out.pending = {
                "symbol": symbol,
                "dir": d,
                "signal_day": pd.Timestamp(open_ns[last], tz="UTC"),
                "entry_day": pd.Timestamp(open_ns[last] + DAY_NS, tz="UTC"),
                "ref_price": float(c[last]),
                "stop": sl,
                "sl_pct": (c[last] - sl) * d / c[last],
            }
    out.watch = {
        "symbol": symbol,
        "close": float(c[last]),
        "trend": 1 if c[last] > ema[last] else -1,
        # Level the next close must beat for a signal, in the direction of the trend.
        "level": float(max(h[last - p.n + 1 :].max(), 0.0))
        if c[last] > ema[last]
        else float(lo[last - p.n + 1 :].min()),
    }
    out.watch["gap_pct"] = abs(out.watch["level"] / out.watch["close"] - 1) * 100
    return out


# --------------------------------------------------------------------------- portfolio


def build_ledger(
    replays: list[SymbolReplay], initial_equity: float, risk_pct: float
) -> tuple[pd.DataFrame, pd.DataFrame, float]:
    """Size every trade at ``risk_pct`` of the realised account value at its entry.

    Returns ``(closed trades, open positions, realised equity)``; both frames get the columns
    ``risk_usd``, ``qty`` and ``notional_usd``, closed trades also ``pnl_usd`` and
    ``equity_after``.
    """
    events = []
    for r in replays:
        for t in r.trades:
            events.append((int(t["entry_time"].value), 1, "entry", t))
            events.append((t["exit_ns"], 0, "exit", t))
        if r.position is not None:
            events.append((int(r.position["entry_time"].value), 1, "entry", r.position))
    events.sort(key=lambda e: (e[0], e[1], e[3]["symbol"]))
    equity = initial_equity
    for _, _, kind, t in events:
        if kind == "entry":
            t["risk_usd"] = equity * risk_pct
            t["qty"] = t["risk_usd"] / t["dist"]
            t["notional_usd"] = t["qty"] * t["entry"]
        else:
            t["pnl_usd"] = t["r_net"] * t["risk_usd"]
            equity += t["pnl_usd"]
            t["equity_after"] = equity
    closed = pd.DataFrame([t for r in replays for t in r.trades])
    if not closed.empty:
        closed = closed.sort_values(["exit_ns", "symbol"]).reset_index(drop=True)
    opened = pd.DataFrame([r.position for r in replays if r.position is not None])
    if not opened.empty:
        opened["pnl_open_usd"] = opened["r_open"] * opened["risk_usd"]
        opened = opened.sort_values(["entry_time", "symbol"]).reset_index(drop=True)
    return closed, opened, equity

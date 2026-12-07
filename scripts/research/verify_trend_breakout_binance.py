"""Independent check of Track 1A (`trend_breakout_v1`) on Binance USDT-M perp history.

Re-implements the frozen rules from SPEC.md from scratch (it does not import
src/strategy/trend_breakout.py), so a bug in one implementation cannot hide in both:

* 1d closed candles; signal at close[i]: LONG if close > max(high[i-N..i-1]) and
  close > EMA200; SHORT if close < min(low[i-N..i-1]) and close < EMA200.
* Entry at the next day's open. Initial stop = close[i] -/+ k * ATR14[i] (Wilder).
* Trailing stop: min(low) / max(high) of the last N // 2 days, known at the close and
  active the next day; it only moves in the trade's favour. Gap-aware stop fills.
* One position per symbol. Costs: taker fee and slippage on both sides, real funding.

The spec was validated by its author on 2023-12 .. 2026-12 for seven coins only. This
script also runs the years before that window and coins outside that set.

Usage:
    python scripts/research/verify_trend_breakout_binance.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.bandretest.data import load_funding, load_klines

SPEC_COINS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT", "AVAXUSDT"]
OTHER_COINS = ["ZECUSDT", "ADAUSDT", "DOGEUSDT", "LTCUSDT", "DOTUSDT", "BCHUSDT", "TRXUSDT"]
EXCLUDE = {"XAUUSDT", "XAGUSDT"}  # not crypto, and only listed in 2025
SPEC_START = "2023-12-01"  # start of the window the spec was validated on
TAKER_FEE, SLIPPAGE, MIN_SL_PCT = 0.0006, 0.0003, 0.005
DAY_NS = 86_400 * 10**9


def run_symbol(
    data_dir: Path, symbol: str, n: int, k: float, ema_period: int = 200, end: str | None = None
) -> list[dict]:
    df = load_klines(data_dir, symbol, "1d")
    if end is not None:  # pretend the data stops here (look-ahead check)
        df = df[df["open_time"] < pd.Timestamp(end, tz="UTC").value // 1_000_000].reset_index(
            drop=True
        )
    if len(df) < max(ema_period, n) + 2:
        return []
    o, h, lo, c = (df[x].to_numpy(dtype=float) for x in ("open", "high", "low", "close"))
    open_ns = df["open_time"].to_numpy(dtype=np.int64) * 1_000_000
    fund = load_funding(data_dir, symbol)
    f_ns = fund["time"].to_numpy(dtype=np.int64) * 1_000_000
    f_cum = np.concatenate([[0.0], np.cumsum(fund["rate"].to_numpy(dtype=float))])

    def funding_sum(a_ns: int, b_ns: int) -> float:
        return float(
            f_cum[np.searchsorted(f_ns, b_ns, "left")] - f_cum[np.searchsorted(f_ns, a_ns, "left")]
        )

    prev_c = np.roll(c, 1)
    tr = np.maximum(h - lo, np.maximum(np.abs(h - prev_c), np.abs(lo - prev_c)))
    tr[0] = h[0] - lo[0]
    atr = pd.Series(tr).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
    ema = pd.Series(c).ewm(span=ema_period, adjust=False).mean().to_numpy()
    hs, ls = pd.Series(h), pd.Series(lo)
    don_hi = hs.rolling(n).max().shift(1).to_numpy()  # max(high[i-n..i-1])
    don_lo = ls.rolling(n).min().shift(1).to_numpy()
    m = max(5, n // 2)
    exit_lo = ls.rolling(m).min().to_numpy()  # known at close[b], active on b+1
    exit_hi = hs.rolling(m).max().to_numpy()

    trades: list[dict] = []
    size = len(c)
    i = max(ema_period, n)
    while i < size - 1:
        d = (
            1
            if (c[i] > don_hi[i] and c[i] > ema[i])
            else (-1 if (c[i] < don_lo[i] and c[i] < ema[i]) else 0)
        )
        if d == 0:
            i += 1
            continue
        sl = c[i] - d * k * atr[i]
        raw_entry = o[i + 1]
        fill = raw_entry * (1 + d * SLIPPAGE)
        dist = (fill - sl) * d
        if sl <= 0 or dist < MIN_SL_PCT * fill:
            i += 1
            continue
        stop, b, reason = sl, i + 1, "END_OF_DATA"
        raw_exit = c[-1]
        while b < size:
            if (lo[b] <= stop) if d == 1 else (h[b] >= stop):
                raw_exit = min(o[b], stop) if d == 1 else max(o[b], stop)
                if b == i + 1:  # entry day: we were filled at the open, the stop is hit later
                    raw_exit = stop
                reason = "TRAIL" if (stop - sl) * d > 0 else "INITIAL_SL"
                break
            cand = exit_lo[b] if d == 1 else exit_hi[b]
            if np.isfinite(cand) and (cand - stop) * d > 0:
                stop = cand
            b += 1
        b = min(b, size - 1)
        exit_fill = raw_exit * (1 - d * SLIPPAGE)
        exit_ns = open_ns[b] + (DAY_NS if reason == "END_OF_DATA" else DAY_NS // 2)
        gross = d * (raw_exit - raw_entry)
        costs = (fill + exit_fill) * TAKER_FEE + raw_entry * SLIPPAGE + raw_exit * SLIPPAGE
        funding = -d * fill * funding_sum(int(open_ns[i + 1]), int(exit_ns))
        trades.append(
            {
                "symbol": symbol,
                "dir": d,
                "entry_time": pd.Timestamp(open_ns[i + 1], tz="UTC"),
                "exit_time": pd.Timestamp(open_ns[b], tz="UTC"),
                "reason": reason,
                "sl_pct": dist / fill,
                "r_gross": gross / dist,
                "cost_r": costs / dist,
                "funding_r": funding / dist,
                "r_net": (gross - costs + funding) / dist,
                "entry_day": int(open_ns[i + 1] // DAY_NS),
                "exit_day": int(open_ns[b] // DAY_NS),
                "fill": fill,
                "dist": dist,
            }
        )
        i = b + 1 if reason != "END_OF_DATA" else size
    return trades


def summarize(d: pd.DataFrame) -> dict:
    r = d.sort_values("exit_time")["r_net"].to_numpy()
    if len(r) == 0:
        return {"trades": 0}
    cum = np.concatenate([[0.0], np.cumsum(r)])
    wins, losses = r[r > 0].sum(), -r[r < 0].sum()
    se = 1.96 * r.std(ddof=1) / np.sqrt(len(r)) if len(r) > 1 else np.nan
    return {
        "trades": len(r),
        "win%": round(100 * (r > 0).mean(), 1),
        "avgR": round(r.mean(), 3),
        "+/-": round(se, 3),
        "totR": round(r.sum(), 1),
        "PF": round(wins / losses, 2) if losses else np.inf,
        "maxDD_R": round((np.maximum.accumulate(cum) - cum).max(), 1),
        "ex_best3": round(np.sort(r)[:-3].mean(), 3) if len(r) > 3 else np.nan,
    }


def clustered_interval(d: pd.DataFrame, draws: int = 5000) -> str:
    """95% interval of the mean R per trade when whole entry months are resampled.

    Trades opened in the same month tend to win or lose together, so the plain
    ``1.96 * sd / sqrt(n)`` margin is too narrow. Resampling months keeps that link.
    """
    m = d.groupby(d["entry_time"].dt.tz_localize(None).dt.to_period("M"))["r_net"].agg(
        ["sum", "count"]
    )
    m = m.reindex(pd.period_range(m.index.min(), m.index.max(), freq="M"), fill_value=0)
    tot, cnt = m["sum"].to_numpy(), m["count"].to_numpy()
    pick = np.random.default_rng(1).integers(0, len(tot), (draws, len(tot)))
    means = tot[pick].sum(axis=1) / np.maximum(cnt[pick].sum(axis=1), 1)
    lo, hi = np.percentile(means, [2.5, 97.5])
    return f"{d['r_net'].mean():+.3f} R, per maand geclusterd 95%: {lo:+.3f} tot {hi:+.3f} (n={len(d)})"


def equity_curve(data_dir: Path, trades: pd.DataFrame, risk: float = 0.01) -> pd.Series:
    """Daily account value (start = 1.0), open trades marked to the daily close.

    Each trade risks ``risk`` of the account value at its entry; profits compound.
    """
    closes = {}
    for sym in trades["symbol"].unique():
        df = load_klines(data_dir, sym, "1d")
        closes[sym] = pd.Series(
            df["close"].to_numpy(dtype=float),
            index=(df["open_time"].to_numpy(dtype=np.int64) // 86_400_000),
        )
    days = range(int(trades["entry_day"].min()), int(trades["exit_day"].max()) + 1)
    by_entry = trades.groupby("entry_day")
    realized, equity_prev, open_trades, out = 1.0, 1.0, [], {}
    for day in days:
        if day in by_entry.groups:
            for t in by_entry.get_group(day).itertuples():
                open_trades.append((t, risk * equity_prev))
        unreal, still = 0.0, []
        for t, stake in open_trades:
            if t.exit_day <= day:
                realized += stake * t.r_net
            else:
                px = closes[t.symbol].get(day, np.nan)
                if np.isfinite(px):
                    unreal += stake * t.dir * (px - t.fill) / t.dist
                still.append((t, stake))
        open_trades = still
        equity_prev = realized + unreal
        out[pd.Timestamp(day * DAY_NS, tz="UTC")] = equity_prev
    return pd.Series(out)


def curve_stats(eq: pd.Series) -> dict:
    years = (eq.index[-1] - eq.index[0]).days / 365.25
    dd = 1 - eq / eq.cummax()
    trough = dd.idxmax()
    peak = eq[:trough].idxmax()
    back = eq[trough:][eq[trough:] >= eq[peak]]
    return {
        "eind": round(float(eq.iloc[-1]), 2),
        "per_jaar%": round(100 * (eq.iloc[-1] ** (1 / years) - 1), 1),
        "maxDD%": round(100 * float(dd.max()), 1),
        "top": str(peak.date()),
        "dal": str(trough.date()),
        "hersteld": str(back.index[0].date()) if len(back) else "nog niet",
        "jaren_verlies": int((eq.resample("YE").last().pct_change().dropna() < 0).sum()),
    }


def lookahead_check(data_dir: Path, symbols: list[str], n: int, k: float, cut: str) -> None:
    """Trades closed before ``cut`` must be identical with and without the later data."""
    cols = ["symbol", "dir", "entry_time", "exit_time", "reason", "r_net"]
    cut_ts = pd.Timestamp(cut, tz="UTC")
    full = pd.DataFrame([t for s in symbols for t in run_symbol(data_dir, s, n, k)])
    part = pd.DataFrame([t for s in symbols for t in run_symbol(data_dir, s, n, k, end=cut)])
    a = full[(full["exit_time"] < cut_ts) & (full["reason"] != "END_OF_DATA")][cols].reset_index(
        drop=True
    )
    b = part[part["reason"] != "END_OF_DATA"][cols].reset_index(drop=True)
    same = len(a) == len(b) and a.equals(b)
    print(
        f"Controle vooruitkijken (data afgekapt op {cut}): {len(a)} trades,",
        "gelijk" if same else "VERSCHIL",
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data/binance")
    ap.add_argument("--n", type=int, default=40)
    ap.add_argument("--k", type=float, default=3.0)
    ap.add_argument("--grid", action="store_true", help="also show neighbouring N and k values")
    ap.add_argument(
        "--universe",
        action="store_true",
        help="also run every other coin in the data dir (fetch the 2020 listings first)",
    )
    a = ap.parse_args()
    data_dir = Path(a.data_dir)
    pd.set_option("display.width", 200)

    def run(n: int, k: float) -> pd.DataFrame:
        rows = [t for s in SPEC_COINS + OTHER_COINS for t in run_symbol(data_dir, s, n, k)]
        df = pd.DataFrame(rows)
        df["groep"] = np.where(
            df["symbol"].isin(SPEC_COINS), "7 munten uit de spec", "7 andere munten"
        )
        df["periode"] = np.where(
            df["entry_time"] < pd.Timestamp(SPEC_START, tz="UTC"),
            "voor 2023-12 (nieuw)",
            "2023-12 t/m 2026-12 (spec)",
        )
        return df

    df = run(a.n, a.k)
    print(f"N={a.n}, k={a.k}; R = resultaat als veelvoud van het risico, na kosten en funding\n")
    print(
        pd.DataFrame(
            {key: summarize(g) for key, g in df.groupby(["groep", "periode"])}
        ).T.to_string(),
        "\n",
    )
    print("Alles samen:", summarize(df))
    print("Zonder nog open trades:", summarize(df[df["reason"] != "END_OF_DATA"]))
    print("Long:", summarize(df[df["dir"] == 1]), "\nShort:", summarize(df[df["dir"] == -1]), "\n")
    print(
        "Per jaar:\n",
        pd.DataFrame(
            {y: summarize(g) for y, g in df.groupby(df["entry_time"].dt.year)}
        ).T.to_string(),
        "\n",
    )
    print(
        "Per munt:\n",
        pd.DataFrame({s: summarize(g) for s, g in df.groupby("symbol")}).T.to_string(),
        "\n",
    )
    print(
        "Per uitstap:\n",
        df.groupby("reason")["r_net"].agg(["count", "mean", "sum"]).round(2).to_string(),
    )
    print(
        "Gemiddelde stopafstand:",
        round(100 * df["sl_pct"].mean(), 1),
        "%  kosten per trade:",
        round(df["cost_r"].mean(), 3),
        "R  funding per trade:",
        round(df["funding_r"].mean(), 3),
        "R",
    )
    print("\nRekeningcurve (1% risico per trade, winst telt mee, open trades op dagkoers):")
    curves = {
        "alle 14 munten": df,
        "7 munten uit de spec": df[df["symbol"].isin(SPEC_COINS)],
        "7 andere munten": df[~df["symbol"].isin(SPEC_COINS)],
        "alle 14, vanaf 2022": df[df["entry_time"] >= pd.Timestamp("2022-01-01", tz="UTC")],
        "alle 14, alleen long": df[df["dir"] == 1],
        "alle 14, alleen short": df[df["dir"] == -1],
    }
    print(
        pd.DataFrame(
            {name: curve_stats(equity_curve(data_dir, d)) for name, d in curves.items()}
        ).T.to_string()
    )
    print(
        "\nBeste 10 trades:\n",
        df.nlargest(10, "r_net")[["symbol", "dir", "entry_time", "exit_time", "r_net"]].to_string(
            index=False
        ),
    )
    print(
        f"Aandeel van de beste 10 trades in de totale winst: {100 * df.nlargest(10, 'r_net')['r_net'].sum() / df['r_net'].sum():.0f}%\n"
    )
    lookahead_check(data_dir, SPEC_COINS + OTHER_COINS, a.n, a.k, "2024-07-01")
    print("\nMarge met samenhang tussen trades (hele maanden opnieuw getrokken):")
    print("  14 munten:", clustered_interval(df))
    if a.universe:
        rest = sorted(
            p.name
            for p in data_dir.iterdir()
            if (p / "1d.parquet").exists() and p.name not in EXCLUDE | set(SPEC_COINS + OTHER_COINS)
        )
        u = pd.DataFrame([t for s in rest for t in run_symbol(data_dir, s, a.n, a.k)])
        print(
            f"\nOverige munten die Binance in 2020 als future had ({u['symbol'].nunique()} met genoeg data):"
        )
        parts = {
            "alles": u,
            "long": u[u["dir"] == 1],
            "short": u[u["dir"] == -1],
            "voor 2023-12": u[u["entry_time"] < pd.Timestamp(SPEC_START, tz="UTC")],
            "vanaf 2023-12": u[u["entry_time"] >= pd.Timestamp(SPEC_START, tz="UTC")],
        }
        print(pd.DataFrame({name: summarize(d) for name, d in parts.items()}).T.to_string())
        print(
            "Per jaar:\n",
            pd.DataFrame(
                {y: summarize(g) for y, g in u.groupby(u["entry_time"].dt.year)}
            ).T.to_string(),
        )
        per_coin = u.groupby("symbol")["r_net"].sum()
        print(
            f"Munten met winst: {(per_coin > 0).sum()} van {len(per_coin)}; mediaan per munt {per_coin.median():.1f}R"
        )
        print("Rekeningcurve 0,2% risico:", curve_stats(equity_curve(data_dir, u, risk=0.002)))
        both = pd.concat([df, u])
        print("Alle munten samen:", summarize(both))
        y22 = pd.Timestamp("2022-01-01", tz="UTC")
        print("  65 overige:", clustered_interval(u))
        print("  65 overige vanaf 2022:", clustered_interval(u[u["entry_time"] >= y22]))
        print("  alle munten:", clustered_interval(both))
        print("  alle munten vanaf 2022:", clustered_interval(both[both["entry_time"] >= y22]))
        print("  alle munten long:", clustered_interval(both[both["dir"] == 1]))
        print("  alle munten short:", clustered_interval(both[both["dir"] == -1]))
        print(
            "  long:",
            summarize(both[both["dir"] == 1]),
            "\n  short:",
            summarize(both[both["dir"] == -1]),
        )
        best = both.nlargest(max(1, len(both) // 100), "r_net")["r_net"].sum()
        print(
            f"  aandeel van de beste 1% trades in de winst: {100 * best / both['r_net'].sum():.0f}%"
        )
        print("Rekeningcurve 0,25% risico:", curve_stats(equity_curve(data_dir, both, risk=0.0025)))
    if a.grid:
        print("\nBuurwaarden (gemiddelde R per trade, alle munten en jaren):")
        tab = {
            f"N={n}": {f"k={k:g}": summarize(run(n, k))["avgR"] for k in (2.0, 3.0, 4.0)}
            for n in (20, 30, 40, 55, 80)
        }
        print(pd.DataFrame(tab).T.to_string())


if __name__ == "__main__":
    main()

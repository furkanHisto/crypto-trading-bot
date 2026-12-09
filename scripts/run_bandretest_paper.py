"""Daily paper run of the two band-retest setups that survived the backtests.

Paper only. Nothing is sent to an exchange and no credentials are used.

The rules were frozen on 2026-12-09 and are spelled out below (``SETUPS``); a test pins them so
that later research cannot change them unnoticed. Every run downloads the newest closed 5m
candles from the public Binance archive, replays the whole history with the frozen rules and
reports the trades entered on or after ``PAPER_START``: the first candle that was never
used in any backtest. The replay is stateless: the same data always gives the same trades.

Setups:

A  "5m na grote dagcandle": band retest on 5m, only in the first 24 hours after the daily
   move became "really big" (see ``build_gates``: ``big_24h``). Half out at +1R, a quarter
   at +2R, the rest at the nearest support/resistance level; stop to the entry at +1R, then
   it follows the middle of the 5m band. Weekly zones without the "two matching wicks" kind.
B  "dag-retest": band retest on the daily chart with the nearest big daily top/bottom as
   target; first half out there, second half trails behind the weekly band.

BTC and ETH are the test itself; the 12 other coins run along as a control group.

Usage:
    python scripts/run_bandretest_paper.py                 # data up to the last full UTC day
    python scripts/run_bandretest_paper.py --end 2026-12-08
    python scripts/run_bandretest_paper.py --no-download   # replay the cached data only
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pandas as pd
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.research.btc_setup_score import build_gates, day_ctx
from src.bandretest.data import (
    download_funding,
    download_klines,
    load_funding,
    parquet_path,
    save,
)
from src.bandretest.engine import Params, run_stream, symbol_from_5m, trades_frame

RULES_FROZEN = "2026-12-09"
PAPER_START = pd.Timestamp("2026-12-06", tz="UTC")  # the backtests used data up to 2026-12-05
DATA_START = date(2020, 1, 1)
MAIN = ("BTCUSDT", "ETHUSDT")
CONTROL = ("SOLUSDT", "XRPUSDT", "BNBUSDT", "ZECUSDT", "ADAUSDT", "DOGEUSDT", "LINKUSDT",
           "LTCUSDT", "AVAXUSDT", "DOTUSDT", "BCHUSDT", "TRXUSDT")
RISK_USD = 50.0  # only to show R as money: a fixed $50 risked per trade

# Setup A: 5m retest after a really big daily candle, profit in three steps.
PARAMS_A = replace(
    Params(),
    breakout_mode="full_candle", sl_min_pct=0.02, sl_max_pct=0.02,
    zone_touch=False, zone_flip_filter=True, two_step=True,  # two_step is unused by the ladder
    ladder_r=(1.0, 2.0), ladder_frac=(0.5, 0.25), tp_band_stop=0.5,
)
# Setup B: daily retest, big daily top/bottom as target, two-step exit with a wide runner.
PARAMS_B = replace(
    Params(),
    breakout_mode="close", sl_min_pct=0.02, sl_max_pct=0.10, retest_window=0,
    htf_inside_filter=False, zone_filter=False, zone_flip_filter=False, zone_touch=True,
    two_step=True, target_levels="swing",
)
# name -> (entry timeframe, parameters, gate key or None, short description)
SETUPS: dict[str, tuple[str, Params, str | None, str]] = {
    "A": ("5m", PARAMS_A, "big_24h", "5m na grote dagcandle"),
    "B": ("1d", PARAMS_B, None, "dag-retest"),
}
# What the backtest gave (2020-01 to 2026-12-05): trades per year and average R per trade.
EXPECTED = {
    ("A", "BTC + ETH"): (7, 0.43), ("A", "12 andere munten"): (53, 0.02),
    ("B", "BTC + ETH"): (25, 0.94), ("B", "12 andere munten"): (221, 0.54),
}


def nl(text: str) -> str:
    """Dutch number format: 1.234,5 instead of 1,234.5."""
    return text.replace(",", "\x00").replace(".", ",").replace("\x00", ".")


def px(v: float) -> str:
    if v >= 1000:
        return nl(f"{v:,.0f}")
    if v >= 1:
        return nl(f"{v:,.2f}")
    return nl(f"{v:.4g}")


def r_txt(v: float) -> str:
    return nl(f"{v:+.2f}").replace("-", "−") + "R"


def when(t: pd.Timestamp) -> str:
    return f"{t:%Y-%m-%d %H:%M}"


def update_symbol(data_dir: Path, symbol: str, end: date, sess: requests.Session) -> pd.DataFrame:
    """Bring the cached 5m candles and funding of ``symbol`` up to ``end`` and return the candles."""
    path = parquet_path(data_dir, symbol, "5m")
    old = pd.read_parquet(path) if path.exists() else None
    if old is not None and len(old):
        last_day = pd.Timestamp(int(old["open_time"].iloc[-1]), unit="ms").date()
        if last_day < end:
            new = download_klines(symbol, "5m", last_day, end, session=sess)
            old = (pd.concat([old[new.columns], new], ignore_index=True)
                   .drop_duplicates("open_time", keep="last").sort_values("open_time").reset_index(drop=True))
            save(old, data_dir, symbol, "5m")
            save(download_funding(symbol, DATA_START, end, session=sess), data_dir, symbol, "funding")
        return old
    df = download_klines(symbol, "5m", DATA_START, end, session=sess)
    save(df, data_dir, symbol, "5m")
    save(download_funding(symbol, DATA_START, end, session=sess), data_dir, symbol, "funding")
    return df


def last_full_day(df: pd.DataFrame) -> date:
    """The last UTC day of which all 288 five-minute candles are present."""
    day = pd.to_datetime(df["open_time"], unit="ms").dt.floor("D")
    counts = day.tail(3 * 288).value_counts()
    full = counts[counts == 288].index
    return full.max().date()


def _replay(args: tuple[str, str, str]) -> tuple[pd.DataFrame, dict[str, int]]:
    """All trades of one coin under both setups, and whether setup A's window is open now."""
    data_dir, symbol, end_iso = args
    cutoff = (pd.Timestamp(end_iso) + pd.Timedelta(days=1)).value // 1_000_000
    df5 = pd.read_parquet(parquet_path(Path(data_dir), symbol, "5m"))
    df5 = df5[df5["open_time"] < cutoff].reset_index(drop=True)
    sd = symbol_from_5m(symbol, df5, load_funding(Path(data_dir), symbol))
    ctx = day_ctx(sd.tfs["1d"])
    frames, window = [], {}
    for name, (tf, p, gate_key, _) in SETUPS.items():
        gate = build_gates(sd, ctx, tf)[gate_key] if gate_key else None
        if gate is not None:
            window[name] = int(gate[-1])
        df = trades_frame(run_stream(sd, tf, p, gate=gate, record=True)[0])
        if len(df):
            df["setup"], df["symbol"] = name, symbol
            frames.append(df)
    out = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    return out, window


def collect(data_dir: Path, symbols: tuple[str, ...], end: date, workers: int
            ) -> tuple[pd.DataFrame, dict[str, dict[str, int]]]:
    with ProcessPoolExecutor(max_workers=workers) as pool:
        res = list(pool.map(_replay, [(str(data_dir), s, end.isoformat()) for s in symbols]))
    trades = pd.concat([r[0] for r in res], ignore_index=True)
    trades["group"] = trades["symbol"].map(lambda s: "BTC + ETH" if s in MAIN else "12 andere munten")
    trades["open"] = trades["reason"] == "EOD"
    return trades, {s: r[1] for s, r in zip(symbols, res)}


def trade_row(t: pd.Series) -> str:
    side = "long" if t["dir"] == 1 else "short"
    target = px(t["target"]) if pd.notna(t["target"]) else "–"
    return (f"| {t['setup']} | {t['symbol'].replace('USDT', '')} | {side} | {when(t['entry_time'])} | "
            f"{px(t['entry'])} | {px(t['sl'])} | {target} | ")


REASONS = {"SL": "eerste stop-loss", "BE": "stop op de instap", "BAND": "stop in het midden van de band",
           "TP": "doel", "TRAIL": "meeschuivende stop", "TRAIL2": "ruime meeschuivende stop"}


def write_report(out: Path, trades: pd.DataFrame, window: dict[str, dict[str, int]], end: date) -> str:
    paper = trades[trades["entry_time"] >= PAPER_START].sort_values("entry_time")
    closed, open_ = paper[~paper["open"]], paper[paper["open"]]
    before = trades[(trades["entry_time"] < PAPER_START) & trades["open"]].sort_values("entry_time")
    days = max((pd.Timestamp(end, tz="UTC") - PAPER_START).days + 1, 1)
    now = datetime.now(UTC)
    lines = [
        "# Papieren test band-retest",
        "",
        f"Stand na de candles tot en met **{end.isoformat()}** (UTC). Bijgewerkt op {now:%Y-%m-%d %H:%M} UTC.",
        "",
        "Dit is een test op papier: er worden geen orders geplaatst en er is geen echt geld mee gemoeid.",
        "",
        (f"De regels staan vast sinds {RULES_FROZEN}. De test telt trades vanaf "
        f"{PAPER_START:%Y-%m-%d}: de eerste candle die in geen enkele backtest is gebruikt. "
        f"Dat is nu {days} dag{'en' if days != 1 else ''}."),
        "",
        "## De twee opzetten",
        "",
        ("* **A — 5m na een echt grote dagcandle.** Retest van de 5m-band, alleen in de eerste 24 uur "
        "nadat de dagbeweging \"echt groot\" werd. 50% winst nemen op 1R, 25% op 2R, de rest op het "
        "steun- of weerstandsniveau. Stop bij 1R naar de instap, daarna in het midden van de band."),
        ("* **B — dag-retest.** Retest van de dagband met de dichtste grote dagtop of -bodem als doel. "
        "Eerste helft daar uit, tweede helft loopt door met een ruime stop achter de weekband."),
        "",
        "BTC en ETH zijn de eigenlijke test. De 12 andere munten lopen mee als controle.",
        "",
        "## Stand",
        "",
        "| Opzet | Munten | Gesloten trades | Winst | Som | Gemiddeld | Bij $50 risico per trade | Open |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for name, (_, _, _, label) in SETUPS.items():
        for group in ("BTC + ETH", "12 andere munten"):
            c = closed[(closed["setup"] == name) & (closed["group"] == group)]
            o = open_[(open_["setup"] == name) & (open_["group"] == group)]
            if len(c):
                win = nl(f"{100 * (c['r_net'] > 0).mean():.0f}") + "%"
                tot, avg = r_txt(c["r_net"].sum()), r_txt(c["r_net"].mean())
                usd = nl(f"{c['r_net'].sum() * RISK_USD:+,.0f}").replace("-", "−").replace("+", "+$").replace("−", "−$")
            else:
                win = tot = avg = usd = "–"
            lines.append(f"| {name} ({label}) | {group} | {len(c)} | {win} | {tot} | {avg} | {usd} | {len(o)} |")
    lines += [
        "",
        "Wat de backtest gaf (2020 tot en met 5 dec 2026), om mee te vergelijken:",
        "",
        "| Opzet | Munten | Trades per jaar | Gemiddeld per trade |",
        "|---|---|---|---|",
    ]
    for (name, group), (per_year, avg) in EXPECTED.items():
        lines.append(f"| {name} | {group} | ongeveer {per_year} | {r_txt(avg)} |")
    lines += [
        "",
        ("Let op: opzet A geeft op BTC + ETH maar ongeveer 7 trades per jaar. Het duurt dus lang voor "
        "deze test iets zegt; een paar trades bewijzen niets, in geen van beide richtingen."),
        "",
        "## Venster van opzet A",
        "",
    ]
    open_now = [(s, d) for s, w in window.items() if (d := w.get("A", 0)) != 0]
    if open_now:
        lines.append("Op dit moment mag de bot 5m-trades openen (binnen 24 uur na een echt grote dagcandle):")
        lines.append("")
        lines += [f"* {s.replace('USDT', '')}: alleen {'long' if d == 1 else 'short'}" for s, d in open_now]
    else:
        lines.append("Dicht voor alle munten: er was de laatste 24 uur nergens een echt grote dagcandle.")
    lines += ["", f"## Open posities ({len(open_)})", ""]
    if len(open_):
        lines += ["| Opzet | Munt | Kant | Instap (UTC) | Prijs | Eerste stop | Doel | Stop nu | Al gesloten | Stand nu |",
                  "|---|---|---|---|---|---|---|---|---|---|"]
        for _, t in open_.iterrows():
            stop_now = t["stops"][-1][2] if t["stops"] else t["sl"]
            done = sum(fr for _, _, fr in t["exits"][:-1])
            lines.append(trade_row(t) + f"{px(stop_now)} | {nl(f'{100 * done:.0f}')}% | {r_txt(t['r_net'])} |")
    else:
        lines.append("Geen.")
    lines += ["", f"## Gesloten trades ({len(closed)})", ""]
    if len(closed):
        lines += ["| Opzet | Munt | Kant | Instap (UTC) | Prijs | Eerste stop | Doel | Uit (UTC) | Laatste uitstap | Resultaat |",
                  "|---|---|---|---|---|---|---|---|---|---|"]
        for _, t in closed.iloc[::-1].head(40).iterrows():
            lines.append(trade_row(t) + f"{when(t['exit_time'])} | {REASONS.get(t['reason'], t['reason'])} | "
                         f"{r_txt(t['r_net'])} |")
        if len(closed) > 40:
            lines += ["", f"De 40 laatste van {len(closed)}; alle trades staan in `trades.csv`."]
    else:
        lines.append("Nog geen.")
    lines += ["", f"## Liepen al vóór de start ({len(before)}; tellen niet mee)", ""]
    if len(before):
        lines += ["| Opzet | Munt | Kant | Instap (UTC) | Prijs | Eerste stop | Doel | Stand nu |",
                  "|---|---|---|---|---|---|---|---|"]
        for _, t in before.iterrows():
            lines.append(trade_row(t) + f"{r_txt(t['r_net'])} |")
        lines += ["", "Zolang zo'n positie open staat, opent de bot op die munt en timeframe geen nieuwe."]
    else:
        lines.append("Geen.")
    out.mkdir(parents=True, exist_ok=True)
    text = "\n".join(lines) + "\n"
    (out / "STATUS.md").write_text(text, encoding="utf-8")
    cols = ["setup", "symbol", "group", "dir", "entry_time", "entry", "sl", "target", "exit_time",
            "exit_price", "reason", "r_net", "open"]
    paper[cols].to_csv(out / "trades.csv", index=False, float_format="%.6g")
    return text


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--end", default="", help="last full UTC day to include; default: yesterday")
    ap.add_argument("--data-dir", default="data/binance")
    ap.add_argument("--out", default="paper/band_retest")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--no-download", action="store_true")
    a = ap.parse_args()
    end = date.fromisoformat(a.end) if a.end else datetime.now(UTC).date() - timedelta(days=1)
    data_dir, symbols = Path(a.data_dir), MAIN + CONTROL
    sess = requests.Session()
    last: dict[str, date] = {}
    for s in symbols:
        df = (pd.read_parquet(parquet_path(data_dir, s, "5m")) if a.no_download
              else update_symbol(data_dir, s, end, sess))
        last[s] = min(last_full_day(df), end)
        print(f"{s}: 5m candles tot en met {last[s]}", flush=True)
    usable = min(last.values())
    if usable < end:  # the archive normally runs one or two days behind
        lag = (end - usable).days
        print(f"{'WAARSCHUWING' if lag > 2 else 'Let op'}: het archief loopt tot {usable}, "
              f"gevraagd was {end} ({lag} dag{'en' if lag != 1 else ''} achter).")
    trades, window = collect(data_dir, symbols, usable, a.workers)
    text = write_report(Path(a.out), trades, window, usable)
    print(text.split("## Venster")[0])


if __name__ == "__main__":
    main()

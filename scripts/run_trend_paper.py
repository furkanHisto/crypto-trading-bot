"""Daily paper run of the trend strategy: download, replay, write the report.

Paper only. Nothing is sent to an exchange and no credentials are used.

Usage:
    python scripts/run_trend_paper.py                      # data up to yesterday (UTC)
    python scripts/run_trend_paper.py --end 2026-12-06
    python scripts/run_trend_paper.py --start 2026-06-01 --out /tmp/try   # what-if, other folder
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pandas as pd
import requests
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.paper.trend_replay import (
    SymbolReplay,
    TrendParams,
    build_ledger,
    fetch_daily,
    fetch_funding,
    replay_symbol,
)


def nl(text: str) -> str:
    """Dutch number format: 1.234,5 instead of 1,234.5."""
    return text.replace(",", "\x00").replace(".", ",").replace("\x00", ".")


def px(v: float) -> str:
    """Price with enough digits for both BTC and sub-cent coins."""
    if v >= 1000:
        return nl(f"{v:,.0f}")
    if v >= 1:
        return nl(f"{v:,.2f}")
    return nl(f"{v:.4g}")


def usd(v: float) -> str:
    body = nl(f"{abs(v):,.0f}" if abs(v) >= 100 else f"{abs(v):,.2f}")
    return ("-$" if v < 0 else "$") + body


def num(v: float, spec: str) -> str:
    return nl(format(v, spec))


def side(d: int) -> str:
    return "long" if d == 1 else "short"


def load_all(
    cfg: dict, end: date, cache: Path | None
) -> dict[str, tuple[pd.DataFrame, pd.DataFrame]]:
    start = date.fromisoformat(str(cfg["data_start"]))
    sess = requests.Session()

    def one(sym: str) -> tuple[str, pd.DataFrame, pd.DataFrame]:
        return sym, fetch_daily(sym, start, end, sess), fetch_funding(sym, start, end, sess)

    with ThreadPoolExecutor(max_workers=4) as pool:
        data = {s: (k, f) for s, k, f in pool.map(one, cfg["symbols"])}
    if cache is not None:
        cache.mkdir(parents=True, exist_ok=True)
        for s, (k, f) in data.items():
            k.to_parquet(cache / f"{s}_1d.parquet", index=False)
            f.to_parquet(cache / f"{s}_funding.parquet", index=False)
    return data


def load_cache(cfg: dict, cache: Path, end: date) -> dict[str, tuple[pd.DataFrame, pd.DataFrame]]:
    hi = pd.Timestamp(end, tz="UTC").value // 1_000_000
    out = {}
    for s in cfg["symbols"]:
        k = pd.read_parquet(cache / f"{s}_1d.parquet")
        out[s] = (
            k[k["open_time"] <= hi].reset_index(drop=True),
            pd.read_parquet(cache / f"{s}_funding.parquet"),
        )
    return out


def write_report(
    out: Path,
    cfg: dict,
    replays: list[SymbolReplay],
    closed: pd.DataFrame,
    opened: pd.DataFrame,
    realised: float,
    last_day: date,
    start: date,
    now: datetime,
) -> str:
    init = float(cfg["initial_equity_usd"])
    risk = float(cfg["risk_per_trade_pct"])
    open_pnl = float(opened["pnl_open_usd"].sum()) if not opened.empty else 0.0
    total = realised + open_pnl
    warnings = [w for r in replays for w in r.warnings]
    lines = [
        "# Papieren test trendstrategie",
        "",
        (
            f"Stand na de dagcandle van **{last_day.isoformat()}** (gesloten om 00:00 UTC de dag erna). "
            f"Bijgewerkt op {now:%Y-%m-%d %H:%M} UTC."
        ),
        "",
        "Dit is een test op papier: er worden geen orders geplaatst en er is geen echt geld mee gemoeid.",
        "",
        "## Rekening",
        "",
        "| | |",
        "|---|---|",
        f"| Start op {start.isoformat()} | {usd(init)} |",
        f"| Nu, alleen gesloten trades | {usd(realised)} ({num((realised / init - 1) * 100, '+.1f')}%) |",
        f"| Nu, met open posities op de laatste slotkoers | {usd(total)} ({num((total / init - 1) * 100, '+.1f')}%) |",
        f"| Risico per trade | {num(risk, 'g')}% van de rekening |",
        f"| Munten | {len(cfg['symbols'])} |",
        "",
    ]
    if last_day < start - timedelta(days=1):
        lines += [f"De test begint op {start.isoformat()}. Tot die dag gebeurt er niets.", ""]

    pend = [r.pending for r in replays if r.pending is not None]
    lines += ["## Nieuwe signalen", ""]
    if pend:
        day = pend[0]["entry_day"].date().isoformat()
        lines += [
            (
                f"Instap op de openingskoers van {day} (00:00 UTC). De prijs hieronder is de laatste "
                "slotkoers; de echte instapprijs staat in de volgende update."
            ),
            "",
            "| Munt | Richting | Slotkoers | Stop | Afstand tot stop | Inzet (risico) |",
            "|---|---|---|---|---|---|",
        ]
        for s in pend:
            lines.append(
                f"| {s['symbol']} | {side(s['dir'])} | {px(s['ref_price'])} | {px(s['stop'])} | "
                f"{num(s['sl_pct'] * 100, '.1f')}% | {usd(realised * risk / 100)} |"
            )
    else:
        lines.append("Geen.")
    lines += ["", f"## Open posities ({len(opened)})", ""]
    if opened.empty:
        lines.append("Geen.")
    else:
        lines += [
            "| Munt | Richting | Instap | Instapprijs | Positie | Stop nu | Slotkoers | Resultaat nu | Bij de stop |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for _, t in opened.iterrows():
            lines.append(
                f"| {t['symbol']} | {side(t['dir'])} | {t['entry_time']:%Y-%m-%d} | {px(t['entry'])} | "
                f"{usd(t['notional_usd'])} | {px(t['stop'])} | {px(t['last_close'])} | "
                f"{num(t['r_open'], '+.2f')} R ({usd(t['pnl_open_usd'])}) | {num(t['r_at_stop'], '+.2f')} R |"
            )
        heat = float((opened["risk_usd"] * (-opened["r_at_stop"]).clip(lower=0)).sum())
        lines += [
            "",
            (
                f"Als alle stops tegelijk geraakt worden kost dat {usd(heat)} "
                f"({num(heat / realised * 100, '.1f')}% van de rekening)."
            ),
        ]
    lines += ["", f"## Gesloten trades ({len(closed)})", ""]
    if closed.empty:
        lines.append("Nog geen.")
    else:
        r = closed["r_net"]
        lines += [
            (
                f"Winnend: {(r > 0).sum()} van {len(r)}. "
                f"Gemiddeld {num(r.mean(), '+.2f')} R per trade, "
                f"samen {num(r.sum(), '+.1f')} R ({usd(closed['pnl_usd'].sum())}). "
                "R is de winst of het verlies in aantal keer de inzet."
            ),
            "",
            "| Munt | Richting | Instap | Uitstap | Instapprijs | Uitstapprijs | Resultaat | Rekening erna |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for _, t in closed.iloc[::-1].head(15).iterrows():
            lines.append(
                f"| {t['symbol']} | {side(t['dir'])} | {t['entry_time']:%Y-%m-%d} | {t['exit_time']:%Y-%m-%d} | "
                f"{px(t['entry'])} | {px(t['exit'])} | {num(t['r_net'], '+.2f')} R ({usd(t['pnl_usd'])}) | "
                f"{usd(t['equity_after'])} |"
            )
        if len(closed) > 15:
            lines += ["", "De laatste 15; de volledige lijst staat in `trades.csv`."]
    busy = {r.symbol for r in replays if r.position is not None or r.pending is not None}
    watch = sorted(
        (r.watch for r in replays if r.watch and r.symbol not in busy), key=lambda w: w["gap_pct"]
    )
    lines += ["", "## Dichtst bij een signaal", ""]
    if watch:
        lines += [
            "| Munt | Kant | Slotkoers | Signaal bij slot voorbij | Nog te gaan |",
            "|---|---|---|---|---|",
        ]
        for w in watch[:8]:
            lines.append(
                f"| {w['symbol']} | {side(w['trend'])} | {px(w['close'])} | {px(w['level'])} | {num(w['gap_pct'], '.1f')}% |"
            )
    else:
        lines.append("Geen.")
    provisional = (not opened.empty and not opened["funding_complete"].all()) or (
        not closed.empty and not closed["funding_complete"].all()
    )
    lines += ["", "## Opmerkingen", ""]
    notes = list(warnings)
    if provisional:
        notes.append(
            "Funding van de lopende maand is nog niet gepubliceerd en telt voorlopig als nul; "
            "de bedragen worden bijgewerkt zodra Binance het maandbestand uitbrengt."
        )
    notes.append(
        "Koersen: Binance USDT-futures (publiek archief, verschijnt 8 tot 12 uur na het dagslot). "
        "Kosten: 0,06% fee en 0,03% slippage per kant."
    )
    lines += [f"- {n}" for n in notes]
    text = "\n".join(lines) + "\n"
    out.mkdir(parents=True, exist_ok=True)
    (out / "STATUS.md").write_text(text)
    keep = [
        "symbol",
        "dir",
        "signal_day",
        "entry_time",
        "entry",
        "initial_stop",
        "sl_pct",
        "risk_usd",
        "qty",
        "notional_usd",
    ]
    c_cols = keep + [
        "exit_time",
        "exit",
        "reason",
        "r_gross",
        "cost_r",
        "funding_r",
        "r_net",
        "pnl_usd",
        "equity_after",
        "funding_complete",
    ]
    o_cols = keep + [
        "stop",
        "last_close",
        "days",
        "r_open",
        "pnl_open_usd",
        "r_at_stop",
        "funding_complete",
    ]
    (closed[c_cols] if not closed.empty else pd.DataFrame(columns=c_cols)).to_csv(
        out / "trades.csv", index=False, float_format="%.8g"
    )
    (opened[o_cols] if not opened.empty else pd.DataFrame(columns=o_cols)).to_csv(
        out / "positions.csv", index=False, float_format="%.8g"
    )
    return text


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/trend_paper.yaml")
    ap.add_argument("--out", default="paper/trend_breakout")
    ap.add_argument("--end", default=None, help="Last daily candle to use (default: yesterday UTC)")
    ap.add_argument("--start", default=None, help="Override start_date (what-if runs only)")
    ap.add_argument("--cache", default="data/paper", help="Folder for the downloaded candles")
    ap.add_argument("--offline", action="store_true", help="Use the candles already in --cache")
    a = ap.parse_args()

    cfg = yaml.safe_load(Path(a.config).read_text())
    now = datetime.now(UTC)
    end = date.fromisoformat(a.end) if a.end else now.date() - timedelta(days=1)
    start = date.fromisoformat(a.start or str(cfg["start_date"]))
    data = load_cache(cfg, Path(a.cache), end) if a.offline else load_all(cfg, end, Path(a.cache))

    last_ms = [int(k["open_time"].iloc[-1]) for k, _ in data.values() if len(k)]
    if not last_ms:
        print("Geen data opgehaald; niets bijgewerkt.")
        return 1
    # Use the last day every coin has, so one late file cannot give a half-updated report.
    common = min(last_ms)
    last_day = pd.Timestamp(common, unit="ms").date()
    p = TrendParams(
        n=int(cfg["entry_lookback"]),
        k=float(cfg["atr_stop_mult"]),
        ema=int(cfg["ema_period"]),
        taker_fee=float(cfg["taker_fee_pct"]) / 100,
        slippage=float(cfg["slippage_pct"]) / 100,
    )
    start_ns = pd.Timestamp(start, tz="UTC").value
    replays = [
        replay_symbol(s, k[k["open_time"] <= common].reset_index(drop=True), f, p, start_ns)
        for s, (k, f) in data.items()
    ]
    closed, opened, realised = build_ledger(
        replays, float(cfg["initial_equity_usd"]), float(cfg["risk_per_trade_pct"]) / 100
    )
    text = write_report(Path(a.out), cfg, replays, closed, opened, realised, last_day, start, now)
    print(text)
    if last_day < end:
        print(
            f"LET OP: data loopt tot {last_day}, gevraagd was {end} (archief nog niet bijgewerkt)."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

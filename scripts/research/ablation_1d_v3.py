"""Ablation study of the daily band retest ("v3"): one fix, five modules, one at a time.

Start: the daily band retest with the nearest big daily top/bottom as target and the wide
weekly trail for the second half (the frozen paper setup B), with ONE change: a breakout only
counts once a whole daily candle lies beyond the band (``breakout_mode="full_candle"``), as on
5m-4h. A daily candle that cuts through the band is no longer a breakout.

Modules, each added alone to that baseline, with fixed parameters (no grid search):

A   stop = 2.5 x ATR(14) from the entry, between 1.5% and 15%. Risk per trade stays fixed
    (results are in R, and 1R = 1% of equity), so only the stop distance changes.
B   no trade while the daily band is wider than the 75% quantile of its last 90 days.
C   no long while the 3-day average funding is above +5 bps per 8h; no short below -5 bps.
D   alts only: long only while ALT/BTC closed above its own EMA-34/SMA-21 band, short only
    while below. BTC itself is not filtered.
E1  only with the regime: long above the daily EMA 200, short below it.
E2  with the regime: full risk and the wide trail. Against it: half risk, no runner, the whole
    position leaves at the target (or the tight trail); no target means no trade.

Every filter uses data up to and including the last closed daily candle before the entry
(``src/bandretest/filters.py``; ``tests/test_bandretest_v3.py`` cuts the data off to prove it).
While a filter's inputs are in warm-up it does nothing.

The combination is chosen by a rule fixed before the results were seen, on the in-sample
years of the primary coins only: a module "works" when it raises the total R of 2020-2023
both with and without ZEC. E1 and E2 exclude each other; if both work the one with the larger
in-sample total (primary coins, with ZEC) is taken. The control coins and 2024-2026 play no
part in that choice.

Usage:
    python scripts/research/ablation_1d_v3.py run --out trades.csv
    python scripts/research/ablation_1d_v3.py report --trades trades.csv [--out tables.md]
    python scripts/research/ablation_1d_v3.py plot-fix --out docs/voorbeelden
"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from functools import cache
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.bandretest import filters
from src.bandretest.data import load_funding, load_klines
from src.bandretest.engine import (
    Params,
    SymbolData,
    TFData,
    build_tf,
    resample,
    run_stream,
    symbol_from_5m,
    trades_frame,
)

PRIMARY = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "ZECUSDT")
CONTROL = ("ADAUSDT", "DOGEUSDT", "LINKUSDT", "LTCUSDT", "AVAXUSDT", "DOTUSDT", "BCHUSDT", "TRXUSDT")
GROUPS = {
    "Primair, met ZEC (5 munten)": PRIMARY,
    "Primair, zonder ZEC (4 munten)": tuple(s for s in PRIMARY if s != "ZECUSDT"),
    "Controle (8 munten)": CONTROL,
}
G_ZEC, G_NOZEC, G_CONTROL = GROUPS
DATA_END = pd.Timestamp("2026-12-06", tz="UTC")  # exclusive: candles up to and including 5 Dec
PERIODS = {
    "2020–2023": (pd.Timestamp("2020-01-01", tz="UTC"), pd.Timestamp("2024-01-01", tz="UTC")),
    "2024–2026": (pd.Timestamp("2024-01-01", tz="UTC"), DATA_END),
}
IS, OOS = PERIODS
# 4-year cycle: the same phase of cycle 1 and cycle 2 side by side.
PHASES = {
    "Bull / halving + ATH: 2020–2021": (2020, 2021),
    "Bull / halving + ATH: 2024–2025": (2024, 2025),
    "Bear / midterm: 2022": (2022, 2022),
    "Bear / midterm: 2026": (2026, 2026),
    "Herstel / pre-halving: 2023": (2023, 2023),
}

# The frozen paper setup B, spelled out (a test keeps the two equal).
OLD = replace(
    Params(),
    breakout_mode="close", sl_min_pct=0.02, sl_max_pct=0.10, retest_window=0,
    htf_inside_filter=False, zone_filter=False, zone_flip_filter=False, zone_touch=True,
    two_step=True, target_levels="swing",
)
BASE = replace(OLD, breakout_mode="full_candle")  # the fix
ATR_STOP = {"sl_atr_mult": 2.5, "sl_atr_period": 14, "sl_min_pct": 0.015, "sl_max_pct": 0.15}
COUNTER_RISK = 0.5
MODULES = ("A", "B", "C", "D", "E1", "E2")
V_OLD, V_BASE, V_COMBI = "Oud (slot voorbij de band)", "Baseline (met fix)", "Combinatie"
SINGLES: dict[str, tuple[Params, tuple[str, ...]]] = {
    V_OLD: (OLD, ()),
    V_BASE: (BASE, ()),
    **{f"+{m}": (BASE, (m,)) for m in MODULES},
}
MODULE_TXT = {
    "A": "stop op 2,5 × ATR",
    "B": "niet bij een te brede band",
    "C": "funding-filter",
    "D": "ALT/BTC-filter",
    "E1": "alleen met EMA 200 mee",
    "E2": "tegen EMA 200 in: half risico, alles uit op het doel",
}


def load_sd(data_dir: str, symbol: str) -> SymbolData:
    """Every timeframe built from the 5m candles before ``DATA_END``."""
    df5 = load_klines(Path(data_dir), symbol, "5m")
    df5 = df5[df5["open_time"] < DATA_END.value // 1_000_000]
    return symbol_from_5m(symbol, df5, load_funding(Path(data_dir), symbol))


@cache
def btc_daily(data_dir: str) -> TFData:
    df5 = load_klines(Path(data_dir), "BTCUSDT", "5m")
    return build_tf(resample(df5[df5["open_time"] < DATA_END.value // 1_000_000], "1d"), "1d")


def masks(sd: SymbolData, btc: TFData) -> dict[str, np.ndarray | None]:
    """The per-candle mask of every module, known at each daily candle's open."""
    e = sd.tfs["1d"]
    return {
        "B": filters.band_width_veto(e),
        "C": filters.funding_veto(sd, e),
        "D": None if sd.symbol == "BTCUSDT" else filters.ratio_veto(e, btc),
        "E": filters.regime_mask(filters.ema_regime(e)),
    }


def build(base: Params, mods: tuple[str, ...], m: dict[str, np.ndarray | None]):
    """Parameters, veto mask and counter mask of a baseline plus modules."""
    p, veto, counter = base, np.zeros(len(m["B"]), dtype=np.int8), None
    for mod in mods:
        if mod == "A":
            p = replace(p, **ATR_STOP)
        elif mod == "E1":
            veto = veto | m["E"]
        elif mod == "E2":
            p, counter = replace(p, counter_risk_mult=COUNTER_RISK), m["E"]
        elif m[mod] is not None:
            veto = veto | m[mod]
    return p, (veto if veto.any() else None), counter


def run_symbol(args: tuple[str, str, dict[str, tuple[Params, tuple[str, ...]]], bool]):
    data_dir, symbol, variants, record = args
    sd = load_sd(data_dir, symbol)
    m = masks(sd, btc_daily(data_dir))
    frames, stats = [], []
    for name, (base, mods) in variants.items():
        p, veto, counter = build(base, mods, m)
        trades, st = run_stream(sd, "1d", p, veto=veto, counter=counter, record=record)
        df = trades_frame(trades)
        if not df.empty:
            df["variant"] = name
            frames.append(df)
        stats.append({"symbol": symbol, "variant": name, "breakouts": len(st["breakouts"]),
                      **{k: v for k, v in st.items() if k != "breakouts"}})
    return (pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()), stats


def run_all(data_dir: str, variants: dict, workers: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    jobs = [(data_dir, s, variants, False) for s in PRIMARY + CONTROL]
    with ProcessPoolExecutor(max_workers=workers) as ex:
        res = list(ex.map(run_symbol, jobs))
    trades = pd.concat([r[0] for r in res], ignore_index=True)
    return trades, pd.DataFrame([row for r in res for row in r[1]])


# --------------------------------------------------------------------------- numbers


def prep(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["entry_time"] = pd.to_datetime(df["entry_time"], utc=True)
    df["r"] = df["r_net"] * df["risk_mult"]  # in units of the full risk per trade
    return df


def pick(df: pd.DataFrame, variant: str, coins: tuple[str, ...], period: str | None = None) -> pd.DataFrame:
    d = df[(df["variant"] == variant) & df["symbol"].isin(coins)]
    if period is not None:
        a, b = PERIODS[period]
        d = d[(d["entry_time"] >= a) & (d["entry_time"] < b)]
    return d


def max_drawdown(d: pd.DataFrame) -> float:
    """Largest fall of the summed R from an earlier high, trades in order of their exit."""
    if d.empty:
        return 0.0
    cum = np.concatenate([[0.0], d.sort_values("exit_ns")["r"].cumsum().to_numpy()])
    return float((np.maximum.accumulate(cum) - cum).max())


def month_bootstrap(d: pd.DataFrame, draws: int = 4000, seed: int = 7) -> tuple[float, float] | None:
    """95% interval of the average R; whole entry months are drawn with replacement."""
    if len(d) < 10:
        return None
    months = d["entry_time"].dt.strftime("%Y-%m")
    groups = [g.to_numpy() for _, g in d["r"].groupby(months)]
    if len(groups) < 3:
        return None
    sums = np.array([g.sum() for g in groups])
    counts = np.array([len(g) for g in groups])
    idx = np.random.default_rng(seed).integers(0, len(groups), size=(draws, len(groups)))
    means = sums[idx].sum(axis=1) / counts[idx].sum(axis=1)
    lo, hi = np.percentile(means, [2.5, 97.5])
    return float(lo), float(hi)


def select_modules(df: pd.DataFrame) -> tuple[list[str], list[str], dict]:
    """The pre-registered choice: see the module docstring. Uses 2020-2023, primary coins only."""
    totals = {
        name: {g: float(pick(df, name, GROUPS[g], IS)["r"].sum()) for g in (G_ZEC, G_NOZEC)}
        for name in SINGLES
    }
    base = totals[V_BASE]
    alone = [m for m in MODULES if all(totals[f"+{m}"][g] > base[g] for g in (G_ZEC, G_NOZEC))]
    chosen = list(alone)
    if "E1" in chosen and "E2" in chosen:
        chosen.remove("E1" if totals["+E2"][G_ZEC] > totals["+E1"][G_ZEC] else "E2")
    return alone, chosen, totals


# --------------------------------------------------------------------------- report


def nl(v: float, dec: int = 2, sign: bool = True) -> str:
    txt = f"{v:+,.{dec}f}" if sign else f"{v:,.{dec}f}"
    return txt.replace(",", "\x00").replace(".", ",").replace("\x00", ".").replace("-", "−")


def cells(d: pd.DataFrame) -> list[str]:
    if d.empty:
        return ["0", "–", "–", "–", "–"]
    ci = month_bootstrap(d)
    return [
        str(len(d)), nl(d["r"].mean()), nl(d["r"].sum(), 1), nl(max_drawdown(d), 1, sign=False),
        f"{nl(ci[0])} tot {nl(ci[1])}" if ci else "–",
    ]


def table(header: list[str], rows: list[list[str]]) -> str:
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    return "\n".join(out + ["| " + " | ".join(r) + " |" for r in rows])


def main_tables(df: pd.DataFrame, variants: list[str]) -> str:
    cols = ["trades", "gem. R", "totaal R", "max DD (R)", "95%-interval gem. R"]
    head = ["Variant"] + [f"{p}: {c}" for p in PERIODS for c in cols]
    parts = []
    for g, coins in GROUPS.items():
        rows = [[v] + [c for p in PERIODS for c in cells(pick(df, v, coins, p))] for v in variants]
        parts.append(f"### {g}\n\n{table(head, rows)}")
    return "\n\n".join(parts)


def cycle_tables(df: pd.DataFrame, variants: list[str]) -> str:
    head = ["Fase", "long: trades", "long: gem. R", "long: totaal R",
            "short: trades", "short: gem. R", "short: totaal R"]
    parts = []
    for g, coins in GROUPS.items():
        for v in variants:
            d = pick(df, v, coins)
            year = d["entry_time"].dt.year
            rows = []
            for name, (y0, y1) in PHASES.items():
                row = [name]
                for side in (1, -1):
                    x = d[(year >= y0) & (year <= y1) & (d["dir"] == side)]
                    row += [str(len(x)), nl(x["r"].mean()) if len(x) else "–", nl(x["r"].sum(), 1)]
                rows.append(row)
            parts.append(f"**{g} — {v}**\n\n{table(head, rows)}")
    return "\n\n".join(parts)


def coin_table(df: pd.DataFrame, variants: list[str]) -> str:
    head = ["Munt"] + [f"{v}, {p}" for v in variants for p in PERIODS]
    rows = []
    for s in PRIMARY + CONTROL:
        row = [s.replace("USDT", "")]
        for v in variants:
            for p in PERIODS:
                d = pick(df, v, (s,), p)
                row.append(f"{nl(d['r'].sum(), 1)} ({len(d)})")
        rows.append(row)
    return table(head, rows)


def concentration_table(df: pd.DataFrame, variant: str) -> str:
    """How much of the result hangs on a handful of trades."""
    head = ["Groep", "Periode", "trades", "totaal R", "beste 5 trades samen", "totaal zonder die 5",
            "grootste trade"]
    rows = []
    for g, coins in GROUPS.items():
        for p in PERIODS:
            d = pick(df, variant, coins, p)
            top = d.nlargest(5, "r")
            b = top.iloc[0]
            rows.append([g, p, str(len(d)), nl(d["r"].sum(), 1), nl(top["r"].sum(), 1),
                         nl(d["r"].sum() - top["r"].sum(), 1),
                         (f"{b['symbol'].replace('USDT', '')} {'long' if b['dir'] == 1 else 'short'} "
                          f"{b['entry_time']:%Y-%m-%d}: {nl(b['r'], 1)}R")])
    return table(head, rows)


def filter_table(df: pd.DataFrame, stats: pd.DataFrame, variants: list[str]) -> str:
    head = ["Variant", "Groep", "trades", "retests tegengehouden door de module",
            "trades tegen het regime in (half risico)", "nog open op 5 dec 2026"]
    rows = []
    for v in variants:
        for g, coins in ((G_ZEC, PRIMARY), (G_CONTROL, CONTROL)):
            d = pick(df, v, coins)
            st = stats[(stats["variant"] == v) & stats["symbol"].isin(coins)]
            rows.append([v, g, str(len(d)), str(int(st["skip_veto"].sum() + st["skip_counter"].sum())),
                         str(int(d["counter"].sum())), str(int((d["reason"] == "EOD").sum()))])
    return table(head, rows)


def report_text(df: pd.DataFrame, stats: pd.DataFrame, meta: dict) -> str:
    works = meta["combination"]
    variants = list(SINGLES) + ([V_COMBI] if works else [])  # an empty combination is the baseline
    lines = [
        "## Keuze van de combinatie (regel vooraf vastgelegd)",
        "",
        ("Een module \"werkt\" als hij de totale R van 2020–2023 op de primaire munten verhoogt, "
        "zowel met als zonder ZEC. De controlemunten en 2024–2026 tellen bij die keuze niet mee."),
        "",
        table(["Variant", "totaal R 2020–2023, met ZEC", "zonder ZEC", "werkt?"], [
            [name, nl(t[G_ZEC], 1), nl(t[G_NOZEC], 1),
             "–" if name in (V_OLD, V_BASE) else ("ja" if name[1:] in meta["works_alone"] else "nee")]
            for name, t in meta["is_totals"].items()
        ]),
        "",
        "Combinatie = baseline + " + (", ".join(f"{m} ({MODULE_TXT[m]})" for m in works) if works
                                       else "niets: geen enkele module haalt de regel. De combinatie "
                                       "is dus de baseline zelf en staat niet apart in de tabellen."),
        "",
        "## Baseline tegen elke module",
        "",
        ("R = resultaat in keren het risico per trade, na kosten en funding; 1R = 1% van de rekening. "
        "Max DD = grootste terugval van de opgetelde R. Het interval is een maand-geclusterde bootstrap."),
        "",
        main_tables(df, variants),
        "",
        "## Per munt: totaal R (aantal trades)",
        "",
        coin_table(df, [V_OLD, V_BASE] + ([V_COMBI] if works else [])),
        "",
        "## Hoeveel hangt aan een paar trades? (baseline)",
        "",
        concentration_table(df, V_BASE),
        "",
        "## 4-jaarscyclus, long en short apart",
        "",
        cycle_tables(df, [V_BASE, "+E1", "+E2"] + ([V_COMBI] if works else [])),
        "",
        "## Wat de modules tegenhouden",
        "",
        filter_table(df, stats, variants),
    ]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- commands


def cmd_run(a: argparse.Namespace) -> None:
    out = Path(a.out)
    trades, stats = run_all(a.data_dir, SINGLES, a.workers)
    alone, works, totals = select_modules(prep(trades))
    combi, combi_stats = run_all(a.data_dir, {V_COMBI: (BASE, tuple(works))}, a.workers)
    pd.concat([trades, combi], ignore_index=True).to_csv(out, index=False)
    pd.concat([stats, combi_stats], ignore_index=True).to_csv(out.with_name(out.stem + "_stats.csv"), index=False)
    meta = {"combination": works, "works_alone": alone, "is_totals": totals}
    out.with_suffix(".json").write_text(json.dumps(meta, indent=1))
    print(f"wrote {out}; combination: baseline + {works or 'nothing'}")


def cmd_report(a: argparse.Namespace) -> None:
    path = Path(a.trades)
    df = prep(pd.read_csv(path))
    stats = pd.read_csv(path.with_name(path.stem + "_stats.csv"))
    text = report_text(df, stats, json.loads(path.with_suffix(".json").read_text()))
    if a.out:
        Path(a.out).write_text(text)
    print(text)


def cmd_plot_fix(a: argparse.Namespace) -> None:
    """ETH daily chart around 4-5 Nov 2026: the old breakout rule above, the fix below."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    from scripts.plot_bandretest import INK, _ts
    from scripts.research.plot_setup_examples import (
        candles,
        draw_trade,
        legend,
        limits,
        span_day,
        style,
        time_axis,
        window,
    )

    sd = load_sd(a.data_dir, a.symbol)
    e = sd.tfs["1d"]
    za, zb = pd.Timestamp(a.start, tz="UTC"), pd.Timestamp(a.end, tz="UTC")
    idx = window(e, za, zb)
    last = _ts(int(e.close_ns[idx[-1]]))
    day = pd.Timestamp(a.day, tz="UTC")
    coin = a.symbol.replace("USDT", "")
    fig, axes = plt.subplots(2, 1, figsize=(15, 13.5), dpi=150, sharex=True)
    panels = (
        (OLD, "Oude regel: een dagcandle die voorbij de band SLUIT telt als doorbraak"),
        (BASE, "Na de fix: pas een HELE dagcandle voorbij de band telt als doorbraak"),
    )
    for ax, (p, title) in zip(axes, panels, strict=True):
        df = trades_frame(run_stream(sd, "1d", p, record=True)[0])
        df = df[(df["entry_time"] >= za) & (df["entry_time"] < zb)]
        x = candles(ax, e, idx)
        extra: list[float] = []
        for t in df.to_dict("records"):
            if t["entry_time"] >= day:  # the trade this chart is about: every level labelled
                extra += draw_trade(ax, t, last, two_step=True)
                continue
            # Earlier trades: markers only, their result stands in the line under the title.
            ax.plot(t["entry_time"], t["entry"], marker="^" if t["dir"] == 1 else "v", color=INK,
                    markersize=12, markeredgecolor="white", markeredgewidth=1.2, zorder=7)
            for ns, price, _ in t["exits"]:
                if _ts(ns) <= last:
                    ax.plot(_ts(ns), price, marker="X", color=INK, markersize=10,
                            markeredgecolor="white", markeredgewidth=1.0, zorder=7)
        limits(ax, e, idx, extra)
        span_day(ax, day, f"{day.day} nov: candle snijdt door de band")
        if df.empty:
            info = "Geen enkele trade in deze periode."
        else:
            info = " · ".join(
                f"{'long' if t.dir == 1 else 'short'} {t.entry_time:%d-%m}: "
                f"{nl(t.r_net, 1)}R" + (" (nog open)" if t.reason == "EOD" else "")
                for t in df.itertuples())
        style(ax, f"{coin}, dagkaart (Binance-perp) — {title}", "Trades met instap in dit venster: " + info)
        ax.set_xlim(x[0] - (x[1] - x[0]), x[-1] + (x[1] - x[0]))
    time_axis(axes[1], za, zb)
    axes[1].tick_params(labelbottom=True)
    legend(fig, ["band", "entry", "exit", "target", "stop", "stop2"])
    fig.tight_layout(rect=(0, 0.05, 1, 1))
    out = Path(a.out) / f"r_{coin}_1d_fix_{day:%Y-%m-%d}.png"
    fig.savefig(out)
    plt.close(fig)
    print(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--data-dir", default="data/binance")
    r.add_argument("--out", required=True)
    r.add_argument("--workers", type=int, default=4)
    q = sub.add_parser("report")
    q.add_argument("--trades", required=True)
    q.add_argument("--out", default="")
    f = sub.add_parser("plot-fix")
    f.add_argument("--data-dir", default="data/binance")
    f.add_argument("--symbol", default="ETHUSDT")
    f.add_argument("--start", default="2026-09-28")
    f.add_argument("--end", default="2026-12-06")
    f.add_argument("--day", default="2026-11-04")
    f.add_argument("--out", required=True)
    a = ap.parse_args()
    {"run": cmd_run, "report": cmd_report, "plot-fix": cmd_plot_fix}[a.cmd](a)


if __name__ == "__main__":
    main()

"""Read-only In-Sample (70%) failure-mode diagnostic for Phase 3 Variant A (closed_candle).

Strictly filters to In-Sample trades (``entry_time_utc <= per_tf_split_time_utc``) and
caps all post-SL bar inspections strictly at ``close_time_utc <= per_tf_split_time_utc``
so Out-of-Sample (30%) data remains 100% untouched for unbiased future validation.

Usage:
    python scripts/diagnose_backtest.py
    python scripts/diagnose_backtest.py --trades-csv data/reports/phase3_backtest/trades_closed_candle.csv
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.backtest.metrics import compute_chronological_split_time
from src.backtest.simulator import StreamInput, prepare_stream_input
from src.config import load_settings
from src.data.storage import load_ohlcv
from src.risk.calculator import compute_net_rr
from src.structure.features import compute_atr
from src.structure.mtf import ensure_close_time_utc

TF_ORDER = ("5m", "15m", "1h", "4h")


@dataclass
class BarCacheEntry:
    """OHLCV arrays, causal ATR(14), and strict IS boundary index for one (symbol, tf)."""

    highs: np.ndarray
    lows: np.ndarray
    atr_14: np.ndarray
    close_ns: np.ndarray
    last_is_bar_idx: int
    n_bars: int


def _fmt_pf(pf: float | None) -> str:
    if pf is None:
        return "INF"
    return f"{pf:.2f}"


def _profit_factor(values: pd.Series) -> float | None:
    if values.empty:
        return 0.0
    wins = float(values.loc[values > 0.0].sum())
    losses = abs(float(values.loc[values < 0.0].sum()))
    if losses == 0.0:
        return None if wins > 0.0 else 0.0
    return wins / losses


def _rebase_is_dataframe_per_tf(
    is_df: pd.DataFrame,
    initial_equity_usd: float,
) -> pd.DataFrame:
    """Rebase each timeframe's IS trades independently from ``initial_equity_usd``.

    Matches ``src/backtest/metrics.py::_rebase_trades_and_equity()`` so per-TF USD totals
    align to the cent with the isolated IS (70%) tables printed by ``scripts/run_backtest.py``.
    R-multiples, win rates, MFE, ATR overshoots, and ``friction_as_pct_of_risk`` are invariant.
    """
    parts: list[pd.DataFrame] = []
    for tf in TF_ORDER:
        sub = is_df.loc[is_df["entry_tf"] == tf].copy()
        if sub.empty:
            continue
        sub = sub.sort_values(
            ["exit_time_utc", "entry_time_utc", "signal_id"], ascending=True
        ).reset_index(drop=True)
        eq = float(initial_equity_usd)
        rb_gross: list[float] = []
        rb_slip: list[float] = []
        rb_fees: list[float] = []
        rb_fund: list[float] = []
        rb_net: list[float] = []
        rb_risk: list[float] = []
        for row in sub.itertuples(index=False):
            eq_entry = float(row.equity_at_entry_usd)
            scale = (eq / eq_entry) if (eq_entry > 0.0 and eq > 0.0) else 0.0
            g = float(row.gross_pnl_usd) * scale
            sl = float(row.slippage_usd) * scale
            fe = float(row.fees_usd) * scale
            fu = float(row.funding_pnl_usd) * scale
            net = g - sl - fe + fu
            rb_gross.append(g)
            rb_slip.append(sl)
            rb_fees.append(fe)
            rb_fund.append(fu)
            rb_net.append(net)
            rb_risk.append(eq * float(row.effective_risk_pct))
            eq += net
        sub["rb_gross_usd"] = rb_gross
        sub["rb_slip_usd"] = rb_slip
        sub["rb_fees_usd"] = rb_fees
        sub["rb_fund_usd"] = rb_fund
        sub["rb_net_usd"] = rb_net
        sub["rb_risk_usd"] = rb_risk
        parts.append(sub)
    if not parts:
        return is_df.iloc[0:0].copy()
    return pd.concat(parts, ignore_index=True)


def _load_is_split_and_bars(
    config_path: str,
    symbols: list[str],
    timeframes: list[str],
) -> tuple[dict[str, pd.Timestamp], dict[tuple[str, str], BarCacheEntry]]:
    """Compute exact per-TF 70% IS cutoff timestamps and strictly pre-load bar arrays + ATR(14)."""
    settings = load_settings(config_path)
    raw_frames: dict[tuple[str, str], pd.DataFrame] = {}
    streams_by_tf: dict[str, list[StreamInput]] = {}

    for tf in timeframes:
        for sym in symbols:
            df = load_ohlcv(settings.data_dir, settings.exchange_id, sym, tf)
            if df.empty:
                continue
            raw_frames[(sym, tf)] = df
            stream = prepare_stream_input(
                symbol=sym,
                entry_tf=tf,
                entry_df=df,
                signals=[],
                compute_features=False,
            )
            streams_by_tf.setdefault(tf, []).append(stream)

    split_by_tf: dict[str, pd.Timestamp] = {}
    for tf, tf_streams in streams_by_tf.items():
        _, split_dt, _ = compute_chronological_split_time(
            tf_streams, oos_split_ratio=settings.backtest.oos_split_ratio
        )
        split_by_tf[tf] = pd.Timestamp(split_dt).tz_convert("UTC")

    bar_cache: dict[tuple[str, str], BarCacheEntry] = {}
    for (sym, tf), df in raw_frames.items():
        with_close = ensure_close_time_utc(df, tf)
        atr_series = compute_atr(with_close, period=settings.strategy.atr_period)
        close_ns = (
            with_close["close_time_utc"].dt.tz_convert("UTC").dt.as_unit("ns").to_numpy(np.int64)
        )
        split_ns = int(split_by_tf[tf].as_unit("ns").value)
        last_is_idx = int(np.searchsorted(close_ns, split_ns, side="right")) - 1
        bar_cache[(sym, tf)] = BarCacheEntry(
            highs=with_close["high"].to_numpy(dtype=np.float64, copy=True),
            lows=with_close["low"].to_numpy(dtype=np.float64, copy=True),
            atr_14=atr_series.to_numpy(dtype=np.float64, copy=True),
            close_ns=close_ns,
            last_is_bar_idx=last_is_idx,
            n_bars=len(with_close),
        )

    return split_by_tf, bar_cache


def _print_q1_mfe(sl_df: pd.DataFrame, bar_cache: dict[tuple[str, str], BarCacheEntry]) -> None:
    """Question 1: MFE (in R) of losing IS SL trades before SL was hit."""
    strict_mfe: list[float] = []
    incl_mfe: list[float] = []

    for row in sl_df.itertuples(index=False):
        cache = bar_cache[(str(row.symbol), str(row.entry_tf))]
        e_idx = int(row.entry_bar_idx)
        x_idx = int(row.exit_bar_idx)
        raw_entry = float(row.raw_entry_price)
        sl_px = float(row.sl_price)
        sl_dist = abs(raw_entry - sl_px)
        is_long = str(row.direction) == "LONG"

        if sl_dist <= 0.0:
            strict_mfe.append(0.0)
            incl_mfe.append(0.0)
            continue

        # Strict lower bound: bars [entry_bar_idx, exit_bar_idx - 1] (100% prior to SL bar).
        if x_idx > e_idx:
            if is_long:
                best_pre = float(np.max(cache.highs[e_idx:x_idx]))
                move_pre = best_pre - raw_entry
            else:
                best_pre = float(np.min(cache.lows[e_idx:x_idx]))
                move_pre = raw_entry - best_pre
            strict_mfe.append(max(0.0, move_pre / sl_dist))
        else:
            strict_mfe.append(0.0)

        # Upper bound: bars [entry_bar_idx, exit_bar_idx] (includes SL bar wick; tick order unknown).
        if is_long:
            best_inc = float(np.max(cache.highs[e_idx : x_idx + 1]))
            move_inc = best_inc - raw_entry
        else:
            best_inc = float(np.min(cache.lows[e_idx : x_idx + 1]))
            move_inc = raw_entry - best_inc
        incl_mfe.append(max(0.0, move_inc / sl_dist))

    work = sl_df.copy()
    work["mfe_strict_r"] = strict_mfe
    work["mfe_incl_r"] = incl_mfe

    def _emit_table(col: str, subtitle: str) -> None:
        print(f"\n--- {subtitle} ---")
        hdr = (
            f"{'TF':<12} {'SL#':>4} {'Med(R)':>7} {'P75(R)':>7} {'Max(R)':>7} "
            f"{'>=+0.5R':>12} {'>=+1.0R':>12} {'>=+1.5R':>12} {'>=+2.0R':>12}"
        )
        print(hdr)
        print("-" * len(hdr))
        slices: list[tuple[str, pd.DataFrame]] = [
            (tf, work.loc[work["entry_tf"] == tf]) for tf in TF_ORDER
        ]
        slices.append(("15m+1h+4h", work.loc[work["entry_tf"].isin(["15m", "1h", "4h"])]))
        slices.append(("TOTAL (all)", work))
        for label, sub in slices:
            n = len(sub)
            if n == 0:
                print(
                    f"{label:<12} {0:>4} {'-':>7} {'-':>7} {'-':>7} "
                    f"{'0 (0.0%)':>12} {'0 (0.0%)':>12} {'0 (0.0%)':>12} {'0 (0.0%)':>12}"
                )
                continue
            vals = sub[col].to_numpy(dtype=np.float64)
            c05 = int(np.sum(vals >= 0.5))
            c10 = int(np.sum(vals >= 1.0))
            c15 = int(np.sum(vals >= 1.5))
            c20 = int(np.sum(vals >= 2.0))
            print(
                f"{label:<12} {n:>4} {float(np.median(vals)):>7.2f} "
                f"{float(np.percentile(vals, 75)):>7.2f} {float(np.max(vals)):>7.2f} "
                f"{f'{c05} ({c05 / n * 100:.1f}%)':>12} "
                f"{f'{c10} ({c10 / n * 100:.1f}%)':>12} "
                f"{f'{c15} ({c15 / n * 100:.1f}%)':>12} "
                f"{f'{c20} ({c20 / n * 100:.1f}%)':>12}"
            )

    print("\n=== 1. MFE (Max Favorable Excursion in R) of Losing IS SL Trades ===")
    _emit_table(
        "mfe_strict_r",
        "Strict Pre-SL Bars [entry_bar .. exit_bar - 1] (guaranteed before SL; 0-bar SL = 0.0R)",
    )
    _emit_table(
        "mfe_incl_r",
        "Upper Bound Incl. SL Bar [entry_bar .. exit_bar] (tick order on exit bar unknown)",
    )


def _print_q2_stop_hunt(
    sl_df: pd.DataFrame,
    bar_cache: dict[tuple[str, str], BarCacheEntry],
    lookahead_bars: int = 20,
) -> None:
    """Question 2: Post-SL sweep / stop-hunt check within 1..20 bars (capped strictly inside IS)."""
    records: list[dict[str, object]] = []
    for row in sl_df.itertuples(index=False):
        sym = str(row.symbol)
        tf = str(row.entry_tf)
        cache = bar_cache[(sym, tf)]
        sig_idx = int(row.signal_bar_idx)
        x_idx = int(row.exit_bar_idx)
        sl_px = float(row.sl_price)
        tp1_px = float(row.tp1_price)
        is_long = str(row.direction) == "LONG"
        atr = float(cache.atr_14[sig_idx])

        max_end = min(x_idx + lookahead_bars, cache.last_is_bar_idx)
        avail = max(0, max_end - x_idx)
        truncated = avail < lookahead_bars

        hit_bar: int | None = None
        for b in range(x_idx + 1, max_end + 1):
            if (is_long and cache.highs[b] >= tp1_px) or (not is_long and cache.lows[b] <= tp1_px):
                hit_bar = b
                break

        overshoot_atr: float | None = None
        if hit_bar is not None and np.isfinite(atr) and atr > 0.0:
            # Include exit_bar_idx itself (the stop-out wick) through hit_bar.
            if is_long:
                worst = float(np.min(cache.lows[x_idx : hit_bar + 1]))
                overshoot = max(0.0, sl_px - worst)
            else:
                worst = float(np.max(cache.highs[x_idx : hit_bar + 1]))
                overshoot = max(0.0, worst - sl_px)
            overshoot_atr = overshoot / atr

        records.append(
            {
                "entry_tf": tf,
                "truncated": truncated,
                "recovered": hit_bar is not None,
                "bars_to_tp1": (hit_bar - x_idx) if hit_bar is not None else np.nan,
                "overshoot_atr": overshoot_atr if overshoot_atr is not None else np.nan,
            }
        )

    work = pd.DataFrame(records)
    print(
        f"\n=== 2. Stop-Hunt / Post-SL Sweep Check (1..{lookahead_bars} bars after SL, strictly capped at IS cutoff) ==="
    )
    print(
        "Note: Overshoot beyond sl_price is measured across [exit_bar .. first_tp1_bar] "
        "in multiples of signal-bar ATR_14."
    )
    hdr = (
        f"{'TF':<12} {'SL#':>4} {'Trunc':>5} {'Hit TP1':>12} {'MedB':>5} "
        f"{'<=0.25 ATR':>12} {'0.25-0.50':>12} {'0.50-1.00':>12} {'>1.00 ATR':>12}"
    )
    print(hdr)
    print("-" * len(hdr))

    slices: list[tuple[str, pd.DataFrame]] = [
        (tf, work.loc[work["entry_tf"] == tf]) for tf in TF_ORDER
    ]
    slices.append(("15m+1h+4h", work.loc[work["entry_tf"].isin(["15m", "1h", "4h"])]))
    slices.append(("TOTAL (all)", work))

    for label, sub in slices:
        n = len(sub)
        if n == 0:
            continue
        trunc = int(sub["truncated"].sum())
        rec = sub.loc[sub["recovered"]]
        n_rec = len(rec)
        med_b = f"{float(rec['bars_to_tp1'].median()):.1f}" if n_rec > 0 else "-"
        ov = rec["overshoot_atr"].dropna().to_numpy(dtype=np.float64)
        b1 = int(np.sum(ov <= 0.25))
        b2 = int(np.sum((ov > 0.25) & (ov <= 0.50)))
        b3 = int(np.sum((ov > 0.50) & (ov <= 1.00)))
        b4 = int(np.sum(ov > 1.00))
        # Percentages of all SL trades in that row so direct recovery potential is obvious.
        print(
            f"{label:<12} {n:>4} {trunc:>5} "
            f"{f'{n_rec} ({n_rec / n * 100:.1f}%)':>12} {med_b:>5} "
            f"{f'{b1} ({b1 / n * 100:.1f}%)':>12} "
            f"{f'{b2} ({b2 / n * 100:.1f}%)':>12} "
            f"{f'{b3} ({b3 / n * 100:.1f}%)':>12} "
            f"{f'{b4} ({b4 / n * 100:.1f}%)':>12}"
        )

    tot_rec = work.loc[work["recovered"], "overshoot_atr"].dropna().to_numpy(dtype=np.float64)
    if len(tot_rec) > 0:
        m = len(tot_rec)
        print(
            f"Share of recovered trades (n={m}): "
            f"<=0.25 ATR: {int(np.sum(tot_rec <= 0.25)) / m * 100:.1f}% | "
            f"0.25-0.50 ATR: {int(np.sum((tot_rec > 0.25) & (tot_rec <= 0.50))) / m * 100:.1f}% | "
            f"0.50-1.00 ATR: {int(np.sum((tot_rec > 0.50) & (tot_rec <= 1.00))) / m * 100:.1f}% | "
            f">1.00 ATR: {int(np.sum(tot_rec > 1.00)) / m * 100:.1f}% | "
            f"median overshoot={float(np.median(tot_rec)):.2f} ATR"
        )


def _print_q3_bars_to_sl(sl_df: pd.DataFrame) -> None:
    """Question 3: Distribution of bars held until SL exit."""
    work = sl_df.copy()
    work["bars_to_sl"] = work["exit_bar_idx"].astype(int) - work["entry_bar_idx"].astype(int)

    print("\n=== 3. Bars-to-SL Distribution (exit_bar_idx - entry_bar_idx; 0 = same bar as entry) ===")
    hdr = (
        f"{'TF':<12} {'SL#':>4} {'MedB':>6} {'AvgB':>6} "
        f"{'0-1 bar':>13} {'2-3 bars':>13} {'4-8 bars':>13} {'>8 bars':>13}"
    )
    print(hdr)
    print("-" * len(hdr))
    slices: list[tuple[str, pd.DataFrame]] = [
        (tf, work.loc[work["entry_tf"] == tf]) for tf in TF_ORDER
    ]
    slices.append(("TOTAL (all)", work))

    for label, sub in slices:
        n = len(sub)
        if n == 0:
            continue
        b = sub["bars_to_sl"].to_numpy(dtype=np.int64)
        c01 = int(np.sum(b <= 1))
        c23 = int(np.sum((b >= 2) & (b <= 3)))
        c48 = int(np.sum((b >= 4) & (b <= 8)))
        cgt = int(np.sum(b > 8))
        print(
            f"{label:<12} {n:>4} {float(np.median(b)):>6.1f} {float(np.mean(b)):>6.1f} "
            f"{f'{c01} ({c01 / n * 100:.1f}%)':>13} "
            f"{f'{c23} ({c23 / n * 100:.1f}%)':>13} "
            f"{f'{c48} ({c48 / n * 100:.1f}%)':>13} "
            f"{f'{cgt} ({cgt / n * 100:.1f}%)':>13}"
        )


def _print_q4_planned_tp1_rr(is_df: pd.DataFrame, est_round_trip_cost_pct: float) -> None:
    """Question 4: Planned TP1 R:R at entry vs. realized TP1 hit-rate & expectancy."""
    work = is_df.copy()
    sl_dist = (work["raw_entry_price"] - work["sl_price"]).abs()
    tp1_dist = (work["tp1_price"] - work["raw_entry_price"]).abs()
    sl_pct = sl_dist / work["raw_entry_price"]
    tp1_pct = tp1_dist / work["raw_entry_price"]
    work["planned_gross_rr_tp1"] = np.where(sl_dist > 0.0, tp1_dist / sl_dist, 0.0)
    work["planned_net_rr_tp1"] = [
        compute_net_rr(float(t), float(s), est_round_trip_cost_pct)
        for t, s in zip(tp1_pct, sl_pct, strict=True)
    ]

    def _bucket(val: float) -> str:
        if val < 1.5:
            return "<1.5R"
        if val < 2.0:
            return "1.5-2.0R"
        if val <= 3.0:
            return "2.0-3.0R"
        return ">3.0R"

    def _emit(col: str, subtitle: str) -> None:
        print(f"\n--- {subtitle} ---")
        buckets = work[col].map(_bucket)
        order = ["<1.5R", "1.5-2.0R", "2.0-3.0R", ">3.0R"]
        hdr = (
            f"{'Bucket':<12} {'Trd':>4} {'MedRR':>6} {'TP1 Hit%':>9} "
            f"{'Win%':>6} {'AvgW(R)':>8} {'Exp(R)':>8} {'PF':>6} {'NetUSD*':>10}"
        )
        print(hdr)
        print("-" * len(hdr))
        for bname in order:
            sub = work.loc[buckets == bname]
            n = len(sub)
            if n == 0 and bname == "<1.5R":
                continue
            if n == 0:
                print(
                    f"{bname:<12} {0:>4} {'-':>6} {'0.0%':>9} "
                    f"{'0.0%':>6} {'+0.00':>8} {'+0.000':>8} {'0.00':>6} {'+0.00':>10}"
                )
                continue
            wins = sub.loc[sub["r_multiple"] > 0.0]
            tp1_pct_hit = float(sub["tp1_hit"].astype(bool).mean() * 100.0)
            win_pct = len(wins) / n * 100.0
            avg_w = float(wins["r_multiple"].mean()) if len(wins) > 0 else 0.0
            exp_r = float(sub["r_multiple"].mean())
            pf = _profit_factor(sub["rb_net_usd"])
            net_usd = float(sub["rb_net_usd"].sum())
            print(
                f"{bname:<12} {n:>4} {float(sub[col].median()):>6.2f} {tp1_pct_hit:>8.1f}% "
                f"{win_pct:>5.1f}% {avg_w:>+8.2f} {exp_r:>+8.3f} {_fmt_pf(pf):>6} {net_usd:>+10,.2f}"
            )

    print("\n=== 4. Planned TP1 Distance (R) at Entry vs. Actual TP1 Hit-Rate (IS) ===")
    _emit(
        "planned_net_rr_tp1",
        f"Net Planned TP1 R:R (SPEC Veto #2 basis, c={est_round_trip_cost_pct:.4f})",
    )
    _emit(
        "planned_gross_rr_tp1",
        "Gross Planned TP1 R:R (|tp1 - raw_entry| / |raw_entry - sl|)",
    )
    print("*NetUSD and PF computed on per-TF rebased $10,000 IS equity curves.")


def _print_q5_long_vs_short(is_df: pd.DataFrame) -> None:
    """Question 5: Long vs. Short directional symmetry per timeframe and total."""
    print("\n=== 5. Long vs. Short Directional Symmetry (IS, per-TF rebased $10k) ===")
    hdr = (
        f"{'TF':<8} {'Dir':<6} {'Trd':>4} {'Win%':>6} {'TP1%':>6} "
        f"{'AvgW(R)':>8} {'AvgL(R)':>8} {'Exp(R)':>8} {'Sum(R)':>8} {'PF':>6} {'NetUSD':>11}"
    )
    print(hdr)
    print("-" * len(hdr))
    rows: list[tuple[str, str, pd.DataFrame]] = []
    for tf in TF_ORDER:
        for d in ("LONG", "SHORT"):
            rows.append((tf, d, is_df.loc[(is_df["entry_tf"] == tf) & (is_df["direction"] == d)]))
    for d in ("LONG", "SHORT"):
        rows.append(("TOTAL", d, is_df.loc[is_df["direction"] == d]))

    for tf_label, d, sub in rows:
        n = len(sub)
        if n == 0:
            print(
                f"{tf_label:<8} {d:<6} {0:>4} {'0.0%':>6} {'0.0%':>6} "
                f"{'+0.00':>8} {'+0.00':>8} {'+0.000':>8} {'+0.00':>8} {'0.00':>6} {'+0.00':>11}"
            )
            continue
        wins = sub.loc[sub["r_multiple"] > 0.0]
        losses = sub.loc[sub["r_multiple"] < 0.0]
        win_pct = len(wins) / n * 100.0
        tp1_pct = float(sub["tp1_hit"].astype(bool).mean() * 100.0)
        avg_w = float(wins["r_multiple"].mean()) if len(wins) > 0 else 0.0
        avg_l = float(losses["r_multiple"].mean()) if len(losses) > 0 else 0.0
        exp_r = float(sub["r_multiple"].mean())
        sum_r = float(sub["r_multiple"].sum())
        pf = _profit_factor(sub["rb_net_usd"])
        net_usd = float(sub["rb_net_usd"].sum())
        print(
            f"{tf_label:<8} {d:<6} {n:>4} {win_pct:>5.1f}% {tp1_pct:>5.1f}% "
            f"{avg_w:>+8.2f} {avg_l:>+8.2f} {exp_r:>+8.3f} {sum_r:>+8.2f} "
            f"{_fmt_pf(pf):>6} {net_usd:>+11,.2f}"
        )


def _print_q6_gross_vs_net_and_sl_pct(is_df: pd.DataFrame) -> None:
    """Question 6: Gross vs. net edge, trading friction vs. 1R, and sl_distance_pct."""
    work = is_df.copy()
    work["sl_distance_pct"] = (
        (work["raw_entry_price"] - work["sl_price"]).abs() / work["raw_entry_price"] * 100.0
    )
    work["rb_friction_usd"] = work["rb_fees_usd"] + work["rb_slip_usd"]
    work["friction_pct_of_1r"] = np.where(
        work["initial_risk_usd"] > 0.0,
        (work["fees_usd"] + work["slippage_usd"]) / work["initial_risk_usd"] * 100.0,
        0.0,
    )
    work["gross_r"] = np.where(
        work["initial_risk_usd"] > 0.0,
        work["gross_pnl_usd"] / work["initial_risk_usd"],
        0.0,
    )

    print("\n=== 6. Gross vs. Net Edge & sl_distance_pct Distribution (IS, per-TF rebased $10k) ===")
    hdr = (
        f"{'TF':<8} {'Trd':>4} {'MinSL%':>7} {'MedSL%':>7} {'MaxSL%':>7} "
        f"{'GrossUSD':>10} {'FricUSD':>9} {'FundUSD':>8} {'NetUSD':>10} "
        f"{'GrsPF':>6} {'NetPF':>6} {'GrsExpR':>8} {'NetExpR':>8} {'Fric%1R(avg/med)':>17}"
    )
    print(hdr)
    print("-" * len(hdr))
    slices: list[tuple[str, pd.DataFrame]] = [
        (tf, work.loc[work["entry_tf"] == tf]) for tf in TF_ORDER
    ]
    slices.append(("TOTAL", work))

    for label, sub in slices:
        n = len(sub)
        if n == 0:
            continue
        sl_p = sub["sl_distance_pct"]
        gross_usd = float(sub["rb_gross_usd"].sum())
        fric_usd = float(sub["rb_friction_usd"].sum())
        fund_usd = float(sub["rb_fund_usd"].sum())
        net_usd = float(sub["rb_net_usd"].sum())
        g_pf = _profit_factor(sub["rb_gross_usd"])
        n_pf = _profit_factor(sub["rb_net_usd"])
        g_exp = float(sub["gross_r"].mean())
        n_exp = float(sub["r_multiple"].mean())
        f_avg = float(sub["friction_pct_of_1r"].mean())
        f_med = float(sub["friction_pct_of_1r"].median())
        print(
            f"{label:<8} {n:>4} {float(sl_p.min()):>6.2f}% {float(sl_p.median()):>6.2f}% "
            f"{float(sl_p.max()):>6.2f}% {gross_usd:>+10,.2f} {fric_usd:>9,.2f} "
            f"{fund_usd:>+8,.2f} {net_usd:>+10,.2f} {_fmt_pf(g_pf):>6} {_fmt_pf(n_pf):>6} "
            f"{g_exp:>+8.3f} {n_exp:>+8.3f} {f'{f_avg:.1f}% / {f_med:.1f}%':>17}"
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only diagnostic of 70% In-Sample Variant A (closed_candle) trades."
    )
    parser.add_argument(
        "--config",
        type=str,
        default="config/settings.yaml",
        help="Path to YAML settings file (default: config/settings.yaml).",
    )
    parser.add_argument(
        "--trades-csv",
        type=str,
        default="data/reports/phase3_backtest/trades_closed_candle.csv",
        help="Path to Variant A closed_candle trade-log CSV.",
    )
    parser.add_argument(
        "--post-sl-bars",
        type=int,
        default=20,
        help="Number of post-SL bars to inspect for stop-hunt recovery (default: 20).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    csv_path = Path(args.trades_csv)
    if not csv_path.exists():
        print(f"ERROR: Trade CSV not found: {csv_path}. Run scripts/run_backtest.py first.")
        return 1

    settings = load_settings(args.config)
    df = pd.read_csv(csv_path)
    if df.empty:
        print("ERROR: Trade CSV is empty.")
        return 1

    if "variant" in df.columns and not (df["variant"] == "closed_candle").all():
        print("ERROR: Expected only Variant A ('closed_candle') rows in trades CSV.")
        return 1

    df["entry_time_utc"] = pd.to_datetime(df["entry_time_utc"], utc=True)
    df["exit_time_utc"] = pd.to_datetime(df["exit_time_utc"], utc=True)

    present_symbols = sorted(df["symbol"].unique().tolist())
    present_tfs = [tf for tf in TF_ORDER if tf in set(df["entry_tf"].unique())]
    split_by_tf, bar_cache = _load_is_split_and_bars(args.config, present_symbols, present_tfs)

    # Strictly filter to 70% In-Sample trades; Out-of-Sample rows are discarded untouched.
    is_mask = pd.Series(
        [
            entry_ts <= split_by_tf[str(tf)]
            for entry_ts, tf in zip(df["entry_time_utc"], df["entry_tf"], strict=True)
        ],
        index=df.index,
    )
    oos_excluded_count = int((~is_mask).sum())
    is_raw = df.loc[is_mask].copy()

    # Safety assertion: zero OOS entries and zero trades crossing past split_time_utc.
    for row in is_raw.itertuples(index=False):
        cutoff = split_by_tf[str(row.entry_tf)]
        assert row.entry_time_utc <= cutoff, f"OOS entry leak detected: {row.signal_id}"

    crossing = sum(
        1
        for row in is_raw.itertuples(index=False)
        if row.exit_time_utc > split_by_tf[str(row.entry_tf)]
    )

    is_df = _rebase_is_dataframe_per_tf(
        is_raw, initial_equity_usd=settings.backtest.initial_equity_usd
    )
    sl_df = is_df.loc[is_df["exit_reason"] == "SL"].copy()

    print("=== Phase 3 In-Sample (70%) Read-Only Failure Diagnostic — Variant A (closed_candle) ===")
    print(
        f"Source CSV          : {csv_path} (total={len(df)}, IS analyzed={len(is_df)}, "
        f"OOS excluded/untouched={oos_excluded_count})"
    )
    print(
        f"IS losing SL trades : {len(sl_df)} / {len(is_df)} "
        f"({len(sl_df) / len(is_df) * 100:.2f}%) | IS trades crossing split: {crossing}"
    )
    print("Per-TF IS cutoffs   :")
    for tf in present_tfs:
        n_tf = int((is_df["entry_tf"] == tf).sum())
        n_sl_tf = int((sl_df["entry_tf"] == tf).sum())
        print(
            f"  {tf:<4}: <= {split_by_tf[tf].strftime('%Y-%m-%d %H:%M UTC')}  "
            f"(IS trades={n_tf}, SL={n_sl_tf} [{n_sl_tf / n_tf * 100:.1f}%])"
        )

    _print_q1_mfe(sl_df, bar_cache)
    _print_q2_stop_hunt(sl_df, bar_cache, lookahead_bars=args.post_sl_bars)
    _print_q3_bars_to_sl(sl_df)
    _print_q4_planned_tp1_rr(is_df, est_round_trip_cost_pct=settings.risk.est_round_trip_cost_pct)
    _print_q5_long_vs_short(is_df)
    _print_q6_gross_vs_net_and_sl_pct(is_df)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

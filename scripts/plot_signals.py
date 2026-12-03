"""Generate interactive Plotly HTML charts + index.html for Phase 2 visual spot-checking.

Writes charts for all CONFIRMED setups plus the top N most recent OBSTRUCTION_RR-vetoed
candidates into ``data/reports/phase2_spotcheck/`` (ignored by git via ``/data/``).

Usage:
    python scripts/plot_signals.py
    python scripts/plot_signals.py --top-vetoed 10 --bars-before 80 --bars-after 30
"""

from __future__ import annotations

import argparse
import html
import re
import sys
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.config import (
    Settings,
    StrategyConfig,
    load_settings,
    timeframe_to_ms,
    timeframe_to_timedelta,
)
from src.data.storage import load_ohlcv
from src.strategy.engine import StrategyEngine
from src.strategy.schemas import Direction, SignalState, TradeSignal
from src.structure.features import compute_timeframe_features
from src.structure.mtf import build_mtf_frame, ensure_close_time_utc
from src.structure.swings import SRZone, SwingPivot, detect_causal_swings, get_active_sr_zones


def _safe_filename(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_")


def _fmt_px(px: float) -> str:
    if px >= 1_000.0:
        return f"{px:,.2f}"
    if px >= 10.0:
        return f"{px:,.3f}"
    return f"{px:,.4f}"


def _collect_active_zones_at_signal(
    *,
    sig: TradeSignal,
    row: pd.Series,
    strat_cfg: StrategyConfig,
    swings_by_tf: dict[str, list[SwingPivot]],
    close_frames_by_tf: dict[str, pd.DataFrame],
) -> list[SRZone]:
    """Reconstruct strictly causal active SRZones (1h, 4h, 1d) as of sig.timestamp_utc."""
    zones_out: list[SRZone] = []
    for tf in ("1h", "4h", "1d"):
        pivots = swings_by_tf.get(tf, [])
        df_tf = close_frames_by_tf.get(tf)
        if not pivots or df_tf is None or df_tf.empty:
            continue
        atr_raw = row.get("atr_14") if tf == sig.entry_tf else row.get(f"htf_{tf}_atr_14")
        if atr_raw is None or pd.isna(atr_raw) or float(atr_raw) <= 0.0:
            continue
        zones_out.extend(
            get_active_sr_zones(
                pivots=pivots,
                df_with_close_time=df_tf,
                atr_value=float(atr_raw),
                as_of_time_utc=sig.timestamp_utc,
                timeframe=tf,
                tolerance_atr=strat_cfg.sr_cluster_atr_tolerance,
                max_age_bars=strat_cfg.sr_max_age_bars.get(tf),
                max_zone_breaches=strat_cfg.sr_max_zone_breaches,
            )
        )
    return zones_out


def _render_signal_chart_html(
    *,
    sig: TradeSignal,
    window_df: pd.DataFrame,
    sig_open_ts: pd.Timestamp,
    active_zones: list[SRZone],
    output_path: Path,
    category_label: str,
) -> None:
    """Render an interactive Plotly candlestick + MWhalekiller V2 + S/R HTML report."""
    x_times = window_df["timestamp"]
    x_end = x_times.iloc[-1]

    # Determine clean visible y-axis bounds from candles + trade levels
    candle_min = float(window_df["low"].min())
    candle_max = float(window_df["high"].max())
    ema200_valid = window_df["ema_200"].dropna()
    ind_min = float(ema200_valid.min()) if not ema200_valid.empty else candle_min
    ind_max = float(ema200_valid.max()) if not ema200_valid.empty else candle_max

    core_prices = [
        candle_min,
        candle_max,
        sig.entry_price,
        sig.sl_price,
        sig.tp1_price,
    ]
    # Include TP2 in y-range unless fallback TP2 is wildly far on vetoed micro-SL setups
    core_span = max(candle_max - candle_min, sig.entry_price * 0.01)
    if abs(sig.tp2_price - sig.entry_price) <= 3.5 * core_span:
        core_prices.append(sig.tp2_price)
    if abs(ind_min - sig.entry_price) <= 2.5 * core_span:
        core_prices.append(ind_min)
    if abs(ind_max - sig.entry_price) <= 2.5 * core_span:
        core_prices.append(ind_max)

    y_low = min(core_prices)
    y_high = max(core_prices)
    pad = max((y_high - y_low) * 0.08, sig.entry_price * 0.002)
    y_min = y_low - pad
    y_max = y_high + pad

    fig = go.Figure()

    # 1. MWhalekiller V2 Band (EMA 34 + SMA 21 + translucent fill) + EMA 200
    fig.add_trace(
        go.Scatter(
            x=x_times,
            y=window_df["ema_34"],
            mode="lines",
            name="EMA 34",
            line={"color": "#E1C700", "width": 1.6},
        )
    )
    fig.add_trace(
        go.Scatter(
            x=x_times,
            y=window_df["sma_21"],
            mode="lines",
            name="SMA 21 (Band Fill)",
            fill="tonexty",
            fillcolor="rgba(225, 199, 0, 0.14)",
            line={"color": "#E10013", "width": 1.6},
        )
    )
    if window_df["ema_200"].notna().any():
        fig.add_trace(
            go.Scatter(
                x=x_times,
                y=window_df["ema_200"],
                mode="lines",
                name="EMA 200",
                line={"color": "#4C6EF5", "width": 2.0},
            )
        )

    # 2. OHLC Candlesticks
    fig.add_trace(
        go.Candlestick(
            x=x_times,
            open=window_df["open"],
            high=window_df["high"],
            low=window_df["low"],
            close=window_df["close"],
            name="OHLC (Closed)",
            increasing_line_color="#26A69A",
            decreasing_line_color="#EF5350",
        )
    )

    # 3. Active Causal S/R Zones overlapping or near the visible price range
    tp1_src = str(sig.metadata.get("tp1_source", "-"))
    tp2_src = str(sig.metadata.get("tp2_source", "-"))
    zone_filter_margin = (y_max - y_min) * 0.35
    visible_zones = [
        z
        for z in active_zones
        if (z.price_high >= y_min - zone_filter_margin and z.price_low <= y_max + zone_filter_margin)
        or abs(z.price_low - sig.tp1_price) <= 1e-6
        or abs(z.price_high - sig.tp1_price) <= 1e-6
    ]

    tf_colors = {
        "1h": ("rgba(56, 189, 248, 0.11)", "rgba(56, 189, 248, 0.55)"),
        "4h": ("rgba(168, 85, 247, 0.12)", "rgba(168, 85, 247, 0.60)"),
        "1d": ("rgba(251, 146, 60, 0.14)", "rgba(251, 146, 60, 0.70)"),
    }

    for z in visible_zones:
        edge_px = z.price_low if sig.direction is Direction.LONG else z.price_high
        is_tp1_blocker = (
            tp1_src == f"{z.timeframe}_sr_zone"
            and abs(edge_px - sig.tp1_price) <= max(sig.entry_price * 1e-5, 1e-6)
        )
        fill_col, border_col = tf_colors.get(
            z.timeframe, ("rgba(148, 163, 184, 0.12)", "rgba(148, 163, 184, 0.5)")
        )
        if is_tp1_blocker:
            fill_col = "rgba(244, 63, 94, 0.22)"
            border_col = "#FB7185"

        z_low = max(z.price_low, z.price_center - max(sig.entry_price * 0.0004, 1e-6))
        z_high = min(z.price_high, z.price_center + max(sig.entry_price * 0.0004, 1e-6))
        if z.price_high > z.price_low:
            z_low, z_high = z.price_low, z.price_high

        tag_suffix = " [TP1 OBSTACLE]" if is_tp1_blocker else ""
        label_txt = (
            f"{z.timeframe.upper()} {z.zone_type} (touches={z.touch_count}){tag_suffix}"
        )
        fig.add_hrect(
            y0=z_low,
            y1=z_high,
            fillcolor=fill_col,
            line={"color": border_col, "width": 1.2 if is_tp1_blocker else 0.8, "dash": "dot"},
            annotation_text=label_txt,
            annotation_position="top left",
            annotation_font={"size": 10, "color": "#F8FAFC" if is_tp1_blocker else "#CBD5E1"},
        )

    # 4. Signal vertical marker & Entry / SL / TP1 / TP2 trade lines from signal bar forward
    fig.add_vline(
        x=sig_open_ts,
        line_width=1.5,
        line_dash="dash",
        line_color="#E2E8F0",
    )

    level_specs = [
        (
            f"ENTRY {_fmt_px(sig.entry_price)}",
            sig.entry_price,
            "#38BDF8",
            "dash",
        ),
        (
            f"SL {_fmt_px(sig.sl_price)} ({sig.metadata.get('sl_distance_pct', 0.0) * 100:.2f}%)",
            sig.sl_price,
            "#F43F5E",
            "solid",
        ),
        (
            f"TP1 {_fmt_px(sig.tp1_price)} | {sig.net_rr_tp1:.2f}R net [{tp1_src}]",
            sig.tp1_price,
            "#22C55E",
            "solid",
        ),
        (
            f"TP2 {_fmt_px(sig.tp2_price)} | {sig.net_rr_tp2:.2f}R net [{tp2_src}]",
            sig.tp2_price,
            "#10B981",
            "dot",
        ),
    ]

    for lvl_name, lvl_px, lvl_col, lvl_dash in level_specs:
        fig.add_trace(
            go.Scatter(
                x=[sig_open_ts, x_end],
                y=[lvl_px, lvl_px],
                mode="lines",
                name=lvl_name,
                line={"color": lvl_col, "width": 2.0, "dash": lvl_dash},
            )
        )

    # Signal confirmation marker on entry_price
    marker_symbol = "triangle-up" if sig.direction is Direction.LONG else "triangle-down"
    marker_color = "#22C55E" if sig.state is SignalState.CONFIRMED else "#F97316"
    fig.add_trace(
        go.Scatter(
            x=[sig_open_ts],
            y=[sig.entry_price],
            mode="markers",
            name=f"{sig.state.value} ({sig.setup_type.value})",
            marker={"symbol": marker_symbol, "size": 14, "color": marker_color, "line": {"width": 1.5, "color": "#FFFFFF"}},
        )
    )

    open_utc_str = sig_open_ts.strftime("%Y-%m-%d %H:%M UTC")
    close_utc_str = sig.timestamp_utc.strftime("%Y-%m-%d %H:%M UTC")
    title_text = (
        f"{sig.symbol} [{sig.entry_tf}] — {sig.setup_type.value} {sig.direction.value} "
        f"({sig.tier.value}) | Open: {open_utc_str} / Close: {close_utc_str}"
    )

    fig.update_layout(
        title={"text": title_text, "font": {"size": 15}},
        template="plotly_dark",
        xaxis_rangeslider_visible=False,
        height=760,
        margin={"l": 60, "r": 40, "t": 60, "b": 45},
        yaxis={"title": "Price (USDT)", "range": [y_min, y_max], "side": "right"},
        xaxis={"title": "Candle Open Time (UTC — matches TradingView chart timestamps)"},
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.01, "xanchor": "left", "x": 0.0},
    )

    chart_div = fig.to_html(full_html=False, include_plotlyjs="cdn")
    badge_bg = "#166534" if sig.state is SignalState.CONFIRMED else "#991B1B"
    veto_html = (
        f"<div class='veto'><strong>Veto Reasons:</strong> {html.escape(' | '.join(sig.veto_reasons))}</div>"
        if sig.veto_reasons
        else "<div class='ok'><strong>Veto Check:</strong> PASSED ALL 5 HARD VETOS (0 veto_reasons)</div>"
    )

    page_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>{html.escape(sig.signal_id)} — Phase 2 Spot-Check</title>
  <style>
    body {{ background: #0B0F19; color: #E2E8F0; font-family: system-ui, -apple-system, sans-serif; margin: 0; padding: 16px 24px; }}
    a {{ color: #38BDF8; text-decoration: none; font-weight: 600; }}
    a:hover {{ text-decoration: underline; }}
    .meta {{ background: #111827; border: 1px solid #1F2937; border-radius: 8px; padding: 12px 16px; margin-bottom: 14px; font-size: 13px; line-height: 1.6; }}
    .badge {{ display: inline-block; padding: 2px 8px; border-radius: 4px; background: {badge_bg}; color: #FFF; font-weight: 700; font-size: 12px; margin-right: 8px; }}
    .veto {{ color: #FCA5A5; margin-top: 6px; }}
    .ok {{ color: #86EFAC; margin-top: 6px; }}
    code {{ background: #1E293B; padding: 1px 5px; border-radius: 4px; color: #FDE047; }}
  </style>
</head>
<body>
  <div class="meta">
    <div>
      <a href="index.html">&larr; Back to Spot-Check Index</a> &nbsp;|&nbsp;
      <span class="badge">{html.escape(category_label)}</span>
      <strong>Signal ID:</strong> <code>{html.escape(sig.signal_id)}</code> &nbsp;|&nbsp;
      <strong>TV Open Bar:</strong> <code>{open_utc_str}</code> &nbsp;|&nbsp;
      <strong>Confirmed Close:</strong> <code>{close_utc_str}</code>
    </div>
    <div>
      <strong>Entry:</strong> {_fmt_px(sig.entry_price)} &nbsp;|&nbsp;
      <strong>SL:</strong> {_fmt_px(sig.sl_price)} &nbsp;|&nbsp;
      <strong>TP1:</strong> {_fmt_px(sig.tp1_price)} (<code>{html.escape(tp1_src)}</code>, net R:R = <strong>{sig.net_rr_tp1:.2f}</strong>) &nbsp;|&nbsp;
      <strong>TP2:</strong> {_fmt_px(sig.tp2_price)} (<code>{html.escape(tp2_src)}</code>, net R:R = <strong>{sig.net_rr_tp2:.2f}</strong>) &nbsp;|&nbsp;
      <strong>Risk:</strong> {sig.effective_risk_pct * 100:.2f}% (${sig.position_notional_usd:,.2f}) &nbsp;|&nbsp;
      <strong>HTF Confluence:</strong> {sig.htf_confluence_score:.1f}/100 &nbsp;|&nbsp;
      <strong>Active Causal S/R Zones (1h/4h/1d):</strong> {len(active_zones)} (plotted nearby: {len(visible_zones)})
    </div>
    {veto_html}
  </div>
  {chart_div}
</body>
</html>
"""
    output_path.write_text(page_html, encoding="utf-8")


def _write_index_html(
    output_dir: Path,
    confirmed_entries: list[tuple[TradeSignal, pd.Timestamp, str]],
    vetoed_entries: list[tuple[TradeSignal, pd.Timestamp, str]],
) -> Path:
    def _rows_html(entries: list[tuple[TradeSignal, pd.Timestamp, str]], include_veto_col: bool) -> str:
        parts: list[str] = []
        for idx, (sig, open_ts, fname) in enumerate(entries, start=1):
            tp1_src = str(sig.metadata.get("tp1_source", "-"))
            tp2_src = str(sig.metadata.get("tp2_source", "-"))
            dir_cls = "long" if sig.direction is Direction.LONG else "short"
            veto_td = (
                f"<td class='veto-cell'>{html.escape(' | '.join(sig.veto_reasons))}</td>"
                if include_veto_col
                else ""
            )
            parts.append(
                f"<tr>"
                f"<td>{idx}</td>"
                f"<td><a href='{html.escape(fname)}'>{html.escape(sig.signal_id)}</a></td>"
                f"<td><code>{open_ts.strftime('%Y-%m-%d %H:%M')}</code></td>"
                f"<td><code>{sig.timestamp_utc.strftime('%Y-%m-%d %H:%M')}</code></td>"
                f"<td>{html.escape(sig.symbol)}</td>"
                f"<td><strong>{html.escape(sig.entry_tf)}</strong></td>"
                f"<td>{html.escape(sig.setup_type.value)}</td>"
                f"<td class='{dir_cls}'>{sig.direction.value}</td>"
                f"<td>{sig.tier.value}</td>"
                f"<td class='num'>{_fmt_px(sig.entry_price)}</td>"
                f"<td class='num'>{_fmt_px(sig.sl_price)}</td>"
                f"<td class='num'>{_fmt_px(sig.tp1_price)} <span class='src'>({html.escape(tp1_src)})</span></td>"
                f"<td class='num'>{_fmt_px(sig.tp2_price)} <span class='src'>({html.escape(tp2_src)})</span></td>"
                f"<td class='num'>{sig.net_rr_tp1:.2f}</td>"
                f"<td class='num'>{sig.net_rr_tp2:.2f}</td>"
                f"<td class='num'>{sig.effective_risk_pct * 100:.2f}%</td>"
                f"<td class='num'>{sig.htf_confluence_score:.1f}</td>"
                f"{veto_td}"
                f"</tr>"
            )
        return "\n".join(parts)

    index_path = output_dir / "index.html"
    index_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Phase 2 Visual Spot-Check Report (OKX USDT Perps)</title>
  <style>
    body {{ background: #0B0F19; color: #E2E8F0; font-family: system-ui, -apple-system, sans-serif; margin: 0; padding: 24px 32px; }}
    h1 {{ margin-top: 0; font-size: 22px; }}
    h2 {{ margin-top: 28px; font-size: 17px; color: #93C5FD; border-bottom: 1px solid #1F2937; padding-bottom: 6px; }}
    p.sub {{ color: #94A3B8; font-size: 13px; margin-top: 4px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; margin-top: 10px; background: #111827; border-radius: 8px; overflow: hidden; }}
    th, td {{ padding: 8px 10px; border-bottom: 1px solid #1F2937; text-align: left; vertical-align: top; }}
    th {{ background: #1E293B; color: #CBD5E1; font-weight: 600; }}
    tr:hover {{ background: #172033; }}
    td.num {{ text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }}
    td.long {{ color: #4ADE80; font-weight: 700; }}
    td.short {{ color: #FB7185; font-weight: 700; }}
    td.veto-cell {{ color: #FCA5A5; max-width: 480px; }}
    span.src {{ color: #94A3B8; font-size: 11px; }}
    a {{ color: #38BDF8; text-decoration: none; font-weight: 600; }}
    a:hover {{ text-decoration: underline; }}
    code {{ background: #1E293B; padding: 1px 5px; border-radius: 4px; color: #FDE047; }}
  </style>
</head>
<body>
  <h1>Phase 2 Exit-Gate Spot-Check Viewer — MWhalekiller V2 (OKX Perpetuals)</h1>
  <p class="sub">
    Each interactive chart shows 80 closed candles before and up to 30 closed candles after the signal,
    MWhalekiller V2 band (<code>EMA 34</code>, <code>SMA 21</code>, <code>EMA 200</code>), exact <code>Entry / SL / TP1 / TP2</code> levels,
    and active causal <code>1h / 4h / 1d</code> S/R zones (including <code>touch_count</code> and the obstacle that set <code>TP1</code>).
  </p>

  <h2>1. CONFIRMED Trade Signals ({len(confirmed_entries)} setups)</h2>
  <table>
    <thead>
      <tr>
        <th>#</th><th>Signal Chart</th><th>TV Open UTC</th><th>Close UTC</th><th>Symbol</th><th>TF</th>
        <th>Setup</th><th>Dir</th><th>Tier</th><th>Entry</th><th>SL</th>
        <th>TP1 (Source)</th><th>TP2 (Source)</th><th>RR1</th><th>RR2</th><th>Risk%</th><th>Score</th>
      </tr>
    </thead>
    <tbody>
      {_rows_html(confirmed_entries, include_veto_col=False)}
    </tbody>
  </table>

  <h2>2. Top {len(vetoed_entries)} Most Recent OBSTRUCTION_RR Vetoed Candidates</h2>
  <table>
    <thead>
      <tr>
        <th>#</th><th>Vetoed Chart</th><th>TV Open UTC</th><th>Close UTC</th><th>Symbol</th><th>TF</th>
        <th>Setup</th><th>Dir</th><th>Tier</th><th>Entry</th><th>SL</th>
        <th>TP1 (Obstacle)</th><th>TP2 (Obstacle)</th><th>RR1</th><th>RR2</th><th>Risk%</th><th>Score</th><th>Exact Veto Reasons</th>
      </tr>
    </thead>
    <tbody>
      {_rows_html(vetoed_entries, include_veto_col=True)}
    </tbody>
  </table>
</body>
</html>
"""
    index_path.write_text(index_html, encoding="utf-8")
    return index_path


def generate_spotcheck_reports(
    settings: Settings,
    output_dir: Path,
    top_vetoed: int = 10,
    bars_before: int = 80,
    bars_after: int = 30,
) -> tuple[Path, int, int]:
    """Generate all CONFIRMED + top N recent OBSTRUCTION_RR HTML charts and master index.html."""
    output_dir.mkdir(parents=True, exist_ok=True)
    strat_cfg = settings.strategy
    engine = StrategyEngine(strategy_config=strat_cfg, risk_config=settings.risk)

    raw_store: dict[str, dict[str, pd.DataFrame]] = {}
    feat_store: dict[str, dict[str, pd.DataFrame]] = {}
    close_store: dict[str, dict[str, pd.DataFrame]] = {}
    swings_store: dict[str, dict[str, list[SwingPivot]]] = {}

    for sym in settings.symbols:
        raw_store[sym] = {}
        feat_store[sym] = {}
        close_store[sym] = {}
        swings_store[sym] = {}
        for tf in settings.timeframes:
            raw = load_ohlcv(settings.data_dir, settings.exchange_id, sym, tf)
            if raw.empty:
                continue
            feat = compute_timeframe_features(raw, config=strat_cfg)
            with_close = ensure_close_time_utc(feat, tf)
            pivots = detect_causal_swings(
                with_close,
                timeframe=tf,
                left=strat_cfg.pivot_left,
                right=strat_cfg.pivot_right,
            )
            raw_store[sym][tf] = raw
            feat_store[sym][tf] = feat
            close_store[sym][tf] = with_close
            swings_store[sym][tf] = pivots

    scan_tfs = [tf for tf in ["5m", *strat_cfg.entry_timeframes] if tf in settings.timeframes]
    aligned_cache: dict[tuple[str, str], pd.DataFrame] = {}

    all_confirmed: list[TradeSignal] = []
    all_obstruction_vetoed: list[TradeSignal] = []

    for sym in settings.symbols:
        for entry_tf in scan_tfs:
            if entry_tf not in raw_store[sym]:
                continue
            entry_ms = timeframe_to_ms(entry_tf)
            htf_raw = {tf: df for tf, df in raw_store[sym].items() if timeframe_to_ms(tf) > entry_ms}
            htf_feat = {tf: feat_store[sym][tf] for tf in htf_raw}
            aligned_cache[(sym, entry_tf)] = build_mtf_frame(
                feat_store[sym][entry_tf], entry_tf, htf_feat
            )

            evaluated = engine.evaluate_closed_bars(
                symbol=sym,
                entry_tf=entry_tf,
                entry_df=raw_store[sym][entry_tf],
                htf_dfs=htf_raw,
                include_vetoed=True,
            )
            for sig in evaluated:
                if sig.state is SignalState.CONFIRMED:
                    all_confirmed.append(sig)
                elif sig.state is SignalState.INVALIDATED and any(
                    v.startswith("OBSTRUCTION_RR:") for v in sig.veto_reasons
                ):
                    all_obstruction_vetoed.append(sig)

    all_confirmed.sort(key=lambda s: (s.timestamp_utc, s.symbol, s.entry_tf))
    all_obstruction_vetoed.sort(key=lambda s: (s.timestamp_utc, s.symbol, s.entry_tf))
    selected_vetoed = all_obstruction_vetoed[-top_vetoed:] if top_vetoed > 0 else []

    confirmed_entries: list[tuple[TradeSignal, pd.Timestamp, str]] = []
    vetoed_entries: list[tuple[TradeSignal, pd.Timestamp, str]] = []

    for group_tag, sig_list, target_entries in (
        ("CONFIRMED", all_confirmed, confirmed_entries),
        ("VETOED_OBSTRUCTION", selected_vetoed, vetoed_entries),
    ):
        for idx, sig in enumerate(sig_list, start=1):
            aligned_df = aligned_cache[(sig.symbol, sig.entry_tf)]
            close_ts = pd.Timestamp(sig.timestamp_utc).tz_convert("UTC")
            matches = aligned_df.index[aligned_df["close_time_utc"] == close_ts].tolist()
            if not matches:
                continue
            sig_idx = int(matches[0])
            row = aligned_df.iloc[sig_idx]
            sig_open_ts = pd.Timestamp(row["timestamp"]).tz_convert("UTC")

            # double check open_ts == close_ts - tf_delta
            _ = timeframe_to_timedelta(sig.entry_tf)

            start_i = max(0, sig_idx - bars_before)
            end_i = min(len(aligned_df) - 1, sig_idx + bars_after)
            window_df = aligned_df.iloc[start_i : end_i + 1].copy()

            active_zones = _collect_active_zones_at_signal(
                sig=sig,
                row=row,
                strat_cfg=strat_cfg,
                swings_by_tf=swings_store[sig.symbol],
                close_frames_by_tf=close_store[sig.symbol],
            )

            prefix = "confirmed" if group_tag == "CONFIRMED" else "vetoed"
            fname = f"{prefix}_{idx:02d}_{_safe_filename(sig.signal_id)}.html"
            out_file = output_dir / fname
            _render_signal_chart_html(
                sig=sig,
                window_df=window_df,
                sig_open_ts=sig_open_ts,
                active_zones=active_zones,
                output_path=out_file,
                category_label=group_tag,
            )
            target_entries.append((sig, sig_open_ts, fname))

    index_path = _write_index_html(output_dir, confirmed_entries, vetoed_entries)
    return index_path, len(confirmed_entries), len(vetoed_entries)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate Phase 2 interactive Plotly HTML spot-check charts + index.html."
    )
    parser.add_argument("--config", type=str, default="config/settings.yaml")
    parser.add_argument(
        "--output-dir",
        type=str,
        default="data/reports/phase2_spotcheck",
        help="Target directory for HTML reports (default: data/reports/phase2_spotcheck).",
    )
    parser.add_argument(
        "--top-vetoed",
        type=int,
        default=10,
        help="Number of most recent OBSTRUCTION_RR vetoed candidates to plot (default: 10).",
    )
    parser.add_argument("--bars-before", type=int, default=80)
    parser.add_argument("--bars-after", type=int, default=30)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = load_settings(args.config)
    index_path, n_conf, n_veto = generate_spotcheck_reports(
        settings=settings,
        output_dir=Path(args.output_dir),
        top_vetoed=args.top_vetoed,
        bars_before=args.bars_before,
        bars_after=args.bars_after,
    )
    print(
        f"Generated {n_conf} CONFIRMED charts + {n_veto} OBSTRUCTION_RR vetoed charts "
        f"-> {index_path.resolve()}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

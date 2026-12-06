"""Phase 5A deterministic paper-trading runner for Track 1A (``trend_breakout_v1``).

Strictly paper/signal-only (ZERO live order execution). Reuses 100% of the causal indicator,
position sizing, adverse slippage, 8h perpetual funding accrual, pessimistic stop-exit,
monotonic trailing-stop ratchet, and ``1e-9`` PnL-identity code from
``src/strategy/trend_breakout.py`` and ``src/backtest/simulator.py`` — zero duplicated
strategy math.

Cycle ordering (mirrors ``simulate_trend_breakout_portfolio()`` event priority):
  1. Market data & funding sync (read-only CCXT -> Parquet upsert, or offline Parquet slice
     strictly filtered to ``close_time <= as_of_utc`` and ``funding.timestamp <= as_of_utc``),
     plus pre-fetch of scalar ``open[i + 1]`` for fresh breakout candidates **before** holding
     any SQLite write lock.
  2. Atomic ``BEGIN IMMEDIATE`` SQLite transaction:
       a. **Manage existing open positions FIRST** across all closed bars strictly after
          ``last_managed_bar_close_utc`` sorted by ``(close_ns, symbol)`` so every exit
          settles into ``realized_equity_usd`` before any new position is sized.
       b. **Scan the latest closed bar** per symbol (sorted lexicographically) for fresh
          entries (``max_concurrent_positions_per_symbol = 1``), filling at ``open[i + 1]``
          (``NEXT_BAR_OPEN``) or ``close[i]`` fallback (``SIGNAL_CLOSE_FALLBACK``) with
          explicit ``fill_source`` audit logging.
       c. Advance per-symbol and portfolio ``runner_state`` cursors and log ``CYCLE`` equity
          snapshot + ``DAILY_HEARTBEAT`` **only** when a newer closed bar was processed.
  3. Dispatch emitted alerts via ``TelegramNotifier`` **after** the SQLite commit so a
     Telegram failure can never corrupt or roll back persisted paper state.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

import ccxt.async_support as ccxt_async
import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from src.backtest.simulator import apply_adverse_slippage, compute_position_sizing
from src.config import RiskConfig, Settings, Track1AConfig, timeframe_to_ms
from src.data.exchange_client import CCXTExchangeClient, ExchangeClient
from src.data.storage import (
    load_funding_rates,
    load_ohlcv,
    upsert_funding_rates,
    upsert_ohlcv,
    validate_ohlcv_dataframe,
)
from src.notifications.telegram import (
    AlertEvent,
    AlertEventType,
    DispatchResult,
    TelegramNotifier,
    format_price,
)
from src.state.db import (
    PORTFOLIO_SCOPE_SYMBOL,
    EquitySnapshotRecord,
    PaperPositionRecord,
    PaperTradeRecord,
    RunnerStateRecord,
    SignalRecord,
    StateDB,
)
from src.strategy.schemas import Direction, format_signal_id
from src.strategy.trend_breakout import (
    ExitMode,
    TrendBreakoutOrderOutcome,
    TrendBreakoutParams,
    TrendBreakoutStream,
    compute_closed_trade_pnl,
    compute_next_trailing_stop,
    evaluate_bar_signal,
    evaluate_position_bar_exit,
    prepare_trend_breakout_stream,
)

logger = logging.getLogger(__name__)

FILL_SOURCE_NEXT_BAR_OPEN = "NEXT_BAR_OPEN"
FILL_SOURCE_SIGNAL_CLOSE_FALLBACK = "SIGNAL_CLOSE_FALLBACK"


class CycleResult(BaseModel):
    """Structured audit summary returned by ``run_track1a_cycle()``."""

    strategy_id: str
    timeframe: str
    as_of_utc: datetime
    latest_bar_close_utc: datetime | None = None
    dry_run: bool
    offline: bool

    bars_synced: int = 0
    funding_synced: int = 0
    symbols_evaluated: int = 0
    positions_managed: int = 0
    stops_trailed: int = 0
    positions_closed: int = 0
    signals_detected: int = 0
    entries_opened: int = 0
    signals_skipped: int = 0

    realized_equity_usd: float
    unrealized_pnl_usd: float = 0.0
    open_positions_count: int = 0
    open_risk_usd: float = 0.0
    open_risk_pct: float = 0.0

    alerts_emitted: list[AlertEvent] = Field(default_factory=list)
    dispatch_results: list[DispatchResult] = Field(default_factory=list)
    alerts_sent: int = 0
    alerts_failed: int = 0
    warnings: list[str] = Field(default_factory=list)


def _normalize_as_of_utc(as_of_utc: datetime | None) -> datetime:
    if as_of_utc is None:
        return datetime.now(UTC)
    if as_of_utc.tzinfo is None:
        raise ValueError("as_of_utc must be timezone-aware (UTC).")
    return as_of_utc.astimezone(UTC)


def _dt_to_utc_ns(dt: datetime) -> int:
    ts = pd.Timestamp(dt)
    if ts.tzinfo is None:
        raise ValueError("Timestamp must be timezone-aware (UTC).")
    return int(ts.tz_convert("UTC").as_unit("ns").value)


def _ns_to_utc_dt(ns: int) -> datetime:
    return pd.Timestamp(ns, unit="ns", tz="UTC").to_pydatetime()


def _params_from_config(cfg: Track1AConfig) -> TrendBreakoutParams:
    return TrendBreakoutParams(
        entry_lookback=cfg.entry_lookback,
        atr_sl_mult=cfg.atr_sl_mult,
        macro_ema_period=cfg.macro_ema_period,
        exit_mode=cfg.exit_mode,
    )


def _compute_portfolio_heat(
    open_positions: Mapping[str, PaperPositionRecord],
    realized_equity_usd: float,
) -> tuple[int, float, float]:
    count = len(open_positions)
    risk_usd = sum(p.initial_risk_usd for p in open_positions.values())
    risk_pct = (risk_usd / realized_equity_usd * 100.0) if realized_equity_usd > 0.0 else 0.0
    return count, risk_usd, risk_pct


def _compute_unrealized_pnl(
    open_positions: Mapping[str, PaperPositionRecord],
    streams: Mapping[str, TrendBreakoutStream],
    *,
    at_or_before_ns: int | None = None,
) -> float:
    """Compute causal mark-to-market unrealized PnL (monitoring only; never used for sizing).

    Uses each open position's latest closed bar ``close`` (``<= at_or_before_ns`` when given),
    net of already-incurred entry fee plus cumulative accrued funding.
    """
    total = 0.0
    for sym, pos in open_positions.items():
        stream = streams.get(sym)
        if stream is None or stream.n_bars == 0:
            continue
        if at_or_before_ns is not None:
            idx = int(np.searchsorted(stream.close_ns, at_or_before_ns, side="right")) - 1
            if idx < 0:
                continue
        else:
            idx = stream.n_bars - 1
        mark_close = float(stream.closes[idx])
        if not (math.isfinite(mark_close) and mark_close > 0.0):
            continue
        direction = Direction(pos.direction)
        mtm = direction.sign * pos.qty * (mark_close - pos.fill_price)
        total += mtm + pos.accrued_funding_usd - pos.entry_fee_usd
    return total


async def _sync_symbol_market_data(
    *,
    client: ExchangeClient,
    settings: Settings,
    symbol: str,
    timeframe: str,
    as_of_utc: datetime,
    target_bars: int,
    min_warmup_bars: int,
) -> tuple[int, int]:
    """Incrementally fetch newly closed OHLCV candles + 8h funding rates into Parquet."""
    tf_ms = timeframe_to_ms(timeframe)
    as_of_ms = int(as_of_utc.timestamp() * 1_000)
    bars_added = 0
    funding_added = 0

    existing = load_ohlcv(settings.data_dir, settings.exchange_id, symbol, timeframe)
    before_ohlcv_len = len(existing)
    if not existing.empty:
        last_ts_ms = int(existing["timestamp"].iloc[-1].timestamp() * 1_000)
        since_ms = last_ts_ms + tf_ms
        if since_ms + tf_ms <= as_of_ms:
            fwd_df = await client.fetch_ohlcv(
                symbol=symbol,
                timeframe=timeframe,
                since=since_ms,
                limit=target_bars,
                now_utc=as_of_utc,
            )
            if not fwd_df.empty:
                _, report = upsert_ohlcv(
                    fwd_df,
                    data_dir=settings.data_dir,
                    exchange_id=settings.exchange_id,
                    symbol=symbol,
                    timeframe=timeframe,
                )
                bars_added += max(0, report.row_count - before_ohlcv_len)
                before_ohlcv_len = report.row_count

        if before_ohlcv_len < min_warmup_bars:
            merged = load_ohlcv(settings.data_dir, settings.exchange_id, symbol, timeframe)
            first_ts_ms = int(merged["timestamp"].iloc[0].timestamp() * 1_000)
            needed = (target_bars - len(merged)) + 2
            bwd_df = await client.fetch_ohlcv(
                symbol=symbol,
                timeframe=timeframe,
                limit=max(1, needed),
                now_utc=as_of_utc,
                before_ts_ms=first_ts_ms,
            )
            if not bwd_df.empty:
                _, report = upsert_ohlcv(
                    bwd_df,
                    data_dir=settings.data_dir,
                    exchange_id=settings.exchange_id,
                    symbol=symbol,
                    timeframe=timeframe,
                )
                bars_added += max(0, report.row_count - before_ohlcv_len)
    else:
        df = await client.fetch_ohlcv(
            symbol=symbol,
            timeframe=timeframe,
            since=None,
            limit=target_bars,
            now_utc=as_of_utc,
        )
        if not df.empty:
            _, report = upsert_ohlcv(
                df,
                data_dir=settings.data_dir,
                exchange_id=settings.exchange_id,
                symbol=symbol,
                timeframe=timeframe,
            )
            bars_added += report.row_count

    funding_limit = settings.exchange_options.funding_max_records
    existing_f = load_funding_rates(settings.data_dir, settings.exchange_id, symbol)
    before_f_len = len(existing_f)
    if not existing_f.empty:
        last_f_ms = int(existing_f["timestamp"].iloc[-1].timestamp() * 1_000)
        if last_f_ms + 1 <= as_of_ms:
            fwd_f = await client.fetch_funding_rates(
                symbol=symbol,
                since=last_f_ms + 1,
                limit=funding_limit,
                now_utc=as_of_utc,
            )
            if not fwd_f.empty:
                _, after_f = upsert_funding_rates(
                    fwd_f,
                    data_dir=settings.data_dir,
                    exchange_id=settings.exchange_id,
                    symbol=symbol,
                )
                funding_added += max(0, after_f - before_f_len)
    else:
        init_f = await client.fetch_funding_rates(
            symbol=symbol,
            since=None,
            limit=funding_limit,
            now_utc=as_of_utc,
        )
        if not init_f.empty:
            _, after_f = upsert_funding_rates(
                init_f,
                data_dir=settings.data_dir,
                exchange_id=settings.exchange_id,
                symbol=symbol,
            )
            funding_added += after_f

    return bars_added, funding_added


def _load_closed_streams_from_parquet(
    *,
    settings: Settings,
    cfg: Track1AConfig,
    as_of_utc: datetime,
    extract_parquet_next_open: bool,
) -> tuple[dict[str, TrendBreakoutStream], dict[str, float], list[str]]:
    """Load strictly closed bars ``close_time <= as_of_utc`` & funding ``<= as_of_utc``.

    When ``extract_parquet_next_open=True``, also reads **only** the scalar ``open`` price of
    the bar whose ``timestamp == latest_closed.close_time`` if already present in Parquet
    (zero access to future ``high``/``low``/``close``/``volume``).
    """
    as_of_ts = pd.Timestamp(as_of_utc).tz_convert("UTC")
    streams: dict[str, TrendBreakoutStream] = {}
    parquet_next_opens: dict[str, float] = {}
    warnings: list[str] = []

    for sym in sorted(cfg.symbols):
        raw_df = load_ohlcv(settings.data_dir, settings.exchange_id, sym, cfg.timeframe)
        if raw_df.empty:
            warnings.append(f"{sym}: missing local {cfg.timeframe} Parquet data.")
            continue

        closed_mask = (raw_df["close_time"] <= as_of_ts) & raw_df["is_closed"].astype(bool)
        closed_df = raw_df.loc[closed_mask].reset_index(drop=True)
        if closed_df.empty:
            warnings.append(f"{sym}: no closed {cfg.timeframe} candles <= {as_of_utc.isoformat()}.")
            continue

        report = validate_ohlcv_dataframe(closed_df, timeframe=cfg.timeframe)
        if not report.is_valid:
            err_msg = "; ".join(report.errors)
            warnings.append(f"{sym}: OHLCV integrity failed ({err_msg}) — skipped.")
            logger.warning("Skipping %s due to OHLCV validation errors: %s", sym, err_msg)
            continue

        if extract_parquet_next_open:
            latest_close_ts = closed_df["close_time"].iloc[-1]
            next_open_rows = raw_df.loc[raw_df["timestamp"] == latest_close_ts, "open"]
            if len(next_open_rows) > 0:
                val = float(next_open_rows.iloc[0])
                if math.isfinite(val) and val > 0.0:
                    parquet_next_opens[sym] = val

        raw_funding = load_funding_rates(settings.data_dir, settings.exchange_id, sym)
        if not raw_funding.empty:
            closed_funding = raw_funding.loc[raw_funding["timestamp"] <= as_of_ts].reset_index(
                drop=True
            )
        else:
            closed_funding = raw_funding

        stream = prepare_trend_breakout_stream(
            symbol=sym,
            entry_tf=cfg.timeframe,
            entry_df=closed_df,
            macro_df=None,  # On 1d entry_tf, macro EMA-200 aligns directly on closed 1d closes.
            funding_df=closed_funding,
            macro_ema_period=cfg.macro_ema_period,
        )
        streams[sym] = stream

    return streams, parquet_next_opens, warnings


def _execute_track1a_state_transition(
    *,
    db: StateDB,
    cfg: Track1AConfig,
    params: TrendBreakoutParams,
    streams: Mapping[str, TrendBreakoutStream],
    resolved_next_opens: Mapping[str, float],
    as_of_utc: datetime,
    warnings: list[str],
    dry_run: bool,
    offline: bool,
    bars_synced: int,
    funding_synced: int,
) -> CycleResult:
    """Run the pure, atomic SQLite state transition for one Track 1A paper cycle."""
    strategy_id = cfg.strategy_id
    tf = cfg.timeframe
    sizing_risk_cfg = RiskConfig(
        risk_per_trade_pct=cfg.risk_per_trade_pct,
        max_leverage=cfg.max_leverage,
        min_sl_pct_htf=cfg.min_sl_pct,
        min_sl_pct_ltf=min(cfg.min_sl_pct, 0.0035),
    )

    alerts: list[AlertEvent] = []
    positions_managed = 0
    stops_trailed = 0
    positions_closed = 0
    signals_detected = 0
    entries_opened = 0
    signals_skipped = 0

    with db.transaction():
        portfolio_state = db.bootstrap_strategy(
            strategy_id=strategy_id,
            timeframe=tf,
            initial_equity_usd=cfg.initial_equity_usd,
            timestamp_utc=as_of_utc,
        )
        realized_equity = float(
            portfolio_state.realized_equity_usd
            if portfolio_state.realized_equity_usd is not None
            else cfg.initial_equity_usd
        )
        peak_equity = float(
            portfolio_state.peak_realized_equity_usd
            if portfolio_state.peak_realized_equity_usd is not None
            else realized_equity
        )
        cumulative_r = float(
            portfolio_state.cumulative_r if portfolio_state.cumulative_r is not None else 0.0
        )
        prev_portfolio_close = portfolio_state.last_processed_close_time_utc

        open_positions: dict[str, PaperPositionRecord] = {
            p.symbol: p for p in db.list_open_positions(strategy_id)
        }

        # ------------------------------------------------------------------
        # Step 2: Manage ALL open positions FIRST in strict (close_ns, symbol) order.
        # ------------------------------------------------------------------
        manage_events: list[tuple[int, str, int]] = []
        for sym, pos in open_positions.items():
            stream = streams.get(sym)
            if stream is None or stream.n_bars == 0:
                warnings.append(
                    f"{sym}: open position {pos.signal_id} could not be managed (no valid stream)."
                )
                continue
            last_managed_ns = _dt_to_utc_ns(pos.last_managed_bar_close_utc)
            start_b = int(np.searchsorted(stream.close_ns, last_managed_ns, side="right"))
            for b in range(start_b, stream.n_bars):
                manage_events.append((int(stream.close_ns[b]), sym, b))

        manage_events.sort()
        equity_mutated = False

        for close_ns_b, sym, b in manage_events:
            pos = open_positions.get(sym)
            if pos is None:
                continue  # Already closed on an earlier catch-up bar inside this cycle.

            stream = streams[sym]
            direction = Direction(pos.direction)
            pos_exit_mode = cast(ExitMode, pos.exit_mode)
            bar_open = float(stream.opens[b])
            bar_high = float(stream.highs[b])
            bar_low = float(stream.lows[b])
            bar_close_dt = _ns_to_utc_dt(close_ns_b)
            positions_managed += 1

            # Idempotent cumulative 8h funding accrual over (entry_time_utc, close_time[b]].
            entry_ns = _dt_to_utc_ns(pos.entry_time_utc)
            funding_pnl, f_exp, f_match, f_miss = stream.funding.accrue(
                direction=direction,
                entry_ns=entry_ns,
                exit_ns=close_ns_b,
                entry_notional_usd=pos.notional_usd,
                runner_notional_usd=pos.notional_usd,
                tp1_hit=False,
                tp1_ns=None,
            )

            hit, raw_exit, reason = evaluate_position_bar_exit(
                direction=direction,
                active_stop_price=pos.active_stop,
                trailing_activated=pos.trailing_activated,
                exit_mode=pos_exit_mode,
                bar_open=bar_open,
                bar_high=bar_high,
                bar_low=bar_low,
            )

            if hit and raw_exit is not None and reason is not None:
                acct = compute_closed_trade_pnl(
                    signal_id=pos.signal_id,
                    direction=direction,
                    qty=pos.qty,
                    raw_entry_price=pos.entry_price,
                    entry_fill_price=pos.fill_price,
                    entry_slippage_usd=pos.entry_slippage_usd,
                    entry_fee_usd=pos.entry_fee_usd,
                    entry_notional_usd=pos.notional_usd,
                    initial_risk_usd=pos.initial_risk_usd,
                    raw_exit_price=raw_exit,
                    taker_fee_pct=cfg.taker_fee_pct,
                    slippage_pct=cfg.slippage_pct,
                    funding_pnl_usd=funding_pnl,
                )
                realized_equity += acct.net_pnl_usd
                peak_equity = max(peak_equity, realized_equity)
                dd_pct = (
                    ((peak_equity - realized_equity) / peak_equity * 100.0)
                    if peak_equity > 0.0
                    else 0.0
                )
                cumulative_r += acct.r_multiple
                hold_hours = max(0.0, (close_ns_b - entry_ns) / 3_600_000_000_000.0)

                trade = PaperTradeRecord(
                    strategy_id=strategy_id,
                    signal_id=pos.signal_id,
                    symbol=sym,
                    timeframe=pos.timeframe,
                    direction=pos.direction,
                    exit_mode=pos.exit_mode,
                    entry_lookback=pos.entry_lookback,
                    atr_sl_mult=pos.atr_sl_mult,
                    macro_ema_period=pos.macro_ema_period,
                    signal_bar_close_time_utc=pos.signal_bar_close_time_utc,
                    entry_time_utc=pos.entry_time_utc,
                    exit_time_utc=bar_close_dt,
                    hold_hours=hold_hours,
                    signal_close_price=pos.signal_close_price,
                    entry_price=pos.entry_price,
                    fill_price=pos.fill_price,
                    fill_source=pos.fill_source,
                    initial_sl=pos.initial_sl,
                    final_stop=pos.active_stop,
                    raw_exit_price=acct.raw_exit_price,
                    exit_fill_price=acct.exit_fill_price,
                    equity_at_entry_usd=pos.equity_at_entry_usd,
                    effective_risk_pct=pos.effective_risk_pct,
                    initial_risk_usd=pos.initial_risk_usd,
                    notional_usd=pos.notional_usd,
                    qty=pos.qty,
                    effective_leverage=pos.effective_leverage,
                    leverage_capped=pos.leverage_capped,
                    exit_reason=reason.value,
                    gross_pnl_usd=acct.gross_pnl_usd,
                    slippage_usd=acct.slippage_usd,
                    fees_usd=acct.fees_usd,
                    funding_pnl_usd=acct.funding_pnl_usd,
                    net_pnl_usd=acct.net_pnl_usd,
                    r_multiple=acct.r_multiple,
                    equity_after_exit_usd=realized_equity,
                    funding_events_expected=f_exp,
                    funding_events_matched=f_match,
                    funding_events_missing=f_miss,
                    closed_at_utc=as_of_utc,
                )
                db.close_position_to_trade(trade)
                del open_positions[sym]
                positions_closed += 1
                equity_mutated = True

                open_cnt, open_r_usd, open_r_pct = _compute_portfolio_heat(
                    open_positions, realized_equity
                )
                unreal_at_exit = _compute_unrealized_pnl(
                    open_positions, streams, at_or_before_ns=close_ns_b
                )
                db.insert_equity_snapshot(
                    EquitySnapshotRecord(
                        strategy_id=strategy_id,
                        timestamp_utc=bar_close_dt,
                        event_type="EXIT",
                        realized_equity_usd=realized_equity,
                        unrealized_pnl_usd=unreal_at_exit,
                        total_equity_usd=realized_equity + unreal_at_exit,
                        peak_realized_equity_usd=peak_equity,
                        drawdown_pct=max(0.0, dd_pct),
                        cumulative_r=cumulative_r,
                        open_positions_count=open_cnt,
                        open_risk_usd=open_r_usd,
                        open_risk_pct=open_r_pct,
                        symbol=sym,
                        signal_id=pos.signal_id,
                        created_at_utc=as_of_utc,
                    )
                )
                alerts.append(
                    AlertEvent(
                        strategy_id=strategy_id,
                        event_type=AlertEventType.POSITION_CLOSED,
                        timestamp_utc=bar_close_dt,
                        timeframe=pos.timeframe,
                        symbol=sym,
                        signal_id=pos.signal_id,
                        direction=pos.direction,
                        entry_price=pos.entry_price,
                        fill_price=pos.fill_price,
                        fill_source=pos.fill_source,
                        initial_sl=pos.initial_sl,
                        active_stop=pos.active_stop,
                        exit_price=acct.raw_exit_price,
                        exit_fill_price=acct.exit_fill_price,
                        exit_reason=reason.value,
                        hold_hours=hold_hours,
                        risk_usd=pos.initial_risk_usd,
                        risk_pct=pos.effective_risk_pct,
                        notional_usd=pos.notional_usd,
                        qty=pos.qty,
                        effective_leverage=pos.effective_leverage,
                        gross_pnl_usd=acct.gross_pnl_usd,
                        slippage_usd=acct.slippage_usd,
                        fees_usd=acct.fees_usd,
                        funding_pnl_usd=acct.funding_pnl_usd,
                        net_pnl_usd=acct.net_pnl_usd,
                        r_multiple=acct.r_multiple,
                        realized_equity_usd=realized_equity,
                        drawdown_pct=max(0.0, dd_pct),
                        cumulative_r=cumulative_r,
                        open_positions_count=open_cnt,
                        open_risk_usd=open_r_usd,
                        open_risk_pct=open_r_pct,
                    )
                )
            else:
                # Position survived bar `b` -> monotonically ratchet stop for bar `b + 1`.
                ex_low_val: float | None = None
                ex_high_val: float | None = None
                if pos_exit_mode == "donchian_half":
                    _, _, ex_l, ex_h = stream.get_donchian(pos.entry_lookback)
                    ex_low_val = float(ex_l[b])
                    ex_high_val = float(ex_h[b])

                prev_stop = pos.active_stop
                new_stop, new_trailing, new_hh, new_ll = compute_next_trailing_stop(
                    direction=direction,
                    exit_mode=pos_exit_mode,
                    initial_sl_price=pos.initial_sl,
                    active_stop_price=pos.active_stop,
                    trailing_activated=pos.trailing_activated,
                    bar_high=bar_high,
                    bar_low=bar_low,
                    highest_high=pos.highest_high,
                    lowest_low=pos.lowest_low,
                    atr_14=float(stream.atr_14[b]),
                    exit_donchian_low=ex_low_val,
                    exit_donchian_high=ex_high_val,
                    atr_sl_mult=pos.atr_sl_mult,
                )
                trailed = (
                    (new_stop > prev_stop)
                    if direction is Direction.LONG
                    else (new_stop < prev_stop)
                )
                pos.active_stop = new_stop
                pos.trailing_activated = new_trailing
                pos.highest_high = new_hh
                pos.lowest_low = new_ll
                pos.accrued_funding_usd = funding_pnl
                pos.funding_events_expected = f_exp
                pos.funding_events_matched = f_match
                pos.funding_events_missing = f_miss
                pos.last_managed_bar_close_utc = bar_close_dt
                pos.updated_at_utc = as_of_utc
                db.update_open_position(pos)

                if trailed:
                    stops_trailed += 1
                    sl_span = abs(pos.entry_price - pos.initial_sl)
                    locked_r = (
                        direction.sign * (new_stop - pos.entry_price) / sl_span
                        if sl_span > 0.0
                        else None
                    )
                    open_cnt, open_r_usd, open_r_pct = _compute_portfolio_heat(
                        open_positions, realized_equity
                    )
                    alerts.append(
                        AlertEvent(
                            strategy_id=strategy_id,
                            event_type=AlertEventType.STOP_TRAILED,
                            timestamp_utc=bar_close_dt,
                            timeframe=pos.timeframe,
                            symbol=sym,
                            signal_id=pos.signal_id,
                            direction=pos.direction,
                            entry_price=pos.entry_price,
                            initial_sl=pos.initial_sl,
                            prev_stop=prev_stop,
                            active_stop=new_stop,
                            exit_mode=pos.exit_mode,
                            exit_lookback=max(5, pos.entry_lookback // 2),
                            locked_r=locked_r,
                            realized_equity_usd=realized_equity,
                            open_positions_count=open_cnt,
                            open_risk_usd=open_r_usd,
                            open_risk_pct=open_r_pct,
                        )
                    )

        # ------------------------------------------------------------------
        # Step 3: Scan latest closed bar per symbol for fresh entries.
        # ------------------------------------------------------------------
        metadata_json = json.dumps(
            {
                "entry_lookback": params.entry_lookback,
                "exit_lookback": params.exit_lookback,
                "atr_sl_mult": params.atr_sl_mult,
                "macro_ema_period": params.macro_ema_period,
                "exit_mode": params.exit_mode,
            },
            sort_keys=True,
        )

        for sym in sorted(streams.keys()):
            stream = streams[sym]
            if stream.n_bars == 0:
                continue
            last_idx = stream.n_bars - 1
            bar_close_ns = int(stream.close_ns[last_idx])
            bar_close_dt = _ns_to_utc_dt(bar_close_ns)

            sym_state = db.get_runner_state(strategy_id, sym, tf)
            if (
                sym_state is not None
                and sym_state.last_processed_close_time_utc is not None
                and sym_state.last_processed_close_time_utc >= bar_close_dt
            ):
                continue

            if db.signal_exists(strategy_id, sym, tf, bar_close_dt):
                db.upsert_runner_state(
                    RunnerStateRecord(
                        strategy_id=strategy_id,
                        symbol=sym,
                        timeframe=tf,
                        last_processed_close_time_utc=bar_close_dt,
                        last_run_at_utc=as_of_utc,
                    )
                )
                continue

            sig_res = evaluate_bar_signal(stream, last_idx, params)
            if sig_res is not None:
                signals_detected += 1
                direction, initial_sl, donchian_lvl, atr_14 = sig_res
                sig_id = format_signal_id(sym, tf, direction, bar_close_dt)
                sig_close = float(stream.closes[last_idx])
                macro_reg = int(stream.macro_regime[last_idx])

                def _record_skip(
                    outcome: TrendBreakoutOrderOutcome,
                    f_source: str | None = None,
                    *,
                    _sig_id: str = sig_id,
                    _sym: str = sym,
                    _bar_close_dt: datetime = bar_close_dt,
                    _direction: Direction = direction,
                    _sig_close: float = sig_close,
                    _donchian_lvl: float = donchian_lvl,
                    _atr_14: float = atr_14,
                    _initial_sl: float = initial_sl,
                    _macro_reg: int = macro_reg,
                ) -> None:
                    nonlocal signals_skipped
                    inserted = db.insert_signal(
                        SignalRecord(
                            strategy_id=strategy_id,
                            signal_id=_sig_id,
                            symbol=_sym,
                            timeframe=tf,
                            signal_bar_close_time_utc=_bar_close_dt,
                            direction=_direction.value,
                            close_price=_sig_close,
                            donchian_level=_donchian_lvl,
                            atr_14=_atr_14,
                            initial_sl=_initial_sl,
                            macro_regime=_macro_reg,
                            outcome=outcome.value,
                            fill_source=f_source,
                            metadata_json=metadata_json,
                            created_at_utc=as_of_utc,
                        ),
                        ignore_duplicate=True,
                    )
                    if inserted:
                        signals_skipped += 1

                if sym in open_positions:
                    _record_skip(TrendBreakoutOrderOutcome.SKIPPED_CONCURRENT)
                elif realized_equity <= 0.0:
                    _record_skip(TrendBreakoutOrderOutcome.SKIPPED_ZERO_EQUITY)
                else:
                    next_open_val = resolved_next_opens.get(sym)
                    if (
                        next_open_val is not None
                        and math.isfinite(next_open_val)
                        and next_open_val > 0.0
                    ):
                        raw_entry = float(next_open_val)
                        fill_source: Literal["NEXT_BAR_OPEN", "SIGNAL_CLOSE_FALLBACK"] = (
                            FILL_SOURCE_NEXT_BAR_OPEN
                        )
                    else:
                        raw_entry = sig_close
                        fill_source = FILL_SOURCE_SIGNAL_CLOSE_FALLBACK
                        logger.info(
                            "[%s] %s %s next-bar open unavailable; falling back to signal close %.6f.",
                            strategy_id,
                            sym,
                            tf,
                            sig_close,
                        )

                    if not (math.isfinite(raw_entry) and raw_entry > 0.0):
                        _record_skip(
                            TrendBreakoutOrderOutcome.SKIPPED_INVALID_GEOMETRY, fill_source
                        )
                    else:
                        gapped_past_sl = (
                            raw_entry <= initial_sl
                            if direction is Direction.LONG
                            else raw_entry >= initial_sl
                        )
                        if gapped_past_sl:
                            _record_skip(
                                TrendBreakoutOrderOutcome.SKIPPED_GAP_PAST_SL, fill_source
                            )
                        elif abs(raw_entry - initial_sl) / raw_entry < cfg.min_sl_pct:
                            _record_skip(
                                TrendBreakoutOrderOutcome.SKIPPED_INVALID_GEOMETRY, fill_source
                            )
                        else:
                            (
                                init_risk_usd,
                                notional_usd,
                                qty,
                                eff_lev,
                                lev_capped,
                            ) = compute_position_sizing(
                                current_equity=realized_equity,
                                raw_entry=raw_entry,
                                sl_price=initial_sl,
                                effective_risk_pct=cfg.risk_per_trade_pct,
                                risk_config=sizing_risk_cfg,
                            )
                            if qty <= 0.0 or notional_usd <= 0.0 or init_risk_usd <= 0.0:
                                _record_skip(
                                    TrendBreakoutOrderOutcome.SKIPPED_INVALID_GEOMETRY,
                                    fill_source,
                                )
                            else:
                                entry_fill = apply_adverse_slippage(
                                    raw_entry, direction, True, cfg.slippage_pct
                                )
                                entry_slip = qty * abs(entry_fill - raw_entry)
                                entry_fee = qty * entry_fill * cfg.taker_fee_pct

                                inserted = db.insert_signal(
                                    SignalRecord(
                                        strategy_id=strategy_id,
                                        signal_id=sig_id,
                                        symbol=sym,
                                        timeframe=tf,
                                        signal_bar_close_time_utc=bar_close_dt,
                                        direction=direction.value,
                                        close_price=sig_close,
                                        donchian_level=donchian_lvl,
                                        atr_14=atr_14,
                                        initial_sl=initial_sl,
                                        macro_regime=macro_reg,
                                        outcome=TrendBreakoutOrderOutcome.FILLED.value,
                                        fill_source=fill_source,
                                        metadata_json=metadata_json,
                                        created_at_utc=as_of_utc,
                                    ),
                                    ignore_duplicate=True,
                                )
                                if inserted:
                                    pos_rec = PaperPositionRecord(
                                        strategy_id=strategy_id,
                                        signal_id=sig_id,
                                        symbol=sym,
                                        timeframe=tf,
                                        direction=direction.value,
                                        exit_mode=params.exit_mode,
                                        entry_lookback=params.entry_lookback,
                                        atr_sl_mult=params.atr_sl_mult,
                                        macro_ema_period=params.macro_ema_period,
                                        signal_bar_close_time_utc=bar_close_dt,
                                        entry_time_utc=bar_close_dt,
                                        signal_close_price=sig_close,
                                        entry_price=raw_entry,
                                        fill_price=entry_fill,
                                        fill_source=fill_source,
                                        initial_sl=initial_sl,
                                        active_stop=initial_sl,
                                        trailing_activated=False,
                                        highest_high=None,
                                        lowest_low=None,
                                        equity_at_entry_usd=realized_equity,
                                        effective_risk_pct=cfg.risk_per_trade_pct,
                                        initial_risk_usd=init_risk_usd,
                                        notional_usd=notional_usd,
                                        qty=qty,
                                        effective_leverage=eff_lev,
                                        leverage_capped=lev_capped,
                                        entry_fee_usd=entry_fee,
                                        entry_slippage_usd=entry_slip,
                                        last_managed_bar_close_utc=bar_close_dt,
                                        opened_at_utc=as_of_utc,
                                        updated_at_utc=as_of_utc,
                                    )
                                    db.insert_open_position(pos_rec)
                                    open_positions[sym] = pos_rec
                                    entries_opened += 1

                                    open_cnt, open_r_usd, open_r_pct = _compute_portfolio_heat(
                                        open_positions, realized_equity
                                    )
                                    alerts.append(
                                        AlertEvent(
                                            strategy_id=strategy_id,
                                            event_type=AlertEventType.ENTRY_CONFIRMED,
                                            timestamp_utc=bar_close_dt,
                                            timeframe=tf,
                                            symbol=sym,
                                            signal_id=sig_id,
                                            direction=direction.value,
                                            entry_price=raw_entry,
                                            fill_price=entry_fill,
                                            fill_source=fill_source,
                                            initial_sl=initial_sl,
                                            active_stop=initial_sl,
                                            exit_mode=params.exit_mode,
                                            exit_lookback=params.exit_lookback,
                                            risk_usd=init_risk_usd,
                                            risk_pct=cfg.risk_per_trade_pct,
                                            notional_usd=notional_usd,
                                            qty=qty,
                                            effective_leverage=eff_lev,
                                            leverage_capped=lev_capped,
                                            realized_equity_usd=realized_equity,
                                            open_positions_count=open_cnt,
                                            open_risk_usd=open_r_usd,
                                            open_risk_pct=open_r_pct,
                                        )
                                    )

            db.upsert_runner_state(
                RunnerStateRecord(
                    strategy_id=strategy_id,
                    symbol=sym,
                    timeframe=tf,
                    last_processed_close_time_utc=bar_close_dt,
                    last_run_at_utc=as_of_utc,
                )
            )

        # ------------------------------------------------------------------
        # Step 4: Portfolio snapshot & DAILY_HEARTBEAT (only on new bar close).
        # ------------------------------------------------------------------
        global_latest_close = max(
            (_ns_to_utc_dt(int(s.close_ns[-1])) for s in streams.values() if s.n_bars > 0),
            default=None,
        )
        open_cnt, open_r_usd, open_r_pct = _compute_portfolio_heat(open_positions, realized_equity)
        unreal_total = _compute_unrealized_pnl(open_positions, streams)
        dd_pct = (
            ((peak_equity - realized_equity) / peak_equity * 100.0) if peak_equity > 0.0 else 0.0
        )

        is_new_portfolio_bar = global_latest_close is not None and (
            prev_portfolio_close is None or global_latest_close > prev_portfolio_close
        )
        if is_new_portfolio_bar and global_latest_close is not None:
            db.insert_equity_snapshot(
                EquitySnapshotRecord(
                    strategy_id=strategy_id,
                    timestamp_utc=global_latest_close,
                    event_type="CYCLE",
                    realized_equity_usd=realized_equity,
                    unrealized_pnl_usd=unreal_total,
                    total_equity_usd=realized_equity + unreal_total,
                    peak_realized_equity_usd=peak_equity,
                    drawdown_pct=max(0.0, dd_pct),
                    cumulative_r=cumulative_r,
                    open_positions_count=open_cnt,
                    open_risk_usd=open_r_usd,
                    open_risk_pct=open_r_pct,
                    created_at_utc=as_of_utc,
                )
            )
            db.upsert_runner_state(
                RunnerStateRecord(
                    strategy_id=strategy_id,
                    symbol=PORTFOLIO_SCOPE_SYMBOL,
                    timeframe=tf,
                    last_processed_close_time_utc=global_latest_close,
                    realized_equity_usd=realized_equity,
                    peak_realized_equity_usd=peak_equity,
                    cumulative_r=cumulative_r,
                    last_run_at_utc=as_of_utc,
                )
            )
            alerts.append(
                AlertEvent(
                    strategy_id=strategy_id,
                    event_type=AlertEventType.DAILY_HEARTBEAT,
                    timestamp_utc=global_latest_close,
                    timeframe=tf,
                    initial_equity_usd=cfg.initial_equity_usd,
                    realized_equity_usd=realized_equity,
                    unrealized_pnl_usd=unreal_total,
                    drawdown_pct=max(0.0, dd_pct),
                    cumulative_r=cumulative_r,
                    open_positions_count=open_cnt,
                    open_positions_summary=[
                        (s, p.direction) for s, p in sorted(open_positions.items())
                    ],
                    open_risk_usd=open_r_usd,
                    open_risk_pct=open_r_pct,
                    cycle_closed_count=positions_closed,
                    cycle_trailed_count=stops_trailed,
                    cycle_opened_count=entries_opened,
                    cycle_skipped_count=signals_skipped,
                    warnings=list(warnings),
                )
            )
        elif equity_mutated:
            db.upsert_runner_state(
                RunnerStateRecord(
                    strategy_id=strategy_id,
                    symbol=PORTFOLIO_SCOPE_SYMBOL,
                    timeframe=tf,
                    last_processed_close_time_utc=prev_portfolio_close,
                    realized_equity_usd=realized_equity,
                    peak_realized_equity_usd=peak_equity,
                    cumulative_r=cumulative_r,
                    last_run_at_utc=as_of_utc,
                )
            )

    return CycleResult(
        strategy_id=strategy_id,
        timeframe=tf,
        as_of_utc=as_of_utc,
        latest_bar_close_utc=global_latest_close,
        dry_run=dry_run,
        offline=offline,
        bars_synced=bars_synced,
        funding_synced=funding_synced,
        symbols_evaluated=len(streams),
        positions_managed=positions_managed,
        stops_trailed=stops_trailed,
        positions_closed=positions_closed,
        signals_detected=signals_detected,
        entries_opened=entries_opened,
        signals_skipped=signals_skipped,
        realized_equity_usd=realized_equity,
        unrealized_pnl_usd=unreal_total,
        open_positions_count=open_cnt,
        open_risk_usd=open_r_usd,
        open_risk_pct=open_r_pct,
        alerts_emitted=alerts,
        warnings=list(warnings),
    )


async def run_track1a_cycle(
    settings: Settings,
    *,
    as_of_utc: datetime | None = None,
    dry_run: bool = True,
    offline: bool = False,
    db: StateDB | None = None,
    db_path: str | Path | None = None,
    exchange_client: ExchangeClient | None = None,
    notifier: TelegramNotifier | None = None,
    next_bar_opens: Mapping[str, float] | None = None,
    use_parquet_next_bar_open: bool = True,
) -> CycleResult:
    """Execute one deterministic Track 1A (``trend_breakout_v1``) paper-trading cycle.

    ``dry_run=True`` commits paper state deterministically to SQLite and prints formatted
    alerts to console without sending any live Telegram HTTP requests.
    """
    ref_utc = _normalize_as_of_utc(as_of_utc)
    cfg = settings.track1a
    params = _params_from_config(cfg)
    tf = cfg.timeframe
    target_bars = settings.research_basket.target_bars_for_timeframe(
        tf, fallback=settings.warmup_bars
    )
    min_warmup_bars = max(cfg.macro_ema_period, cfg.entry_lookback) + 50

    bars_synced = 0
    funding_synced = 0
    warnings: list[str] = []
    live_next_opens: dict[str, float] = {}

    owns_client = False
    active_client: ExchangeClient | None = None
    if not offline:
        if exchange_client is not None:
            active_client = exchange_client
        else:
            active_client = CCXTExchangeClient(
                exchange_id=settings.exchange_id,
                options=settings.exchange_options,
            )
            owns_client = True

    owns_db = db is None
    active_db = db or StateDB(
        db_path if db_path is not None else settings.paper_trading.db_path,
        busy_timeout_ms=settings.paper_trading.busy_timeout_ms,
    )

    try:
        # Step 1a: Optional read-only exchange sync (strictly BEFORE any DB write lock).
        if active_client is not None:
            for sym in sorted(cfg.symbols):
                try:
                    b_add, f_add = await _sync_symbol_market_data(
                        client=active_client,
                        settings=settings,
                        symbol=sym,
                        timeframe=tf,
                        as_of_utc=ref_utc,
                        target_bars=target_bars,
                        min_warmup_bars=min_warmup_bars,
                    )
                    bars_synced += b_add
                    funding_synced += f_add
                except (ccxt_async.BaseError, OSError, TimeoutError, RuntimeError, ValueError) as exc:
                    msg = f"{sym}: live sync failed ({exc}); using cached Parquet if available."
                    warnings.append(msg)
                    logger.warning("%s", msg)

        # Step 1b: Load strictly closed Parquet bars & causal streams (0% look-ahead).
        streams, parquet_next_opens, load_warnings = _load_closed_streams_from_parquet(
            settings=settings,
            cfg=cfg,
            as_of_utc=ref_utc,
            extract_parquet_next_open=use_parquet_next_bar_open,
        )
        warnings.extend(load_warnings)

        # Step 1c: Pre-fetch live scalar open[i + 1] for candidate signals BEFORE DB lock.
        if active_client is not None:
            for sym, stream in sorted(streams.items()):
                if stream.n_bars == 0:
                    continue
                if next_bar_opens is not None and sym in next_bar_opens:
                    continue
                last_idx = stream.n_bars - 1
                bar_close_ns = int(stream.close_ns[last_idx])
                bar_close_dt = _ns_to_utc_dt(bar_close_ns)
                sym_state = active_db.get_runner_state(cfg.strategy_id, sym, tf)
                if (
                    sym_state is not None
                    and sym_state.last_processed_close_time_utc is not None
                    and sym_state.last_processed_close_time_utc >= bar_close_dt
                ):
                    continue
                if active_db.signal_exists(cfg.strategy_id, sym, tf, bar_close_dt):
                    continue
                if evaluate_bar_signal(stream, last_idx, params) is None:
                    continue
                expected_open_ms = bar_close_ns // 1_000_000
                try:
                    fetched_open = await active_client.fetch_open_candle_open_price(
                        symbol=sym,
                        timeframe=tf,
                        expected_open_ts_ms=expected_open_ms,
                    )
                    if (
                        fetched_open is not None
                        and math.isfinite(fetched_open)
                        and fetched_open > 0.0
                    ):
                        live_next_opens[sym] = float(fetched_open)
                except (ccxt_async.BaseError, OSError, TimeoutError, RuntimeError, ValueError) as exc:
                    msg = f"{sym}: open[i+1] lookup failed ({exc}); will use signal close fallback."
                    warnings.append(msg)
                    logger.warning("%s", msg)

        # Precedence: explicit next_bar_opens -> live exchange open -> offline Parquet open.
        resolved_next_opens: dict[str, float] = {}
        resolved_next_opens.update(parquet_next_opens)
        resolved_next_opens.update(live_next_opens)
        if next_bar_opens is not None:
            for sym, val in next_bar_opens.items():
                resolved_next_opens[sym] = float(val)

        # Step 2 + 3: Atomic SQLite paper state transition.
        result = _execute_track1a_state_transition(
            db=active_db,
            cfg=cfg,
            params=params,
            streams=streams,
            resolved_next_opens=resolved_next_opens,
            as_of_utc=ref_utc,
            warnings=warnings,
            dry_run=dry_run,
            offline=offline,
            bars_synced=bars_synced,
            funding_synced=funding_synced,
        )
    finally:
        if owns_client and active_client is not None:
            await active_client.close()
        if owns_db:
            active_db.close()

    # Step 4: Dispatch alerts strictly AFTER SQLite commit (fail-safe; never breaks state).
    if result.alerts_emitted:
        active_notifier = notifier or TelegramNotifier(settings.telegram)
        dispatch_results = active_notifier.send_events(result.alerts_emitted, dry_run=dry_run)
        result.dispatch_results = dispatch_results
        result.alerts_sent = sum(1 for r in dispatch_results if r.sent)
        result.alerts_failed = sum(1 for r in dispatch_results if r.error is not None)

    return result


def format_portfolio_status(
    db: StateDB,
    cfg: Track1AConfig,
    *,
    recent_trades_limit: int = 10,
) -> str:
    """Format a compact console status table for ``trend_breakout_v1`` from SQLite."""
    summary = db.get_portfolio_summary(
        cfg.strategy_id,
        cfg.timeframe,
        initial_equity_fallback=cfg.initial_equity_usd,
        recent_trades_limit=recent_trades_limit,
    )
    last_bar = summary["last_processed_close_time_utc"]
    last_bar_str = last_bar.strftime("%Y-%m-%d %H:%M UTC") if last_bar is not None else "never"
    pf = summary["profit_factor"]
    pf_str = "inf" if pf is None else f"{pf:.2f}"

    lines = [
        f"=== Paper Portfolio Status: {summary['strategy_id']} ({summary['timeframe']}) ===",
        f"DB Path          : {db.db_path}",
        f"Initialized      : {summary['initialized']}",
        f"Last Bar Close   : {last_bar_str}",
        (
            f"Realized Equity  : ${summary['realized_equity_usd']:,.2f} "
            f"(Peak ${summary['peak_realized_equity_usd']:,.2f} | DD {summary['drawdown_pct']:.2f}%)"
        ),
        (
            f"Net PnL / Cum R  : {summary['net_pnl_usd']:+,.2f} USD | "
            f"{summary['cumulative_r']:+.2f}R"
        ),
        (
            f"Closed Trades    : {summary['closed_trades_count']} "
            f"(Win {summary['win_rate'] * 100.0:.1f}% | PF {pf_str})"
        ),
        (
            f"Costs Logged     : Slip -${summary['total_slippage_usd']:,.2f} | "
            f"Fees -${summary['total_fees_usd']:,.2f} | "
            f"Fund {summary['total_funding_usd']:+,.2f}"
        ),
        f"Signals Logged   : {summary['signals_logged_count']}",
        (
            f"Open Positions   : {summary['open_positions_count']} | "
            f"Notional ${summary['open_notional_usd']:,.2f} | "
            f"Heat {summary['open_risk_pct']:.2f}% (${summary['open_risk_usd']:,.2f})"
        ),
    ]

    open_positions: list[PaperPositionRecord] = summary["open_positions"]
    if open_positions:
        lines.append("")
        lines.append("Open Positions:")
        lines.append(
            f"  {'Symbol':<15} {'Side':<5} {'EntryFill':>12} {'InitSL':>12} "
            f"{'ActiveStop':>12} {'Trail':<5} {'Risk$':>9} {'Lev':>6} {'FillSrc':<21}"
        )
        for p in open_positions:
            lines.append(
                f"  {p.symbol:<15} {p.direction:<5} {format_price(p.fill_price):>12} "
                f"{format_price(p.initial_sl):>12} {format_price(p.active_stop):>12} "
                f"{'YES' if p.trailing_activated else 'NO':<5} "
                f"{p.initial_risk_usd:>9.2f} {p.effective_leverage:>5.2f}x {p.fill_source:<21}"
            )

    recent_trades: list[PaperTradeRecord] = summary["recent_trades"]
    if recent_trades:
        lines.append("")
        lines.append(f"Recent Closed Trades (last {len(recent_trades)}):")
        lines.append(
            f"  {'ExitUTC':<16} {'Symbol':<15} {'Side':<5} {'Reason':<14} "
            f"{'Net$':>10} {'R':>7} {'EqAfter':>11}"
        )
        for t in recent_trades:
            ex_str = t.exit_time_utc.strftime("%Y-%m-%d %H:%M")
            lines.append(
                f"  {ex_str:<16} {t.symbol:<15} {t.direction:<5} {t.exit_reason:<14} "
                f"{t.net_pnl_usd:>+10.2f} {t.r_multiple:>+6.2f}R {t.equity_after_exit_usd:>11.2f}"
            )

    return "\n".join(lines)

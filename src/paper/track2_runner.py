"""Phase 5B deterministic 24/7 auto-paper runner for Track 2 (``mwhalekiller_scanner_v1``).

Strictly paper/signal-only (ZERO live order execution). Reuses canonical indicators
(``src/indicators/mwhalekiller.py``), strategy rules (``src/strategy/engine.py`` with
``require_ema200_warmup=True``), risk sizing (``src/risk/calculator.py`` &
``src/backtest/simulator.py``), causal ``1D``/``1W`` macro S/R zones
(``src/structure/macro_sr.py``), shared SQLite ledger (``src/state/db.py``), and
compact emoji Telegram alerts (``src/notifications/telegram.py``).

Cycle ordering:
  1. Read-only OHLCV (``15m``, ``1h``, ``4h``, ``1d``, ``1w``) & variable-interval funding
     sync (CCXT -> Parquet upsert, or offline Parquet slice strictly filtered to
     ``close_time <= as_of_utc`` and ``funding.timestamp <= as_of_utc``), plus pre-evaluation
     of latest closed bar signals and read-only scalar ``open[i + 1]`` lookups BEFORE any
     SQLite write lock.
  2. Single atomic ``BEGIN IMMEDIATE`` SQLite transaction:
       a. Manage all existing open ``mwhalekiller_scanner_v1`` paper positions FIRST in
          strict chronological ``(close_ns, symbol)`` order across the smallest available
          closed bars (``15m`` default, fallback to position ``entry_tf``), using pessimistic
          ``SL``-before-``TP1`` and ``BE_STOP``-before-``TP2`` resolution, ``50%`` maker
          partial at ``TP1`` + stop moved to ``BE + fee_buffer``, runner exit at ``TP2``
          maker or closed-bar ``entry_tf`` band invalidation (strictly on the position's
          own ``entry_tf`` close), variable-interval funding accrual, and ``<= 1e-9``
          net-PnL accounting identity verification.
       b. Scan latest closed bars for new entries in strict priority order
          ``4h (1) -> 1h (2) -> 15m (3)`` (sorted lexicographically by ``symbol`` within
          each timeframe). Enforces ``UNIQUE(strategy_id, symbol)`` across all timeframes
          (lower-priority / blocked candidates logged as ``SKIPPED_CONCURRENT`` without
          alert spam), mandatory causal ``1h`` + ``4h`` HTF alignment on ``15m``
          (``SKIPPED_HTF_MISALIGNED``), gap guards, and ``min_sl_pct`` floors.
       c. Advance per-``(symbol, timeframe)`` and portfolio cursors, write ``CYCLE`` equity
          snapshot, and emit at most one ``DAILY_HEARTBEAT`` per UTC calendar day.
  3. Dispatch emitted Telegram alerts AFTER the SQLite commit (with
     ``disable_notification=True`` on silent ``15m`` setups and optional inline
     ``TAKEN`` / ``SKIPPED`` review buttons without ever waiting for clicks).
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import ccxt.async_support as ccxt_async
import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from src.backtest.simulator import (
    FundingSchedule,
    apply_adverse_slippage,
    compute_position_sizing,
)
from src.config import (
    RiskConfig,
    Settings,
    StrategyConfig,
    Track2Config,
    Track2TimeframeRule,
    timeframe_to_ms,
)
from src.data.exchange_client import CCXTExchangeClient, ExchangeClient
from src.data.storage import (
    infer_funding_interval_hours,
    load_funding_rates,
    load_ohlcv,
    upsert_funding_rates,
    upsert_ohlcv,
    validate_funding_dataframe,
    validate_ohlcv_dataframe,
)
from src.notifications.telegram import (
    AlertEvent,
    AlertEventType,
    DispatchResult,
    TelegramNotifier,
    build_review_reply_markup,
    format_price,
)
from src.risk.calculator import compute_effective_risk_pct
from src.state.db import (
    PORTFOLIO_SCOPE_SYMBOL,
    USER_DECISION_UNREVIEWED,
    EquitySnapshotRecord,
    PaperPositionRecord,
    PaperTradeRecord,
    RunnerStateRecord,
    SignalRecord,
    StateDB,
)
from src.strategy.engine import StrategyEngine
from src.strategy.schemas import Direction, SignalState, TradeSignal
from src.structure.features import compute_timeframe_features
from src.structure.macro_sr import MacroSRContext, compute_macro_sr_context
from src.structure.mtf import ensure_close_time_utc

logger = logging.getLogger(__name__)

PORTFOLIO_SCOPE_TIMEFRAME = "*"
TRACK2_EXIT_MODE = "mwhalekiller_tp1_be_runner"
TRACK2_HEARTBEAT_DATE_KEY = "track2_last_heartbeat_date_utc"

FILL_SOURCE_NEXT_BAR_OPEN = "NEXT_BAR_OPEN"
FILL_SOURCE_SIGNAL_CLOSE_FALLBACK = "SIGNAL_CLOSE_FALLBACK"

OUTCOME_FILLED = "FILLED"
OUTCOME_SKIPPED_CONCURRENT = "SKIPPED_CONCURRENT"
OUTCOME_SKIPPED_HTF_MISALIGNED = "SKIPPED_HTF_MISALIGNED"
OUTCOME_SKIPPED_GAP_PAST_SL = "SKIPPED_GAP_PAST_SL"
OUTCOME_SKIPPED_GAP_PAST_TP1 = "SKIPPED_GAP_PAST_TP1"
OUTCOME_SKIPPED_MIN_SL_FLOOR = "SKIPPED_MIN_SL_FLOOR"
OUTCOME_SKIPPED_ZERO_EQUITY = "SKIPPED_ZERO_EQUITY"

_PNL_IDENTITY_TOL = 1e-9
_EVAL_TAIL_MIN_BARS = 1_000


class Track2CycleResult(BaseModel):
    """Structured audit summary returned by ``run_track2_cycle()``."""

    strategy_id: str
    as_of_utc: datetime
    latest_bar_close_utc: datetime | None = None
    dry_run: bool
    offline: bool

    bars_synced: int = 0
    funding_synced: int = 0
    symbols_evaluated: int = 0
    positions_managed: int = 0
    tp1_partials: int = 0
    positions_closed: int = 0
    signals_detected: int = 0
    entries_opened: int = 0
    signals_skipped: int = 0
    skipped_concurrent: int = 0
    skipped_htf_misaligned: int = 0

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


class TagSyncResult(BaseModel):
    """Summary returned by ``sync_telegram_review_tags()``."""

    updates_fetched: int = 0
    callbacks_applied: int = 0
    callbacks_ignored: int = 0
    callbacks_unmatched: int = 0
    previous_offset: int | None = None
    next_offset: int | None = None
    error: str | None = None


@dataclass(frozen=True)
class _PreparedCandidate:
    symbol: str
    rule: Track2TimeframeRule
    signal: TradeSignal
    signal_bar_close_utc: datetime
    signal_close_price: float
    macro_sr: MacroSRContext
    htf_states: dict[str, tuple[int | None, bool | None]]
    htf_aligned: bool
    htf_reject_reason: str | None
    raw_entry_price: float
    fill_source: str


def _dt_to_utc_ns(dt: datetime) -> int:
    ts = pd.Timestamp(dt)
    if ts.tzinfo is None:
        raise ValueError("Timestamp must be timezone-aware (UTC).")
    return int(ts.tz_convert("UTC").as_unit("ns").value)


def _ns_to_utc_dt(ns: int) -> datetime:
    return pd.Timestamp(ns, unit="ns", tz="UTC").to_pydatetime()


def _normalize_as_of_utc(as_of_utc: datetime | None) -> datetime:
    if as_of_utc is None:
        return datetime.now(UTC)
    if as_of_utc.tzinfo is None:
        raise ValueError("as_of_utc must be timezone-aware (UTC).")
    return as_of_utc.astimezone(UTC)


def _slice_closed_ohlcv(df: pd.DataFrame, timeframe: str, as_of_utc: datetime) -> pd.DataFrame:
    if df.empty:
        return df.copy()
    ready = ensure_close_time_utc(df, timeframe)
    cutoff = pd.Timestamp(as_of_utc)
    sliced = ready.loc[ready["close_time_utc"] <= cutoff].reset_index(drop=True)
    if "is_closed" in sliced.columns and not sliced.empty:
        sliced = sliced.loc[sliced["is_closed"].astype(bool)].reset_index(drop=True)
    return sliced


def _slice_funding(df: pd.DataFrame, as_of_utc: datetime) -> pd.DataFrame:
    if df.empty:
        return df.copy()
    out = df.copy()
    out["timestamp"] = pd.to_datetime(out["timestamp"], utc=True)
    cutoff = pd.Timestamp(as_of_utc)
    return out.loc[out["timestamp"] <= cutoff].sort_values("timestamp").reset_index(drop=True)


def _build_rule_risk_config(
    base_risk: RiskConfig,
    cfg: Track2Config,
    rule: Track2TimeframeRule,
) -> RiskConfig:
    is_ltf = timeframe_to_ms(rule.timeframe) <= timeframe_to_ms("15m")
    updates: dict[str, Any] = {
        "risk_per_trade_pct": rule.risk_per_trade_pct,
        "max_leverage": cfg.max_leverage,
    }
    if is_ltf:
        updates["min_sl_pct_ltf"] = rule.min_sl_pct
    else:
        updates["min_sl_pct_htf"] = rule.min_sl_pct
    return base_risk.model_copy(update=updates)


def _build_track2_strategy_config(base_strat: StrategyConfig, cfg: Track2Config) -> StrategyConfig:
    return base_strat.model_copy(update={"require_ema200_warmup": cfg.require_ema200_warmup})


def compute_track2_closed_trade_pnl(
    *,
    pos: PaperPositionRecord,
    direction: Direction,
    rem_raw_exit: float,
    is_maker_exit: bool,
    taker_fee_pct: float,
    maker_fee_pct: float,
    slippage_pct: float,
    funding_pnl_usd: float,
) -> tuple[float, float, float, float, float, float]:
    """Compute exact MWhalekiller closed-trade PnL breakdown with ``<= 1e-9`` identity guard.

    Mirrors ``src/backtest/simulator.py:_finalize_close()`` without slippage double-counting.

    Returns:
        ``(rem_exit_fill, gross_pnl_usd, slippage_usd, fees_usd, net_pnl_usd, r_multiple)``
    """
    rem_qty = (pos.qty - pos.tp1_qty) if pos.tp1_hit else pos.qty
    slip_rate = 0.0 if is_maker_exit else slippage_pct
    fee_rate = maker_fee_pct if is_maker_exit else taker_fee_pct

    rem_exit_fill = apply_adverse_slippage(rem_raw_exit, direction, False, slip_rate)
    rem_slippage = rem_qty * abs(rem_exit_fill - rem_raw_exit)
    rem_fee = rem_qty * rem_exit_fill * fee_rate

    gross_tp1 = (
        direction.sign * pos.tp1_qty * (pos.tp1_price - pos.entry_price)
        if (pos.tp1_hit and pos.tp1_price is not None)
        else 0.0
    )
    gross_rem = direction.sign * rem_qty * (rem_raw_exit - pos.entry_price)
    gross_pnl_usd = gross_tp1 + gross_rem

    slippage_usd = pos.entry_slippage_usd + rem_slippage
    fees_usd = pos.entry_fee_usd + pos.tp1_fee_usd + rem_fee
    net_pnl_usd = gross_pnl_usd - slippage_usd - fees_usd + funding_pnl_usd

    # Runtime accounting identity check against actual filled prices.
    filled_price_pnl = (
        direction.sign * pos.tp1_qty * (pos.tp1_price - pos.fill_price)
        if (pos.tp1_hit and pos.tp1_price is not None)
        else 0.0
    ) + direction.sign * rem_qty * (rem_exit_fill - pos.fill_price)
    alt_net_pnl = filled_price_pnl - fees_usd + funding_pnl_usd
    tol = max(_PNL_IDENTITY_TOL, 1e-11 * pos.notional_usd)
    if abs(net_pnl_usd - alt_net_pnl) > tol:
        raise RuntimeError(
            f"Track 2 PnL accounting identity violation on {pos.signal_id}: "
            f"net={net_pnl_usd:.12f} vs alt={alt_net_pnl:.12f} (tol={tol:.3e})"
        )

    r_multiple = (net_pnl_usd / pos.initial_risk_usd) if pos.initial_risk_usd > 0.0 else 0.0
    return rem_exit_fill, gross_pnl_usd, slippage_usd, fees_usd, net_pnl_usd, r_multiple


def _evaluate_htf_alignment(
    *,
    direction: Direction,
    signal_close_utc: datetime,
    required_htfs: Sequence[str],
    htf_feature_frames: Mapping[str, pd.DataFrame],
    require_non_choppy: bool,
) -> tuple[bool, str | None, dict[str, tuple[int | None, bool | None]]]:
    """Verify causal HTF ``band_state`` alignment strictly using ``close_time_utc <= signal_close``."""
    states: dict[str, tuple[int | None, bool | None]] = {}
    if not required_htfs:
        return True, None, states

    cutoff = pd.Timestamp(signal_close_utc)
    reasons: list[str] = []
    for htf in required_htfs:
        feat_df = htf_feature_frames.get(htf)
        if feat_df is None or feat_df.empty:
            states[htf] = (None, None)
            reasons.append(f"{htf}=missing")
            continue
        eligible = feat_df.loc[feat_df["close_time_utc"] <= cutoff]
        if eligible.empty:
            states[htf] = (None, None)
            reasons.append(f"{htf}=no_closed_bar")
            continue
        last_row = eligible.iloc[-1]
        raw_state = last_row.get("band_state")
        raw_chop = last_row.get("is_choppy")
        b_state = int(raw_state) if (raw_state is not None and not pd.isna(raw_state)) else None
        is_chop = bool(raw_chop) if (raw_chop is not None and not pd.isna(raw_chop)) else None
        states[htf] = (b_state, is_chop)

        if b_state is None:
            reasons.append(f"{htf}=nan")
        elif b_state != direction.sign:
            reasons.append(f"{htf}_band_state={b_state}!=expected({direction.sign})")
        elif require_non_choppy and is_chop:
            reasons.append(f"{htf}=choppy")

    if reasons:
        return False, "; ".join(reasons), states
    return True, None, states


async def _sync_symbol_timeframe_live(
    client: ExchangeClient,
    settings: Settings,
    symbol: str,
    timeframe: str,
    target_bars: int,
    as_of_utc: datetime,
    warnings: list[str],
) -> int:
    """Incrementally sync closed candles for one ``(symbol, timeframe)`` into Parquet."""
    existing = load_ohlcv(settings.data_dir, settings.exchange_id, symbol, timeframe)
    tf_ms = timeframe_to_ms(timeframe)
    now_ms = int(as_of_utc.timestamp() * 1000)

    if existing.empty:
        fetched = await client.fetch_ohlcv(
            symbol=symbol,
            timeframe=timeframe,
            since=None,
            limit=target_bars,
            now_utc=as_of_utc,
        )
    else:
        last_open_ms = int(existing["timestamp"].iloc[-1].timestamp() * 1000)
        since_ms = max(0, last_open_ms - 2 * tf_ms)
        missing_est = max(10, ((now_ms - since_ms) // tf_ms) + 5)
        fetched = await client.fetch_ohlcv(
            symbol=symbol,
            timeframe=timeframe,
            since=since_ms,
            limit=min(max(missing_est, 10), target_bars),
            now_utc=as_of_utc,
        )

    if fetched.empty:
        return 0

    prev_count = len(existing)
    _, report = upsert_ohlcv(
        fetched,
        data_dir=settings.data_dir,
        exchange_id=settings.exchange_id,
        symbol=symbol,
        timeframe=timeframe,
    )
    if not report.is_valid and report.gaps:
        warnings.append(
            f"{symbol} {timeframe}: {len(report.gaps)} candle gap(s) detected in Parquet."
        )
    return max(0, report.row_count - prev_count)


async def _sync_symbol_funding_live(
    client: ExchangeClient,
    settings: Settings,
    symbol: str,
    as_of_utc: datetime,
    warnings: list[str],
) -> int:
    """Incrementally sync perpetual funding rates (supports 1h/2h/4h/8h OKX intervals)."""
    existing = load_funding_rates(settings.data_dir, settings.exchange_id, symbol)
    if existing.empty:
        fetched = await client.fetch_funding_rates(
            symbol=symbol,
            since=None,
            limit=min(settings.exchange_options.funding_max_records, 1_500),
            now_utc=as_of_utc,
        )
    else:
        last_ms = int(existing["timestamp"].iloc[-1].timestamp() * 1000)
        since_ms = max(0, last_ms - 8 * 3_600 * 1_000)
        fetched = await client.fetch_funding_rates(
            symbol=symbol,
            since=since_ms,
            limit=500,
            now_utc=as_of_utc,
        )

    if fetched.empty:
        return 0

    prev_count = len(existing)
    _, new_total = upsert_funding_rates(
        fetched,
        data_dir=settings.data_dir,
        exchange_id=settings.exchange_id,
        symbol=symbol,
    )
    stored = load_funding_rates(settings.data_dir, settings.exchange_id, symbol)
    if not stored.empty:
        f_rep = validate_funding_dataframe(stored)
        if not f_rep.is_valid:
            warnings.append(f"{symbol} funding validation: {'; '.join(f_rep.errors[:2])}")
    return max(0, new_total - prev_count)


def _choose_management_tf(
    symbol_frames: Mapping[str, pd.DataFrame],
    position_tf: str,
) -> tuple[str, pd.DataFrame] | None:
    """Pick the smallest available closed-candle timeframe for chronological exit checks."""
    pos_ms = timeframe_to_ms(position_tf)
    non_empty = [
        (tf, df)
        for tf, df in symbol_frames.items()
        if not df.empty and timeframe_to_ms(tf) <= pos_ms
    ]
    if non_empty:
        non_empty.sort(key=lambda item: timeframe_to_ms(item[0]))
        return non_empty[0]
    fallback = symbol_frames.get(position_tf)
    if fallback is not None and not fallback.empty:
        return position_tf, fallback
    return None


def _compute_unrealized_pnl(
    open_positions: Mapping[str, PaperPositionRecord],
    frames_by_symbol: Mapping[str, Mapping[str, pd.DataFrame]],
) -> float:
    total = 0.0
    for sym, pos in open_positions.items():
        sym_frames = frames_by_symbol.get(sym, {})
        chosen = _choose_management_tf(sym_frames, pos.timeframe)
        if chosen is None:
            continue
        _, df = chosen
        if df.empty:
            continue
        mark_px = float(df["close"].iloc[-1])
        if not math.isfinite(mark_px) or mark_px <= 0.0:
            continue
        direction = Direction(pos.direction)
        rem_qty = (pos.qty - pos.tp1_qty) if pos.tp1_hit else pos.qty
        total += direction.sign * rem_qty * (mark_px - pos.fill_price) + pos.accrued_funding_usd
    return total


def _build_entry_tf_band_lookup(
    feat_df: pd.DataFrame | None,
) -> dict[int, tuple[float, float, float]]:
    if feat_df is None or feat_df.empty:
        return {}
    close_ns = feat_df["close_time_utc"].dt.as_unit("ns").to_numpy(dtype=np.int64, copy=False)
    closes = feat_df["close"].to_numpy(dtype=np.float64, copy=False)
    lowers = feat_df["band_lower"].to_numpy(dtype=np.float64, copy=False)
    uppers = feat_df["band_upper"].to_numpy(dtype=np.float64, copy=False)
    return {
        int(close_ns[i]): (float(closes[i]), float(lowers[i]), float(uppers[i]))
        for i in range(len(feat_df))
    }


def _evaluate_rule_latest_signal(
    *,
    symbol: str,
    rule: Track2TimeframeRule,
    entry_df: pd.DataFrame,
    symbol_frames: Mapping[str, pd.DataFrame],
    strat_cfg: StrategyConfig,
    risk_cfg: RiskConfig,
    allowed_setups: set[str],
    signal_overrides: Mapping[tuple[str, str], Sequence[TradeSignal]] | None,
) -> TradeSignal | None:
    if entry_df.empty:
        return None
    latest_close_dt = pd.Timestamp(entry_df["close_time_utc"].iloc[-1]).to_pydatetime()
    latest_close_ns = _dt_to_utc_ns(latest_close_dt)
    tf = rule.timeframe

    if signal_overrides is not None and (symbol, tf) in signal_overrides:
        raw_signals = list(signal_overrides[(symbol, tf)])
    else:
        tail_n = max(_EVAL_TAIL_MIN_BARS, 250)
        eval_entry_df = entry_df.iloc[-tail_n:].reset_index(drop=True) if len(entry_df) > tail_n else entry_df
        entry_ms = timeframe_to_ms(tf)
        htf_dfs: dict[str, pd.DataFrame] = {}
        for htf, hdf in symbol_frames.items():
            if not hdf.empty and timeframe_to_ms(htf) > entry_ms:
                htf_dfs[htf] = hdf
        engine = StrategyEngine(strategy_config=strat_cfg, risk_config=risk_cfg)
        raw_signals = engine.evaluate_closed_bars(
            symbol=symbol,
            entry_tf=tf,
            entry_df=eval_entry_df,
            htf_dfs=htf_dfs,
            include_potential=False,
            include_vetoed=False,
            include_invalidations=False,
        )

    matches = [
        sig
        for sig in raw_signals
        if sig.state is SignalState.CONFIRMED
        and sig.setup_type.value in allowed_setups
        and _dt_to_utc_ns(sig.timestamp_utc) == latest_close_ns
    ]
    if not matches:
        return None
    return matches[-1]


async def run_track2_cycle(
    settings: Settings,
    *,
    as_of_utc: datetime | None = None,
    dry_run: bool = True,
    offline: bool = False,
    db_path: str | Path | None = None,
    exchange_client: ExchangeClient | None = None,
    notifier: TelegramNotifier | None = None,
    signal_overrides: Mapping[tuple[str, str], Sequence[TradeSignal]] | None = None,
) -> Track2CycleResult:
    """Execute one deterministic, idempotent Track 2 (``mwhalekiller_scanner_v1``) paper cycle."""
    cfg = settings.track2
    as_of = _normalize_as_of_utc(as_of_utc)
    resolved_db_path = Path(db_path) if db_path is not None else settings.paper_trading.db_path
    ordered_rules = cfg.ordered_timeframe_rules()
    sync_tfs = cfg.all_sync_timeframes()
    sorted_symbols = sorted(cfg.symbols)
    allowed_setups = set(cfg.allowed_setup_types)
    strat_cfg = _build_track2_strategy_config(settings.strategy, cfg)

    warnings: list[str] = []
    bars_synced = 0
    funding_synced = 0

    frames_by_symbol: dict[str, dict[str, pd.DataFrame]] = {sym: {} for sym in sorted_symbols}
    feat_frames_by_symbol: dict[str, dict[str, pd.DataFrame]] = {sym: {} for sym in sorted_symbols}
    funding_schedules: dict[str, FundingSchedule] = {}
    funding_step_hours: dict[str, int] = {}

    owned_client: CCXTExchangeClient | None = None
    active_client: ExchangeClient | None = exchange_client
    try:
        if not offline:
            if active_client is None:
                owned_client = CCXTExchangeClient(
                    exchange_id=settings.exchange_id,
                    options=settings.exchange_options,
                )
                active_client = owned_client

            for sym in sorted_symbols:
                for tf in sync_tfs:
                    try:
                        bars_synced += await _sync_symbol_timeframe_live(
                            active_client,
                            settings,
                            sym,
                            tf,
                            target_bars=cfg.target_bars_for_timeframe(tf),
                            as_of_utc=as_of,
                            warnings=warnings,
                        )
                    except (
                        ccxt_async.BaseError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                        ValueError,
                    ) as exc:
                        msg = f"{sym} {tf} OHLCV sync failed: {exc}"
                        logger.warning("%s", msg)
                        warnings.append(msg)

                try:
                    funding_synced += await _sync_symbol_funding_live(
                        active_client,
                        settings,
                        sym,
                        as_of_utc=as_of,
                        warnings=warnings,
                    )
                except (
                    ccxt_async.BaseError,
                    OSError,
                    TimeoutError,
                    RuntimeError,
                    ValueError,
                ) as exc:
                    msg = f"{sym} funding sync failed: {exc}"
                    logger.warning("%s", msg)
                    warnings.append(msg)

        # Load and strictly filter all closed candles + funding <= as_of_utc.
        for sym in sorted_symbols:
            for tf in sync_tfs:
                raw_df = load_ohlcv(settings.data_dir, settings.exchange_id, sym, tf)
                closed_df = _slice_closed_ohlcv(raw_df, tf, as_of)
                if not closed_df.empty:
                    rep = validate_ohlcv_dataframe(closed_df, timeframe=tf)
                    if rep.non_closed_count > 0:
                        raise ValueError(
                            f"Closed-candle invariant violated for {sym} {tf}: "
                            f"{rep.non_closed_count} unclosed bar(s)."
                        )
                frames_by_symbol[sym][tf] = closed_df
                if not closed_df.empty and tf in {r.timeframe for r in ordered_rules}:
                    feat = compute_timeframe_features(closed_df, config=strat_cfg)
                    feat_frames_by_symbol[sym][tf] = ensure_close_time_utc(feat, tf)

            raw_fund = load_funding_rates(settings.data_dir, settings.exchange_id, sym)
            sliced_fund = _slice_funding(raw_fund, as_of)
            funding_schedules[sym] = FundingSchedule.from_dataframe(sliced_fund)
            funding_step_hours[sym] = infer_funding_interval_hours(sliced_fund, default_hours=8)

        # Evaluate candidate signals on the latest closed bar of each (rule, symbol)
        # BEFORE opening the SQLite write transaction.
        raw_candidates: list[
            tuple[str, Track2TimeframeRule, TradeSignal, datetime, float, MacroSRContext, bool, str | None, dict[str, tuple[int | None, bool | None]]]
        ] = []
        for rule in ordered_rules:
            tf = rule.timeframe
            rule_risk_cfg = _build_rule_risk_config(settings.risk, cfg, rule)
            for sym in sorted_symbols:
                entry_df = frames_by_symbol[sym].get(tf)
                if entry_df is None or entry_df.empty:
                    continue
                sig = _evaluate_rule_latest_signal(
                    symbol=sym,
                    rule=rule,
                    entry_df=entry_df,
                    symbol_frames=frames_by_symbol[sym],
                    strat_cfg=strat_cfg,
                    risk_cfg=rule_risk_cfg,
                    allowed_setups=allowed_setups,
                    signal_overrides=signal_overrides,
                )
                if sig is None:
                    continue

                sig_close_dt = pd.Timestamp(entry_df["close_time_utc"].iloc[-1]).to_pydatetime()
                sig_close_px = float(entry_df["close"].iloc[-1])

                htf_aligned, htf_reject, htf_states = _evaluate_htf_alignment(
                    direction=sig.direction,
                    signal_close_utc=sig_close_dt,
                    required_htfs=rule.require_htf_alignment,
                    htf_feature_frames=feat_frames_by_symbol[sym],
                    require_non_choppy=cfg.require_15m_htf_non_choppy,
                )

                macro_ctx = compute_macro_sr_context(
                    reference_price=sig_close_px,
                    as_of_time_utc=sig_close_dt,
                    df_1d=frames_by_symbol[sym].get("1d"),
                    df_1w=frames_by_symbol[sym].get("1w"),
                    pivot_left=cfg.macro_pivot_left,
                    pivot_right=cfg.macro_pivot_right,
                    atr_period=strat_cfg.atr_period,
                    tolerance_atr=cfg.macro_sr_cluster_atr_tolerance,
                    max_zone_breaches=cfg.macro_sr_max_zone_breaches,
                    max_age_bars=cfg.macro_sr_max_age_bars,
                    min_1d_bars=cfg.macro_min_1d_bars,
                    min_1w_bars=cfg.macro_min_1w_bars,
                )
                raw_candidates.append(
                    (
                        sym,
                        rule,
                        sig,
                        sig_close_dt,
                        sig_close_px,
                        macro_ctx,
                        htf_aligned,
                        htf_reject,
                        htf_states,
                    )
                )

        # Pre-fetch read-only scalar open[i + 1] for aligned candidates before acquiring DB lock.
        prepared_candidates: list[_PreparedCandidate] = []
        for (
            sym,
            rule,
            sig,
            sig_close_dt,
            sig_close_px,
            macro_ctx,
            htf_aligned,
            htf_reject,
            htf_states,
        ) in raw_candidates:
            raw_entry = sig_close_px
            fill_src = FILL_SOURCE_SIGNAL_CLOSE_FALLBACK
            if htf_aligned and not offline and active_client is not None:
                expected_open_ms = int(sig_close_dt.timestamp() * 1000)
                try:
                    open_px = await active_client.fetch_open_candle_open_price(
                        symbol=sym,
                        timeframe=rule.timeframe,
                        expected_open_ts_ms=expected_open_ms,
                    )
                    if open_px is not None and math.isfinite(open_px) and open_px > 0.0:
                        raw_entry = float(open_px)
                        fill_src = FILL_SOURCE_NEXT_BAR_OPEN
                except (
                    ccxt_async.BaseError,
                    OSError,
                    TimeoutError,
                    RuntimeError,
                    ValueError,
                ) as exc:
                    msg = f"{sym} {rule.timeframe} open[i+1] lookup failed (using fallback): {exc}"
                    logger.warning("%s", msg)
                    warnings.append(msg)

            prepared_candidates.append(
                _PreparedCandidate(
                    symbol=sym,
                    rule=rule,
                    signal=sig,
                    signal_bar_close_utc=sig_close_dt,
                    signal_close_price=sig_close_px,
                    macro_sr=macro_ctx,
                    htf_states=htf_states,
                    htf_aligned=htf_aligned,
                    htf_reject_reason=htf_reject,
                    raw_entry_price=raw_entry,
                    fill_source=fill_src,
                )
            )
    finally:
        if owned_client is not None:
            await owned_client.close()

    # Determine latest overall closed execution bar timestamp.
    all_exec_closes: list[datetime] = []
    symbols_evaluated = 0
    for sym in sorted_symbols:
        has_any = False
        for rule in ordered_rules:
            df = frames_by_symbol[sym].get(rule.timeframe)
            if df is not None and not df.empty:
                has_any = True
                all_exec_closes.append(pd.Timestamp(df["close_time_utc"].iloc[-1]).to_pydatetime())
        if has_any:
            symbols_evaluated += 1
    latest_overall_close = max(all_exec_closes) if all_exec_closes else None

    alerts_emitted: list[AlertEvent] = []
    positions_managed = 0
    tp1_partials = 0
    positions_closed = 0
    signals_detected = 0
    entries_opened = 0
    signals_skipped = 0
    skipped_concurrent = 0
    skipped_htf_misaligned = 0

    # Atomic SQLite state transition (Step 2).
    with StateDB(
        resolved_db_path,
        busy_timeout_ms=settings.paper_trading.busy_timeout_ms,
    ) as db:
        with db.transaction():
            portfolio_state = db.bootstrap_strategy(
                strategy_id=cfg.strategy_id,
                timeframe=PORTFOLIO_SCOPE_TIMEFRAME,
                initial_equity_usd=cfg.initial_equity_usd,
                timestamp_utc=latest_overall_close or as_of,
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
                p.symbol: p for p in db.list_open_positions(cfg.strategy_id)
            }

            # --------------------------------------------------------------
            # 2a. Manage ALL open positions chronologically FIRST
            # --------------------------------------------------------------
            mgmt_events: list[tuple[int, str, float, float, float, float]] = []
            entry_tf_band_maps: dict[str, dict[int, tuple[float, float, float]]] = {}
            for sym, pos in sorted(open_positions.items()):
                sym_frames = frames_by_symbol.get(sym, {})
                chosen = _choose_management_tf(sym_frames, pos.timeframe)
                if chosen is None:
                    continue
                _, mgmt_df = chosen
                last_mgmt_ns = _dt_to_utc_ns(pos.last_managed_bar_close_utc)
                close_ns_arr = (
                    mgmt_df["close_time_utc"].dt.as_unit("ns").to_numpy(dtype=np.int64, copy=False)
                )
                start_idx = int(np.searchsorted(close_ns_arr, last_mgmt_ns, side="right"))
                opens = mgmt_df["open"].to_numpy(dtype=np.float64, copy=False)
                highs = mgmt_df["high"].to_numpy(dtype=np.float64, copy=False)
                lows = mgmt_df["low"].to_numpy(dtype=np.float64, copy=False)
                closes = mgmt_df["close"].to_numpy(dtype=np.float64, copy=False)
                for idx in range(start_idx, len(mgmt_df)):
                    mgmt_events.append(
                        (
                            int(close_ns_arr[idx]),
                            sym,
                            float(opens[idx]),
                            float(highs[idx]),
                            float(lows[idx]),
                            float(closes[idx]),
                        )
                    )
                entry_tf_band_maps[sym] = _build_entry_tf_band_lookup(
                    feat_frames_by_symbol.get(sym, {}).get(pos.timeframe)
                )

            mgmt_events.sort(key=lambda item: (item[0], item[1]))
            managed_symbols_set: set[str] = set()

            for bar_close_ns, sym, o_px, h_px, l_px, c_px in mgmt_events:
                pos = open_positions.get(sym)
                if pos is None:
                    continue
                managed_symbols_set.add(sym)
                bar_close_dt = _ns_to_utc_dt(bar_close_ns)
                direction = Direction(pos.direction)
                pos_rule = cfg.rule_for_timeframe(pos.timeframe)
                is_silent = pos_rule.silent if pos_rule is not None else False
                f_sched = funding_schedules.get(sym, FundingSchedule.empty())
                f_step_h = funding_step_hours.get(sym, 8)
                entry_ns = _dt_to_utc_ns(pos.entry_time_utc)
                runner_notional = pos.notional_usd * (1.0 - cfg.tp1_partial_pct)

                exit_reason: str | None = None
                rem_raw_exit = c_px
                is_maker_exit = False

                if not pos.tp1_hit:
                    # 1. Hard SL strictly precedes TP1 (pessimistic intrabar order).
                    sl_hit = (direction is Direction.LONG and l_px <= pos.active_stop) or (
                        direction is Direction.SHORT and h_px >= pos.active_stop
                    )
                    if sl_hit:
                        exit_reason = "SL"
                        rem_raw_exit = (
                            min(o_px, pos.active_stop)
                            if direction is Direction.LONG
                            else max(o_px, pos.active_stop)
                        )
                        is_maker_exit = False
                    elif pos.tp1_price is not None and (
                        (direction is Direction.LONG and h_px >= pos.tp1_price)
                        or (direction is Direction.SHORT and l_px <= pos.tp1_price)
                    ):
                        # 2. TP1 partial close (50% maker, 0 slippage) + move SL -> BE.
                        tp1_qty = pos.qty * cfg.tp1_partial_pct
                        tp1_fee = tp1_qty * pos.tp1_price * cfg.maker_fee_pct
                        tp1_delta = (
                            direction.sign * tp1_qty * (pos.tp1_price - pos.fill_price)
                            - tp1_fee
                            - pos.entry_fee_usd * cfg.tp1_partial_pct
                        )
                        prev_stop = pos.active_stop
                        buf = cfg.breakeven_fee_buffer_pct
                        be_px = (
                            pos.fill_price * (1.0 + buf)
                            if direction is Direction.LONG
                            else pos.fill_price * (1.0 - buf)
                        )
                        pos.tp1_hit = True
                        pos.tp1_time_utc = bar_close_dt
                        pos.tp1_qty = tp1_qty
                        pos.tp1_fee_usd = tp1_fee
                        pos.tp1_realized_equity_delta = tp1_delta
                        pos.be_stop_price = be_px
                        pos.active_stop = be_px
                        pos.trailing_activated = True
                        pos.last_managed_bar_close_utc = bar_close_dt
                        pos.updated_at_utc = bar_close_dt

                        f_pnl, f_exp, f_match, f_miss = f_sched.accrue(
                            direction=direction,
                            entry_ns=entry_ns,
                            exit_ns=bar_close_ns,
                            entry_notional_usd=pos.notional_usd,
                            runner_notional_usd=runner_notional,
                            tp1_hit=True,
                            tp1_ns=bar_close_ns,
                            step_hours=f_step_h,
                        )
                        pos.accrued_funding_usd = f_pnl
                        pos.funding_events_expected = f_exp
                        pos.funding_events_matched = f_match
                        pos.funding_events_missing = f_miss

                        realized_equity += tp1_delta
                        peak_equity = max(peak_equity, realized_equity)
                        db.update_open_position(pos)
                        tp1_partials += 1

                        locked_r = (
                            tp1_delta / pos.initial_risk_usd if pos.initial_risk_usd > 0.0 else 0.0
                        )
                        alerts_emitted.append(
                            AlertEvent(
                                strategy_id=cfg.strategy_id,
                                event_type=AlertEventType.STOP_TRAILED,
                                timestamp_utc=bar_close_dt,
                                timeframe=pos.timeframe,
                                symbol=sym,
                                signal_id=pos.signal_id,
                                direction=pos.direction,
                                setup_type=pos.setup_type,
                                priority_rank=pos.priority_rank,
                                entry_price=pos.fill_price,
                                prev_stop=prev_stop,
                                active_stop=be_px,
                                exit_mode="TP1_50%_BE",
                                locked_r=locked_r,
                                tp1_price=pos.tp1_price,
                                tp2_price=pos.tp2_price,
                                realized_equity_usd=realized_equity,
                                disable_notification=is_silent,
                            )
                        )
                        # Strictly stop bar evaluation here; runner exits activate at bar k + 1.
                        continue
                else:
                    # Post-TP1 runner: BE_STOP -> TP2 -> entry_tf band invalidation.
                    be_px = pos.be_stop_price if pos.be_stop_price is not None else pos.active_stop
                    be_hit = (direction is Direction.LONG and l_px <= be_px) or (
                        direction is Direction.SHORT and h_px >= be_px
                    )
                    if be_hit:
                        exit_reason = "TP1_THEN_BE"
                        rem_raw_exit = (
                            min(o_px, be_px) if direction is Direction.LONG else max(o_px, be_px)
                        )
                        is_maker_exit = False
                    elif pos.tp2_price is not None and (
                        (direction is Direction.LONG and h_px >= pos.tp2_price)
                        or (direction is Direction.SHORT and l_px <= pos.tp2_price)
                    ):
                        exit_reason = "TP1_THEN_TP2"
                        rem_raw_exit = pos.tp2_price
                        is_maker_exit = True
                    elif cfg.runner_band_invalidation_exit:
                        band_info = entry_tf_band_maps.get(sym, {}).get(bar_close_ns)
                        if band_info is not None:
                            etf_c, b_lo, b_up = band_info
                            breached = (
                                direction is Direction.LONG and math.isfinite(b_lo) and etf_c < b_lo
                            ) or (
                                direction is Direction.SHORT
                                and math.isfinite(b_up)
                                and etf_c > b_up
                            )
                            if breached:
                                exit_reason = "TP1_THEN_BAND_EXIT"
                                rem_raw_exit = etf_c
                                is_maker_exit = False

                tp1_ns = _dt_to_utc_ns(pos.tp1_time_utc) if pos.tp1_time_utc is not None else None
                f_pnl, f_exp, f_match, f_miss = f_sched.accrue(
                    direction=direction,
                    entry_ns=entry_ns,
                    exit_ns=bar_close_ns,
                    entry_notional_usd=pos.notional_usd,
                    runner_notional_usd=runner_notional,
                    tp1_hit=pos.tp1_hit,
                    tp1_ns=tp1_ns,
                    step_hours=f_step_h,
                )

                if exit_reason is not None:
                    (
                        rem_exit_fill,
                        gross_pnl,
                        slippage_usd,
                        fees_usd,
                        net_pnl,
                        r_mult,
                    ) = compute_track2_closed_trade_pnl(
                        pos=pos,
                        direction=direction,
                        rem_raw_exit=rem_raw_exit,
                        is_maker_exit=is_maker_exit,
                        taker_fee_pct=cfg.taker_fee_pct,
                        maker_fee_pct=cfg.maker_fee_pct,
                        slippage_pct=cfg.slippage_pct,
                        funding_pnl_usd=f_pnl,
                    )
                    # Add only remaining portion so total equity delta == exact net_pnl.
                    realized_equity += net_pnl - pos.tp1_realized_equity_delta
                    peak_equity = max(peak_equity, realized_equity)
                    cumulative_r += r_mult
                    hold_hours = max(0.0, (bar_close_ns - entry_ns) / 3_600_000_000_000.0)

                    trade = PaperTradeRecord(
                        strategy_id=cfg.strategy_id,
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
                        raw_exit_price=rem_raw_exit,
                        exit_fill_price=rem_exit_fill,
                        equity_at_entry_usd=pos.equity_at_entry_usd,
                        effective_risk_pct=pos.effective_risk_pct,
                        initial_risk_usd=pos.initial_risk_usd,
                        notional_usd=pos.notional_usd,
                        qty=pos.qty,
                        effective_leverage=pos.effective_leverage,
                        leverage_capped=pos.leverage_capped,
                        exit_reason=exit_reason,
                        gross_pnl_usd=gross_pnl,
                        slippage_usd=slippage_usd,
                        fees_usd=fees_usd,
                        funding_pnl_usd=f_pnl,
                        net_pnl_usd=net_pnl,
                        r_multiple=r_mult,
                        equity_after_exit_usd=realized_equity,
                        funding_events_expected=f_exp,
                        funding_events_matched=f_match,
                        funding_events_missing=f_miss,
                        closed_at_utc=bar_close_dt,
                        setup_type=pos.setup_type,
                        priority_rank=pos.priority_rank,
                        tp1_price=pos.tp1_price,
                        tp2_price=pos.tp2_price,
                        tp1_hit=pos.tp1_hit,
                        tp1_time_utc=pos.tp1_time_utc,
                        user_decision=pos.user_decision,
                        user_decision_at_utc=pos.user_decision_at_utc,
                        telegram_message_id=pos.telegram_message_id,
                    )
                    db.close_position_to_trade(trade)
                    del open_positions[sym]
                    positions_closed += 1

                    dd_pct = (
                        max(0.0, (peak_equity - realized_equity) / peak_equity * 100.0)
                        if peak_equity > 0.0
                        else 0.0
                    )
                    open_risk_now = sum(p.initial_risk_usd for p in open_positions.values())
                    open_risk_pct_now = (
                        open_risk_now / realized_equity * 100.0 if realized_equity > 0.0 else 0.0
                    )
                    db.insert_equity_snapshot(
                        EquitySnapshotRecord(
                            strategy_id=cfg.strategy_id,
                            timestamp_utc=bar_close_dt,
                            event_type="EXIT",
                            realized_equity_usd=realized_equity,
                            unrealized_pnl_usd=0.0,
                            total_equity_usd=realized_equity,
                            peak_realized_equity_usd=peak_equity,
                            drawdown_pct=dd_pct,
                            cumulative_r=cumulative_r,
                            open_positions_count=len(open_positions),
                            open_risk_usd=open_risk_now,
                            open_risk_pct=open_risk_pct_now,
                            symbol=sym,
                            signal_id=pos.signal_id,
                            created_at_utc=as_of,
                        )
                    )
                    alerts_emitted.append(
                        AlertEvent(
                            strategy_id=cfg.strategy_id,
                            event_type=AlertEventType.POSITION_CLOSED,
                            timestamp_utc=bar_close_dt,
                            timeframe=pos.timeframe,
                            symbol=sym,
                            signal_id=pos.signal_id,
                            direction=pos.direction,
                            setup_type=pos.setup_type,
                            priority_rank=pos.priority_rank,
                            entry_price=pos.entry_price,
                            fill_price=pos.fill_price,
                            exit_price=rem_raw_exit,
                            exit_fill_price=rem_exit_fill,
                            exit_reason=exit_reason,
                            hold_hours=hold_hours,
                            gross_pnl_usd=gross_pnl,
                            slippage_usd=slippage_usd,
                            fees_usd=fees_usd,
                            funding_pnl_usd=f_pnl,
                            net_pnl_usd=net_pnl,
                            r_multiple=r_mult,
                            realized_equity_usd=realized_equity,
                            drawdown_pct=dd_pct,
                            cumulative_r=cumulative_r,
                            open_positions_count=len(open_positions),
                            open_risk_usd=open_risk_now,
                            open_risk_pct=open_risk_pct_now,
                            disable_notification=is_silent,
                        )
                    )
                else:
                    pos.accrued_funding_usd = f_pnl
                    pos.funding_events_expected = f_exp
                    pos.funding_events_matched = f_match
                    pos.funding_events_missing = f_miss
                    pos.last_managed_bar_close_utc = bar_close_dt
                    pos.updated_at_utc = bar_close_dt
                    db.update_open_position(pos)

            positions_managed = len(managed_symbols_set)

            # --------------------------------------------------------------
            # 2b. Scan new signals in strict priority order: 4h -> 1h -> 15m
            # --------------------------------------------------------------
            # prepared_candidates is already ordered by (rule.priority, symbol).
            prepared_candidates.sort(key=lambda c: (c.rule.priority, c.symbol))
            for cand in prepared_candidates:
                sym = cand.symbol
                rule = cand.rule
                tf = rule.timeframe
                sig = cand.signal
                sig_close_dt = cand.signal_bar_close_utc

                tf_state = db.get_runner_state(cfg.strategy_id, sym, tf)
                if (
                    tf_state is not None
                    and tf_state.last_processed_close_time_utc is not None
                    and sig_close_dt <= tf_state.last_processed_close_time_utc
                ):
                    continue
                if db.signal_exists(cfg.strategy_id, sym, tf, sig_close_dt):
                    continue

                signals_detected += 1
                meta: dict[str, Any] = {
                    **sig.metadata,
                    "setup_type": sig.setup_type.value,
                    "tier": sig.tier.value,
                    "priority_rank": rule.priority,
                    "tp1_price": round(sig.tp1_price, 6),
                    "tp2_price": round(sig.tp2_price, 6),
                    "net_rr_tp1": round(sig.net_rr_tp1, 4),
                    "net_rr_tp2": round(sig.net_rr_tp2, 4),
                    "htf_confluence_score": round(sig.htf_confluence_score, 2),
                    "wide_band_caution": bool(sig.wide_band_caution),
                    "silent_notification": bool(rule.silent),
                    "htf_alignment_states": {
                        htf: {"band_state": st[0], "is_choppy": st[1]}
                        for htf, st in cand.htf_states.items()
                    },
                    "macro_sr": cand.macro_sr.to_metadata_dict(),
                }
                atr_val = sig.metadata.get("atr_14")
                atr_float = float(atr_val) if atr_val is not None else None

                # Gate 1: Concurrency check (4h > 1h > 15m and existing open positions)
                existing_pos = open_positions.get(sym)
                if existing_pos is not None:
                    meta["skip_reason"] = (
                        f"open {existing_pos.timeframe} position ({existing_pos.signal_id})"
                    )
                    db.insert_signal(
                        SignalRecord(
                            strategy_id=cfg.strategy_id,
                            signal_id=sig.signal_id,
                            symbol=sym,
                            timeframe=tf,
                            signal_bar_close_time_utc=sig_close_dt,
                            direction=sig.direction.value,
                            close_price=cand.signal_close_price,
                            atr_14=atr_float,
                            initial_sl=sig.sl_price,
                            outcome=OUTCOME_SKIPPED_CONCURRENT,
                            fill_source=None,
                            metadata_json=json.dumps(meta, sort_keys=True),
                            created_at_utc=as_of,
                            setup_type=sig.setup_type.value,
                            priority_rank=rule.priority,
                            user_decision=USER_DECISION_UNREVIEWED,
                        ),
                        ignore_duplicate=True,
                    )
                    signals_skipped += 1
                    skipped_concurrent += 1
                    continue

                # Gate 2: Mandatory causal HTF alignment (e.g. 15m requires 1h + 4h bias)
                if not cand.htf_aligned:
                    meta["skip_reason"] = cand.htf_reject_reason or "htf_misaligned"
                    db.insert_signal(
                        SignalRecord(
                            strategy_id=cfg.strategy_id,
                            signal_id=sig.signal_id,
                            symbol=sym,
                            timeframe=tf,
                            signal_bar_close_time_utc=sig_close_dt,
                            direction=sig.direction.value,
                            close_price=cand.signal_close_price,
                            atr_14=atr_float,
                            initial_sl=sig.sl_price,
                            outcome=OUTCOME_SKIPPED_HTF_MISALIGNED,
                            fill_source=None,
                            metadata_json=json.dumps(meta, sort_keys=True),
                            created_at_utc=as_of,
                            setup_type=sig.setup_type.value,
                            priority_rank=rule.priority,
                            user_decision=USER_DECISION_UNREVIEWED,
                        ),
                        ignore_duplicate=True,
                    )
                    signals_skipped += 1
                    skipped_htf_misaligned += 1
                    continue

                # Gate 3: Equity, open[i+1] gap guards, and min_sl_pct floor
                raw_entry = cand.raw_entry_price
                skip_outcome: str | None = None
                if realized_equity <= 0.0:
                    skip_outcome = OUTCOME_SKIPPED_ZERO_EQUITY
                elif (sig.direction is Direction.LONG and raw_entry <= sig.sl_price) or (
                    sig.direction is Direction.SHORT and raw_entry >= sig.sl_price
                ):
                    skip_outcome = OUTCOME_SKIPPED_GAP_PAST_SL
                elif (sig.direction is Direction.LONG and raw_entry >= sig.tp1_price) or (
                    sig.direction is Direction.SHORT and raw_entry <= sig.tp1_price
                ):
                    skip_outcome = OUTCOME_SKIPPED_GAP_PAST_TP1
                elif abs(raw_entry - sig.sl_price) / raw_entry < rule.min_sl_pct:
                    skip_outcome = OUTCOME_SKIPPED_MIN_SL_FLOOR
                    meta["entry_sl_dist_pct"] = round(
                        abs(raw_entry - sig.sl_price) / raw_entry, 6
                    )

                if skip_outcome is not None:
                    meta["raw_entry_price"] = raw_entry
                    db.insert_signal(
                        SignalRecord(
                            strategy_id=cfg.strategy_id,
                            signal_id=sig.signal_id,
                            symbol=sym,
                            timeframe=tf,
                            signal_bar_close_time_utc=sig_close_dt,
                            direction=sig.direction.value,
                            close_price=cand.signal_close_price,
                            atr_14=atr_float,
                            initial_sl=sig.sl_price,
                            outcome=skip_outcome,
                            fill_source=cand.fill_source,
                            metadata_json=json.dumps(meta, sort_keys=True),
                            created_at_utc=as_of,
                            setup_type=sig.setup_type.value,
                            priority_rank=rule.priority,
                            user_decision=USER_DECISION_UNREVIEWED,
                        ),
                        ignore_duplicate=True,
                    )
                    signals_skipped += 1
                    continue

                # Deterministic sizing using TF-specific risk_per_trade_pct & realized equity
                rule_risk_cfg = _build_rule_risk_config(settings.risk, cfg, rule)
                eff_risk_pct = compute_effective_risk_pct(
                    sig.tier, sig.wide_band_caution, rule_risk_cfg
                )
                init_risk, notional, qty, eff_lev, lev_cap = compute_position_sizing(
                    current_equity=realized_equity,
                    raw_entry=raw_entry,
                    sl_price=sig.sl_price,
                    effective_risk_pct=eff_risk_pct,
                    risk_config=rule_risk_cfg,
                )
                fill_px = apply_adverse_slippage(raw_entry, sig.direction, True, cfg.slippage_pct)
                entry_slip = qty * abs(fill_px - raw_entry)
                entry_fee = qty * fill_px * cfg.taker_fee_pct

                inserted = db.insert_signal(
                    SignalRecord(
                        strategy_id=cfg.strategy_id,
                        signal_id=sig.signal_id,
                        symbol=sym,
                        timeframe=tf,
                        signal_bar_close_time_utc=sig_close_dt,
                        direction=sig.direction.value,
                        close_price=cand.signal_close_price,
                        atr_14=atr_float,
                        initial_sl=sig.sl_price,
                        outcome=OUTCOME_FILLED,
                        fill_source=cand.fill_source,
                        metadata_json=json.dumps(meta, sort_keys=True),
                        created_at_utc=as_of,
                        setup_type=sig.setup_type.value,
                        priority_rank=rule.priority,
                        user_decision=USER_DECISION_UNREVIEWED,
                    ),
                    ignore_duplicate=True,
                )
                if not inserted:
                    continue

                new_pos = PaperPositionRecord(
                    strategy_id=cfg.strategy_id,
                    signal_id=sig.signal_id,
                    symbol=sym,
                    timeframe=tf,
                    direction=sig.direction.value,
                    exit_mode=TRACK2_EXIT_MODE,
                    entry_lookback=0,
                    atr_sl_mult=0.0,
                    macro_ema_period=200,
                    signal_bar_close_time_utc=sig_close_dt,
                    entry_time_utc=sig_close_dt,
                    signal_close_price=cand.signal_close_price,
                    entry_price=raw_entry,
                    fill_price=fill_px,
                    fill_source=cand.fill_source,
                    initial_sl=sig.sl_price,
                    active_stop=sig.sl_price,
                    trailing_activated=False,
                    highest_high=None,
                    lowest_low=None,
                    equity_at_entry_usd=realized_equity,
                    effective_risk_pct=eff_risk_pct,
                    initial_risk_usd=init_risk,
                    notional_usd=notional,
                    qty=qty,
                    effective_leverage=eff_lev,
                    leverage_capped=lev_cap,
                    entry_fee_usd=entry_fee,
                    entry_slippage_usd=entry_slip,
                    last_managed_bar_close_utc=sig_close_dt,
                    opened_at_utc=as_of,
                    updated_at_utc=as_of,
                    setup_type=sig.setup_type.value,
                    priority_rank=rule.priority,
                    tp1_price=sig.tp1_price,
                    tp2_price=sig.tp2_price,
                    tp1_hit=False,
                    user_decision=USER_DECISION_UNREVIEWED,
                )
                db.insert_open_position(new_pos)
                open_positions[sym] = new_pos
                entries_opened += 1

                open_risk_now = sum(p.initial_risk_usd for p in open_positions.values())
                open_risk_pct_now = (
                    open_risk_now / realized_equity * 100.0 if realized_equity > 0.0 else 0.0
                )
                markup = (
                    build_review_reply_markup(sig.signal_id)
                    if cfg.enable_inline_review_buttons
                    else None
                )
                alerts_emitted.append(
                    AlertEvent(
                        strategy_id=cfg.strategy_id,
                        event_type=AlertEventType.ENTRY_CONFIRMED,
                        timestamp_utc=sig_close_dt,
                        timeframe=tf,
                        symbol=sym,
                        signal_id=sig.signal_id,
                        direction=sig.direction.value,
                        setup_type=sig.setup_type.value,
                        priority_rank=rule.priority,
                        entry_price=raw_entry,
                        fill_price=fill_px,
                        fill_source=cand.fill_source,
                        initial_sl=sig.sl_price,
                        tp1_price=sig.tp1_price,
                        tp2_price=sig.tp2_price,
                        net_rr_tp1=sig.net_rr_tp1,
                        net_rr_tp2=sig.net_rr_tp2,
                        htf_confluence_score=sig.htf_confluence_score,
                        macro_sr_summary=cand.macro_sr.format_compact(),
                        risk_usd=init_risk,
                        risk_pct=eff_risk_pct,
                        notional_usd=notional,
                        qty=qty,
                        effective_leverage=eff_lev,
                        leverage_capped=lev_cap,
                        realized_equity_usd=realized_equity,
                        open_positions_count=len(open_positions),
                        open_risk_usd=open_risk_now,
                        open_risk_pct=open_risk_pct_now,
                        disable_notification=rule.silent,
                        reply_markup=markup,
                    )
                )

            # --------------------------------------------------------------
            # 2c. Advance cursors, log CYCLE snapshot & max 1x/day heartbeat
            # --------------------------------------------------------------
            advanced_any_bar = False
            for sym in sorted_symbols:
                for rule in ordered_rules:
                    df = frames_by_symbol[sym].get(rule.timeframe)
                    if df is None or df.empty:
                        continue
                    tf_latest = pd.Timestamp(df["close_time_utc"].iloc[-1]).to_pydatetime()
                    prev_st = db.get_runner_state(cfg.strategy_id, sym, rule.timeframe)
                    if (
                        prev_st is None
                        or prev_st.last_processed_close_time_utc is None
                        or tf_latest > prev_st.last_processed_close_time_utc
                    ):
                        advanced_any_bar = True
                        db.upsert_runner_state(
                            RunnerStateRecord(
                                strategy_id=cfg.strategy_id,
                                symbol=sym,
                                timeframe=rule.timeframe,
                                last_processed_close_time_utc=tf_latest,
                                last_run_at_utc=as_of,
                            )
                        )

            unrealized_pnl = _compute_unrealized_pnl(open_positions, frames_by_symbol)
            open_risk_usd = sum(p.initial_risk_usd for p in open_positions.values())
            open_risk_pct = (
                open_risk_usd / realized_equity * 100.0 if realized_equity > 0.0 else 0.0
            )
            dd_pct = (
                max(0.0, (peak_equity - realized_equity) / peak_equity * 100.0)
                if peak_equity > 0.0
                else 0.0
            )

            portfolio_cursor = latest_overall_close or prev_portfolio_close
            if (
                prev_portfolio_close is not None
                and portfolio_cursor is not None
                and portfolio_cursor < prev_portfolio_close
            ):
                portfolio_cursor = prev_portfolio_close

            db.upsert_runner_state(
                RunnerStateRecord(
                    strategy_id=cfg.strategy_id,
                    symbol=PORTFOLIO_SCOPE_SYMBOL,
                    timeframe=PORTFOLIO_SCOPE_TIMEFRAME,
                    last_processed_close_time_utc=portfolio_cursor,
                    realized_equity_usd=realized_equity,
                    peak_realized_equity_usd=peak_equity,
                    cumulative_r=cumulative_r,
                    last_run_at_utc=as_of,
                )
            )

            if advanced_any_bar and latest_overall_close is not None:
                db.insert_equity_snapshot(
                    EquitySnapshotRecord(
                        strategy_id=cfg.strategy_id,
                        timestamp_utc=latest_overall_close,
                        event_type="CYCLE",
                        realized_equity_usd=realized_equity,
                        unrealized_pnl_usd=unrealized_pnl,
                        total_equity_usd=realized_equity + unrealized_pnl,
                        peak_realized_equity_usd=peak_equity,
                        drawdown_pct=dd_pct,
                        cumulative_r=cumulative_r,
                        open_positions_count=len(open_positions),
                        open_risk_usd=open_risk_usd,
                        open_risk_pct=open_risk_pct,
                        created_at_utc=as_of,
                    )
                )

                day_str = latest_overall_close.astimezone(UTC).strftime("%Y-%m-%d")
                last_hb_day = db.get_kv(TRACK2_HEARTBEAT_DATE_KEY)
                if (
                    cfg.send_daily_heartbeat
                    and latest_overall_close.astimezone(UTC).hour >= cfg.heartbeat_utc_hour
                    and last_hb_day != day_str
                ):
                    db.set_kv(TRACK2_HEARTBEAT_DATE_KEY, day_str, updated_at_utc=as_of)
                    alerts_emitted.append(
                        AlertEvent(
                            strategy_id=cfg.strategy_id,
                            event_type=AlertEventType.DAILY_HEARTBEAT,
                            timestamp_utc=latest_overall_close,
                            timeframe="4h/1h/15m",
                            initial_equity_usd=cfg.initial_equity_usd,
                            realized_equity_usd=realized_equity,
                            unrealized_pnl_usd=unrealized_pnl,
                            drawdown_pct=dd_pct,
                            cumulative_r=cumulative_r,
                            open_positions_count=len(open_positions),
                            open_positions_summary=[
                                (s, p.direction) for s, p in sorted(open_positions.items())
                            ],
                            open_risk_usd=open_risk_usd,
                            open_risk_pct=open_risk_pct,
                            cycle_closed_count=positions_closed,
                            cycle_trailed_count=tp1_partials,
                            cycle_opened_count=entries_opened,
                            cycle_skipped_count=signals_skipped,
                            warnings=list(warnings),
                        )
                    )

        # Step 3: Dispatch Telegram alerts STRICTLY AFTER atomic SQLite commit.
        active_notifier = notifier or TelegramNotifier(config=settings.telegram)
        dispatch_results = active_notifier.send_events(alerts_emitted, dry_run=dry_run)

        for ev, res in zip(alerts_emitted, dispatch_results, strict=True):
            if (
                ev.event_type is AlertEventType.ENTRY_CONFIRMED
                and ev.signal_id is not None
                and res.sent
                and res.message_id is not None
            ):
                db.set_signal_telegram_message_id(cfg.strategy_id, ev.signal_id, res.message_id)

    alerts_sent = sum(1 for r in dispatch_results if r.sent)
    alerts_failed = sum(1 for r in dispatch_results if r.error is not None)

    return Track2CycleResult(
        strategy_id=cfg.strategy_id,
        as_of_utc=as_of,
        latest_bar_close_utc=latest_overall_close,
        dry_run=dry_run,
        offline=offline,
        bars_synced=bars_synced,
        funding_synced=funding_synced,
        symbols_evaluated=symbols_evaluated,
        positions_managed=positions_managed,
        tp1_partials=tp1_partials,
        positions_closed=positions_closed,
        signals_detected=signals_detected,
        entries_opened=entries_opened,
        signals_skipped=signals_skipped,
        skipped_concurrent=skipped_concurrent,
        skipped_htf_misaligned=skipped_htf_misaligned,
        realized_equity_usd=realized_equity,
        unrealized_pnl_usd=unrealized_pnl,
        open_positions_count=len(open_positions),
        open_risk_usd=open_risk_usd,
        open_risk_pct=open_risk_pct,
        alerts_emitted=alerts_emitted,
        dispatch_results=dispatch_results,
        alerts_sent=alerts_sent,
        alerts_failed=alerts_failed,
        warnings=warnings,
    )


def sync_telegram_review_tags(
    db: StateDB,
    notifier: TelegramNotifier,
    *,
    strategy_id: str = "mwhalekiller_scanner_v1",
    limit: int = 50,
    answer_callbacks: bool = True,
) -> TagSyncResult:
    """Poll pending Telegram ``TAKEN`` / ``SKIPPED`` button clicks into SQLite idempotently.

    Strictly non-blocking (``timeout=0``) and fail-safe: never raises on network failure
    and never gates auto-paper position opening or closing.
    """
    prev_offset = db.get_telegram_update_offset()
    poll = notifier.poll_callback_updates(
        offset=prev_offset,
        limit=limit,
        answer_callbacks=answer_callbacks,
    )
    if poll.error is not None:
        return TagSyncResult(
            previous_offset=prev_offset,
            next_offset=prev_offset,
            error=poll.error,
        )

    applied = 0
    unmatched = 0
    with db.transaction():
        for cb in poll.decisions:
            updated = db.set_signal_user_decision(
                strategy_id=strategy_id,
                signal_id=cb.signal_id,
                decision=cb.decision,
                decided_at_utc=cb.received_at_utc,
            )
            if updated:
                applied += 1
            else:
                unmatched += 1
        if poll.next_offset is not None and (prev_offset is None or poll.next_offset > prev_offset):
            db.set_telegram_update_offset(poll.next_offset)

    return TagSyncResult(
        updates_fetched=poll.updates_fetched,
        callbacks_applied=applied,
        callbacks_ignored=poll.ignored_count,
        callbacks_unmatched=unmatched,
        previous_offset=prev_offset,
        next_offset=poll.next_offset if poll.next_offset is not None else prev_offset,
    )


def _fmt_pf(pf: float | None) -> str:
    if pf is None:
        return "inf"
    return f"{pf:.2f}"


def format_track2_status(
    db: StateDB,
    cfg: Track2Config,
    *,
    recent_trades_limit: int = 10,
) -> str:
    """Format a compact CLI ``--status`` report with All vs TAKEN vs SKIPPED breakdown."""
    summary = db.get_portfolio_summary(
        strategy_id=cfg.strategy_id,
        timeframe=PORTFOLIO_SCOPE_TIMEFRAME,
        initial_equity_fallback=cfg.initial_equity_usd,
        recent_trades_limit=recent_trades_limit,
    )
    breakdown = db.get_review_breakdown(cfg.strategy_id)

    eq = float(summary["realized_equity_usd"])
    ret_pct = (eq - cfg.initial_equity_usd) / cfg.initial_equity_usd * 100.0
    last_bar = summary["last_processed_close_time_utc"]
    last_bar_str = last_bar.strftime("%Y-%m-%d %H:%M UTC") if last_bar is not None else "none"
    rules_str = " > ".join(
        f"{r.timeframe}({r.risk_per_trade_pct * 100:.2f}%{' silent' if r.silent else ''})"
        for r in cfg.ordered_timeframe_rules()
    )

    lines = [
        f"=== Track 2 Paper Portfolio ({cfg.strategy_id}) ===",
        f"Priority: {rules_str} | Watchlist: {', '.join(s.split(':')[0] for s in cfg.symbols)}",
        f"Last Bar: {last_bar_str} | Signals Logged: {summary['signals_logged_count']}",
        (
            f"Equity  : ${eq:,.2f} ({ret_pct:+.2f}%) | "
            f"Peak: ${summary['peak_realized_equity_usd']:,.2f} | "
            f"DD: {summary['drawdown_pct']:.2f}% | CumR: {summary['cumulative_r']:+.2f}R"
        ),
        (
            f"Costs   : Fees ${summary['total_fees_usd']:,.2f} | "
            f"Slip ${summary['total_slippage_usd']:,.2f} | "
            f"Funding ${summary['total_funding_usd']:+,.2f}"
        ),
        "",
        "Performance Breakdown (All Auto-Paper vs Human Review Tags):",
        "  Bucket          | Filled | Open | Closed |  Win% |    PF |      Net PnL |    AvgR |  TotalR",
        "  ----------------+--------+------+--------+-------+-------+--------------+---------+--------",
    ]
    labels = (
        ("ALL", "All Auto-Paper"),
        ("TAKEN", "TAKEN-only"),
        ("SKIPPED", "SKIPPED-only"),
        ("UNREVIEWED", "UNREVIEWED"),
    )
    for key, label in labels:
        b = breakdown[key]
        lines.append(
            f"  {label:<15} | {b['signals_count']:>6} | {b['open_count']:>4} | "
            f"{b['closed_count']:>6} | {b['win_rate'] * 100:>4.1f}% | "
            f"{_fmt_pf(b['profit_factor']):>5} | ${b['net_pnl_usd']:>+11,.2f} | "
            f"{b['avg_r']:>+6.2f}R | {b['total_r']:>+6.2f}R"
        )

    open_positions: list[PaperPositionRecord] = summary["open_positions"]
    lines.append("")
    lines.append(
        f"Open Positions ({len(open_positions)} | Heat {summary['open_risk_pct']:.2f}% | "
        f"Notional ${summary['open_notional_usd']:,.2f}):"
    )
    if not open_positions:
        lines.append("  (none)")
    else:
        for p in open_positions:
            tp1_tag = " [TP1 HIT->BE]" if p.tp1_hit else ""
            lines.append(
                f"  - {p.symbol.split(':')[0]} ({p.timeframe}) {p.direction} "
                f"[{p.setup_type or 'n/a'} | {p.user_decision}] | "
                f"fill={format_price(p.fill_price)} stop={format_price(p.active_stop)} "
                f"tp1={format_price(p.tp1_price)} tp2={format_price(p.tp2_price)} | "
                f"risk=${p.initial_risk_usd:,.2f}{tp1_tag}"
            )

    recent_trades: list[PaperTradeRecord] = summary["recent_trades"]
    if recent_trades_limit > 0:
        lines.append("")
        lines.append(f"Recent Closed Trades (last {min(len(recent_trades), recent_trades_limit)}):")
        if not recent_trades:
            lines.append("  (none)")
        else:
            for t in recent_trades:
                exit_str = t.exit_time_utc.strftime("%Y-%m-%d %H:%M")
                lines.append(
                    f"  - {exit_str} | {t.symbol.split(':')[0]} ({t.timeframe}) {t.direction} "
                    f"[{t.setup_type or 'n/a'} | {t.user_decision}] | {t.exit_reason} | "
                    f"${t.net_pnl_usd:+,.2f} ({t.r_multiple:+.2f}R)"
                )

    return "\n".join(lines)

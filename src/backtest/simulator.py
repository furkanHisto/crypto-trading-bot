"""Deterministic event-driven Phase 3 backtest simulator (Variant A & Variant B).

Reuses the exact Phase 2 ``StrategyEngine`` and ``compute_timeframe_features()`` code paths
for strict code parity (SPEC.md Section 1.3).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

import numpy as np
import pandas as pd

from src.backtest.schemas import (
    EquityPoint,
    ExecutionVariant,
    ExitReason,
    OrderOutcome,
    SignalOrderRecord,
    SimulatedTrade,
    SimulationResult,
)
from src.config import BacktestConfig, RiskConfig, StrategyConfig, timeframe_to_timedelta
from src.strategy.engine import StrategyEngine
from src.strategy.schemas import Direction, SignalState, TradeSignal
from src.structure.features import compute_timeframe_features
from src.structure.mtf import ensure_close_time_utc

_FUNDING_STEP_NS = 8 * 3_600 * 1_000_000_000
_PNL_IDENTITY_TOL = 1e-9


def _series_to_utc_ns(series: pd.Series) -> np.ndarray:
    """Convert a datetime Series to UTC int64 nanoseconds safely across pandas 3 units."""
    if isinstance(series.dtype, pd.DatetimeTZDtype):
        utc_s = series.dt.tz_convert("UTC") if str(series.dt.tz) != "UTC" else series
    else:
        utc_s = pd.to_datetime(series, utc=True)
    return utc_s.dt.as_unit("ns").to_numpy(dtype=np.int64, copy=False)


def _dt_to_utc_ns(dt: datetime) -> int:
    ts = pd.Timestamp(dt)
    if ts.tzinfo is None:
        raise ValueError("Timestamp must be timezone-aware (UTC).")
    return int(ts.tz_convert("UTC").as_unit("ns").value)


def _ns_to_utc_dt(ns: int) -> datetime:
    return pd.Timestamp(ns, unit="ns", tz="UTC").to_pydatetime()


@dataclass
class FundingSchedule:
    """Sorted UTC nanosecond funding-rate lookup for a single perpetual symbol."""

    timestamps_ns: np.ndarray
    rates: np.ndarray

    @classmethod
    def empty(cls) -> FundingSchedule:
        return cls(
            timestamps_ns=np.empty(0, dtype=np.int64),
            rates=np.empty(0, dtype=np.float64),
        )

    @classmethod
    def from_dataframe(cls, df: pd.DataFrame | None) -> FundingSchedule:
        if df is None or df.empty:
            return cls.empty()
        ts_ns = _series_to_utc_ns(df["timestamp"])
        rates = df["funding_rate"].to_numpy(dtype=np.float64, copy=True)
        order = np.argsort(ts_ns, kind="mergesort")
        ts_sorted = ts_ns[order]
        rates_sorted = rates[order]
        # Keep last record on duplicate timestamps (matches storage.py contract).
        if len(ts_sorted) >= 2:
            keep = np.ones(len(ts_sorted), dtype=bool)
            keep[:-1] = ts_sorted[:-1] != ts_sorted[1:]
            ts_sorted = ts_sorted[keep]
            rates_sorted = rates_sorted[keep]
        return cls(timestamps_ns=ts_sorted, rates=rates_sorted)

    def accrue(
        self,
        *,
        direction: Direction,
        entry_ns: int,
        exit_ns: int,
        entry_notional_usd: float,
        runner_notional_usd: float,
        tp1_hit: bool,
        tp1_ns: int | None,
        step_hours: int = 8,
    ) -> tuple[float, int, int, int]:
        """Compute exact net funding PnL over ``(entry_ns, exit_ns]``.

        Returns:
            ``(funding_pnl_usd, expected_events, matched_events, missing_events)``
            where ``funding_pnl_usd`` is signed (``+`` received, ``-`` paid):
              - LONG pays positive rates (``-notional * rate``)
              - SHORT receives positive rates (``+notional * rate``)
              - Uses ``100%`` notional for ``t_f <= tp1_ns`` (or no TP1) and ``50%``
                (``runner_notional_usd``) for ``t_f > tp1_ns``.
        """
        if step_hours < 1:
            raise ValueError(f"step_hours must be >= 1, got {step_hours}.")
        if exit_ns <= entry_ns or entry_notional_usd <= 0.0:
            return 0.0, 0, 0, 0

        step_ns = (
            _FUNDING_STEP_NS
            if step_hours == 8
            else int(step_hours) * 3_600 * 1_000_000_000
        )
        first_exp = ((entry_ns // step_ns) + 1) * step_ns
        last_exp = (exit_ns // step_ns) * step_ns
        expected = (
            int((last_exp - first_exp) // step_ns) + 1
            if first_exp <= last_exp
            else 0
        )

        if len(self.timestamps_ns) == 0:
            return 0.0, expected, 0, expected

        lo = int(np.searchsorted(self.timestamps_ns, entry_ns, side="right"))
        hi = int(np.searchsorted(self.timestamps_ns, exit_ns, side="right"))
        matched = hi - lo

        funding_pnl = 0.0
        sign = -direction.sign  # LONG: -1 (pays +rate), SHORT: +1 (receives +rate)
        for idx in range(lo, hi):
            t_ns = int(self.timestamps_ns[idx])
            rate = float(self.rates[idx])
            if not np.isfinite(rate):
                continue
            active_notional = (
                runner_notional_usd
                if (tp1_hit and tp1_ns is not None and t_ns > tp1_ns)
                else entry_notional_usd
            )
            funding_pnl += sign * active_notional * rate

        expected_adj = max(expected, matched)
        missing = max(0, expected_adj - matched)
        return funding_pnl, expected_adj, matched, missing


@dataclass
class StreamInput:
    """Prepared closed-candle series, signals, and funding schedule for one ``(symbol, entry_tf)``."""

    symbol: str
    entry_tf: str
    open_ns: np.ndarray
    close_ns: np.ndarray
    opens: np.ndarray
    highs: np.ndarray
    lows: np.ndarray
    closes: np.ndarray
    band_lower: np.ndarray
    band_upper: np.ndarray
    signals_by_bar: dict[int, list[TradeSignal]]
    funding: FundingSchedule

    @property
    def key(self) -> tuple[str, str]:
        return (self.symbol, self.entry_tf)

    @property
    def key_str(self) -> str:
        return f"{self.symbol}|{self.entry_tf}"

    @property
    def n_bars(self) -> int:
        return len(self.open_ns)


def prepare_stream_input(
    *,
    symbol: str,
    entry_tf: str,
    entry_df: pd.DataFrame,
    htf_dfs: dict[str, pd.DataFrame] | None = None,
    funding_df: pd.DataFrame | None = None,
    signals: list[TradeSignal] | None = None,
    strategy_config: StrategyConfig | None = None,
    risk_config: RiskConfig | None = None,
    compute_features: bool = True,
) -> StreamInput:
    """Prepare a strictly validated, closed-candle ``StreamInput``.

    If ``signals`` is ``None``, runs the canonical Phase 2 ``StrategyEngine.evaluate_closed_bars()``
    with exact code parity. Supplying pre-built ``signals`` directly is supported for isolated
    synthetic unit tests.
    """
    tf_norm = entry_tf.strip().lower()
    if entry_df.empty:
        return StreamInput(
            symbol=symbol,
            entry_tf=tf_norm,
            open_ns=np.empty(0, dtype=np.int64),
            close_ns=np.empty(0, dtype=np.int64),
            opens=np.empty(0, dtype=np.float64),
            highs=np.empty(0, dtype=np.float64),
            lows=np.empty(0, dtype=np.float64),
            closes=np.empty(0, dtype=np.float64),
            band_lower=np.empty(0, dtype=np.float64),
            band_upper=np.empty(0, dtype=np.float64),
            signals_by_bar={},
            funding=FundingSchedule.from_dataframe(funding_df),
        )

    if "is_closed" in entry_df.columns and (~entry_df["is_closed"].astype(bool)).any():
        raise ValueError(
            "Closed-candle invariant violated: backtester accepts only closed candles."
        )

    strat_cfg = strategy_config or StrategyConfig()
    rsk_cfg = risk_config or RiskConfig()

    has_bands = "band_lower" in entry_df.columns and "band_upper" in entry_df.columns
    if compute_features and not has_bands:
        feat_df = compute_timeframe_features(entry_df, config=strat_cfg)
    else:
        feat_df = entry_df.copy()

    feat_df = ensure_close_time_utc(feat_df, tf_norm)
    open_ts = pd.to_datetime(feat_df["timestamp"], utc=True)
    if not bool(open_ts.is_monotonic_increasing):
        feat_df = feat_df.sort_values("timestamp", ascending=True).reset_index(drop=True)
        open_ts = pd.to_datetime(feat_df["timestamp"], utc=True)

    open_ns = _series_to_utc_ns(open_ts)
    close_ns = _series_to_utc_ns(feat_df["close_time_utc"])
    expected_delta_ns = int(timeframe_to_timedelta(tf_norm).total_seconds() * 1_000_000_000)
    if len(open_ns) > 0 and not np.array_equal(close_ns, open_ns + expected_delta_ns):
        close_ns = open_ns + expected_delta_ns

    if signals is None:
        engine = StrategyEngine(strategy_config=strat_cfg, risk_config=rsk_cfg)
        raw_signals = engine.evaluate_closed_bars(
            symbol=symbol,
            entry_tf=tf_norm,
            entry_df=entry_df,
            htf_dfs=htf_dfs,
            include_potential=False,
            include_vetoed=False,
            include_invalidations=False,
        )
    else:
        raw_signals = signals

    confirmed = [s for s in raw_signals if s.state is SignalState.CONFIRMED]
    close_to_idx: dict[int, int] = {int(c_ns): i for i, c_ns in enumerate(close_ns)}
    signals_by_bar: dict[int, list[TradeSignal]] = {}
    for sig in confirmed:
        sig_ns = _dt_to_utc_ns(sig.timestamp_utc)
        bar_idx = close_to_idx.get(sig_ns)
        if bar_idx is None:
            raise ValueError(
                f"CONFIRMED signal {sig.signal_id} at {sig.timestamp_utc.isoformat()} "
                f"does not match any closed bar close_time_utc on {symbol} {tf_norm}."
            )
        signals_by_bar.setdefault(bar_idx, []).append(sig)

    n = len(feat_df)
    band_lower = (
        feat_df["band_lower"].to_numpy(dtype=np.float64, copy=True)
        if "band_lower" in feat_df.columns
        else np.full(n, np.nan, dtype=np.float64)
    )
    band_upper = (
        feat_df["band_upper"].to_numpy(dtype=np.float64, copy=True)
        if "band_upper" in feat_df.columns
        else np.full(n, np.nan, dtype=np.float64)
    )

    return StreamInput(
        symbol=symbol,
        entry_tf=tf_norm,
        open_ns=open_ns,
        close_ns=close_ns,
        opens=feat_df["open"].to_numpy(dtype=np.float64, copy=True),
        highs=feat_df["high"].to_numpy(dtype=np.float64, copy=True),
        lows=feat_df["low"].to_numpy(dtype=np.float64, copy=True),
        closes=feat_df["close"].to_numpy(dtype=np.float64, copy=True),
        band_lower=band_lower,
        band_upper=band_upper,
        signals_by_bar=signals_by_bar,
        funding=FundingSchedule.from_dataframe(funding_df),
    )


@dataclass
class _PendingMarketOrder:
    signal: TradeSignal
    signal_bar_idx: int
    target_bar_idx: int


@dataclass
class _PendingLimitOrder:
    signal: TradeSignal
    signal_bar_idx: int
    first_bar_idx: int
    expiry_bar_idx: int
    limit_price: float


@dataclass
class _OpenPosition:
    stream_key: tuple[str, str]
    signal: TradeSignal
    variant: ExecutionVariant
    signal_bar_idx: int
    signal_time_ns: int
    entry_bar_idx: int
    entry_time_ns: int
    raw_entry_price: float
    entry_fill_price: float
    sl_price: float
    tp1_price: float
    tp2_price: float
    equity_at_entry_usd: float
    initial_risk_usd: float
    entry_notional_usd: float
    entry_qty: float
    effective_leverage: float
    leverage_capped: bool
    entry_fee_usd: float
    entry_slippage_usd: float
    is_limit_entry: bool

    tp1_hit: bool = False
    tp1_bar_idx: int | None = None
    tp1_time_ns: int | None = None
    tp1_qty: float = 0.0
    tp1_fee_usd: float = 0.0
    tp1_realized_equity_delta: float = 0.0
    be_stop_price: float | None = None

    @property
    def runner_qty(self) -> float:
        return self.entry_qty - self.tp1_qty if self.tp1_hit else self.entry_qty


@dataclass
class _StreamState:
    stream: StreamInput
    pending_market: list[_PendingMarketOrder] = field(default_factory=list)
    pending_limits: list[_PendingLimitOrder] = field(default_factory=list)
    open_positions: list[_OpenPosition] = field(default_factory=list)

    @property
    def active_slot_count(self) -> int:
        return len(self.open_positions) + len(self.pending_market) + len(self.pending_limits)


def compute_position_sizing(
    *,
    current_equity: float,
    raw_entry: float,
    sl_price: float,
    effective_risk_pct: float,
    risk_config: RiskConfig,
) -> tuple[float, float, float, float, bool]:
    """Causally compute ``(initial_risk_usd, entry_notional_usd, entry_qty, eff_lev, capped)``."""
    sl_dist_pct = abs(raw_entry - sl_price) / raw_entry
    denom = sl_dist_pct + risk_config.est_round_trip_cost_pct
    initial_risk_usd = current_equity * effective_risk_pct
    raw_notional = (initial_risk_usd / denom) if denom > 0.0 else 0.0
    max_notional = current_equity * risk_config.max_leverage
    leverage_capped = raw_notional > max_notional
    entry_notional_usd = min(raw_notional, max_notional)
    entry_qty = entry_notional_usd / raw_entry if raw_entry > 0.0 else 0.0
    effective_leverage = entry_notional_usd / current_equity if current_equity > 0.0 else 0.0
    return initial_risk_usd, entry_notional_usd, entry_qty, effective_leverage, leverage_capped


def apply_adverse_slippage(
    price: float,
    direction: Direction,
    is_entry: bool,
    slippage_pct: float,
) -> float:
    """Apply adverse slippage on market/stop fills."""
    if slippage_pct == 0.0:
        return price
    # Buying (LONG entry or SHORT exit) shifts price UP; selling shifts price DOWN.
    is_buy = (direction is Direction.LONG and is_entry) or (
        direction is Direction.SHORT and not is_entry
    )
    return price * (1.0 + slippage_pct) if is_buy else price * (1.0 - slippage_pct)


_compute_position_sizing = compute_position_sizing
_apply_adverse_slippage = apply_adverse_slippage


def _resolve_limit_price(stream: StreamInput, bar_idx: int, signal: TradeSignal) -> float | None:
    """Return exact already-known band edge from signal bar ``i`` for Variant B."""
    if signal.direction is Direction.LONG:
        val = float(stream.band_upper[bar_idx])
        if np.isfinite(val) and val > 0.0:
            return val
        meta_val = signal.metadata.get("band_upper")
        return float(meta_val) if (meta_val is not None and float(meta_val) > 0.0) else None
    val = float(stream.band_lower[bar_idx])
    if np.isfinite(val) and val > 0.0:
        return val
    meta_val = signal.metadata.get("band_lower")
    return float(meta_val) if (meta_val is not None and float(meta_val) > 0.0) else None


def _run_event_loop(
    streams: list[StreamInput],
    *,
    variant: ExecutionVariant,
    backtest_config: BacktestConfig,
    risk_config: RiskConfig,
) -> SimulationResult:
    """Execute deterministic chronological bar-by-bar event simulation across >= 1 streams.

    Event ordering at identical UTC timestamp ``t``:
      - priority 0 (``BAR_CLOSE``): evaluate exits on open positions closing at ``t`` (and
        Variant B intrabar limit fills + pessimistic same-bar SL), then queue CONFIRMED
        signals closing at ``t``.
      - priority 1 (``BAR_OPEN``): open Variant A entries at ``open[b]`` (and validate
        Variant B Post-Only non-crossing on placement bar ``i + 1``) using realized equity
        known strictly at ``t``.
    """
    init_eq = float(backtest_config.initial_equity_usd)
    non_empty = [s for s in streams if s.n_bars > 0]
    if not non_empty:
        return SimulationResult(
            variant=variant,
            initial_equity_usd=init_eq,
            final_equity_usd=init_eq,
        )

    states: dict[tuple[str, str], _StreamState] = {s.key: _StreamState(stream=s) for s in non_empty}
    stream_bar_ranges: dict[str, tuple[datetime, datetime, int]] = {
        s.key_str: (_ns_to_utc_dt(int(s.open_ns[0])), _ns_to_utc_dt(int(s.close_ns[-1])), s.n_bars)
        for s in non_empty
    }

    start_ns = min(int(s.open_ns[0]) for s in non_empty)
    end_ns = max(int(s.close_ns[-1]) for s in non_empty)

    # Build sorted chronological event stream: (timestamp_ns, priority, symbol, tf, bar_idx)
    # priority 0 = BAR_CLOSE, priority 1 = BAR_OPEN
    events: list[tuple[int, int, str, str, int]] = []
    for s in non_empty:
        sym = s.symbol
        tf = s.entry_tf
        o_ns = s.open_ns
        c_ns = s.close_ns
        for b in range(s.n_bars):
            events.append((int(o_ns[b]), 1, sym, tf, b))
            events.append((int(c_ns[b]), 0, sym, tf, b))
    events.sort()

    current_equity = init_eq
    peak_equity = init_eq
    cumulative_r = 0.0
    max_concurrent_open = 0
    max_open_risk_pct = 0.0

    trades: list[SimulatedTrade] = []
    order_records: list[SignalOrderRecord] = []
    equity_curve: list[EquityPoint] = [
        EquityPoint(
            timestamp_utc=_ns_to_utc_dt(start_ns),
            equity_usd=init_eq,
            drawdown_pct=0.0,
            cumulative_r=0.0,
            event_type="INIT",
        )
    ]

    def _record_concurrency_peak() -> None:
        nonlocal max_concurrent_open, max_open_risk_pct
        total_open = 0
        total_risk_usd = 0.0
        for st in states.values():
            for pos in st.open_positions:
                total_open += 1
                total_risk_usd += pos.initial_risk_usd
        max_concurrent_open = max(max_concurrent_open, total_open)
        if total_open > 0 and current_equity > 0.0:
            risk_pct = (total_risk_usd / current_equity) * 100.0
            max_open_risk_pct = max(max_open_risk_pct, risk_pct)

    def _append_equity_point(
        *,
        ts_ns: int,
        event_type: str,
        pos: _OpenPosition,
    ) -> None:
        nonlocal peak_equity
        peak_equity = max(peak_equity, current_equity)
        dd_pct = ((peak_equity - current_equity) / peak_equity * 100.0) if peak_equity > 0.0 else 0.0
        equity_curve.append(
            EquityPoint(
                timestamp_utc=_ns_to_utc_dt(ts_ns),
                equity_usd=current_equity,
                drawdown_pct=max(0.0, dd_pct),
                cumulative_r=cumulative_r,
                event_type=event_type,  # type: ignore[arg-type]
                signal_id=pos.signal.signal_id,
                symbol=pos.signal.symbol,
                entry_tf=pos.signal.entry_tf,
            )
        )

    def _finalize_close(
        *,
        st: _StreamState,
        pos: _OpenPosition,
        exit_bar_idx: int,
        exit_reason: ExitReason,
        rem_raw_exit: float,
        is_maker_exit: bool,
    ) -> None:
        nonlocal current_equity, cumulative_r
        direction = pos.signal.direction
        rem_qty = pos.runner_qty
        slip_pct = 0.0 if is_maker_exit else backtest_config.slippage_pct
        fee_rate = (
            backtest_config.maker_fee_pct if is_maker_exit else backtest_config.taker_fee_pct
        )
        rem_exit_fill = _apply_adverse_slippage(rem_raw_exit, direction, False, slip_pct)
        rem_slippage = rem_qty * abs(rem_exit_fill - rem_raw_exit)
        rem_fee = rem_qty * rem_exit_fill * fee_rate

        # Exact pre-slippage gross PnL (zero slippage double-counting).
        gross_tp1 = (
            direction.sign * pos.tp1_qty * (pos.tp1_price - pos.raw_entry_price)
            if pos.tp1_hit
            else 0.0
        )
        gross_rem = direction.sign * rem_qty * (rem_raw_exit - pos.raw_entry_price)
        gross_pnl_usd = gross_tp1 + gross_rem

        slippage_usd = pos.entry_slippage_usd + rem_slippage
        fees_usd = pos.entry_fee_usd + pos.tp1_fee_usd + rem_fee

        exit_time_ns = int(st.stream.close_ns[exit_bar_idx])
        runner_notional = pos.entry_notional_usd * (1.0 - backtest_config.tp1_partial_pct)
        funding_pnl_usd, f_exp, f_match, f_miss = st.stream.funding.accrue(
            direction=direction,
            entry_ns=pos.entry_time_ns,
            exit_ns=exit_time_ns,
            entry_notional_usd=pos.entry_notional_usd,
            runner_notional_usd=runner_notional,
            tp1_hit=pos.tp1_hit,
            tp1_ns=pos.tp1_time_ns,
        )

        net_pnl_usd = gross_pnl_usd - slippage_usd - fees_usd + funding_pnl_usd

        # Runtime accounting parity check against actual filled prices.
        filled_price_pnl = (
            (
                direction.sign * pos.tp1_qty * (pos.tp1_price - pos.entry_fill_price)
                if pos.tp1_hit
                else 0.0
            )
            + direction.sign * rem_qty * (rem_exit_fill - pos.entry_fill_price)
        )
        alt_net_pnl = filled_price_pnl - fees_usd + funding_pnl_usd
        if abs(net_pnl_usd - alt_net_pnl) > max(_PNL_IDENTITY_TOL, 1e-11 * pos.entry_notional_usd):
            raise RuntimeError(
                f"PnL accounting identity violation on {pos.signal.signal_id}: "
                f"net={net_pnl_usd:.12f} vs alt={alt_net_pnl:.12f}"
            )

        # Apply remaining unrealized portion so cumulative equity delta == exact trade.net_pnl_usd.
        current_equity += net_pnl_usd - pos.tp1_realized_equity_delta

        r_multiple = net_pnl_usd / pos.initial_risk_usd if pos.initial_risk_usd > 0.0 else 0.0
        base_risk_usd = pos.equity_at_entry_usd * risk_config.risk_per_trade_pct
        base_r_multiple = net_pnl_usd / base_risk_usd if base_risk_usd > 0.0 else 0.0
        cumulative_r += r_multiple

        hold_hours = max(0.0, (exit_time_ns - pos.entry_time_ns) / 3_600_000_000_000.0)
        trades.append(
            SimulatedTrade(
                signal_id=pos.signal.signal_id,
                symbol=pos.signal.symbol,
                entry_tf=pos.signal.entry_tf,
                variant=pos.variant,
                setup_type=pos.signal.setup_type,
                direction=direction,
                tier=pos.signal.tier,
                wide_band_caution=pos.signal.wide_band_caution,
                htf_confluence_score=pos.signal.htf_confluence_score,
                signal_bar_idx=pos.signal_bar_idx,
                signal_time_utc=_ns_to_utc_dt(pos.signal_time_ns),
                entry_bar_idx=pos.entry_bar_idx,
                entry_time_utc=_ns_to_utc_dt(pos.entry_time_ns),
                tp1_bar_idx=pos.tp1_bar_idx,
                tp1_time_utc=_ns_to_utc_dt(pos.tp1_time_ns) if pos.tp1_time_ns is not None else None,
                exit_bar_idx=exit_bar_idx,
                exit_time_utc=_ns_to_utc_dt(exit_time_ns),
                hold_hours=hold_hours,
                signal_close_price=pos.signal.entry_price,
                raw_entry_price=pos.raw_entry_price,
                entry_fill_price=pos.entry_fill_price,
                sl_price=pos.sl_price,
                be_stop_price=pos.be_stop_price,
                tp1_price=pos.tp1_price,
                tp2_price=pos.tp2_price,
                runner_raw_exit_price=rem_raw_exit,
                runner_exit_fill_price=rem_exit_fill,
                equity_at_entry_usd=pos.equity_at_entry_usd,
                effective_risk_pct=pos.signal.effective_risk_pct,
                initial_risk_usd=pos.initial_risk_usd,
                entry_notional_usd=pos.entry_notional_usd,
                entry_qty=pos.entry_qty,
                effective_leverage=pos.effective_leverage,
                leverage_capped=pos.leverage_capped,
                tp1_hit=pos.tp1_hit,
                exit_reason=exit_reason,
                gross_pnl_usd=gross_pnl_usd,
                slippage_usd=slippage_usd,
                fees_usd=fees_usd,
                funding_pnl_usd=funding_pnl_usd,
                net_pnl_usd=net_pnl_usd,
                r_multiple=r_multiple,
                base_r_multiple=base_r_multiple,
                equity_after_exit_usd=current_equity,
                funding_events_expected=f_exp,
                funding_events_matched=f_match,
                funding_events_missing=f_miss,
            )
        )
        _append_equity_point(ts_ns=exit_time_ns, event_type="EXIT", pos=pos)

    def _evaluate_open_position_on_bar(
        *,
        st: _StreamState,
        pos: _OpenPosition,
        bar_idx: int,
        filled_via_limit_this_bar: bool,
    ) -> bool:
        """Evaluate one bar on an open position. Returns ``True`` if position closed."""
        nonlocal current_equity
        s = st.stream
        direction = pos.signal.direction
        o_px = float(s.opens[bar_idx])
        h_px = float(s.highs[bar_idx])
        l_px = float(s.lows[bar_idx])
        c_px = float(s.closes[bar_idx])
        is_last_bar = bar_idx == s.n_bars - 1

        if not pos.tp1_hit:
            # Phase 1 (pre-TP1): ONLY hard SL is active; SL strictly precedes TP1.
            sl_hit = (
                (direction is Direction.LONG and l_px <= pos.sl_price)
                or (direction is Direction.SHORT and h_px >= pos.sl_price)
            )
            if sl_hit:
                if filled_via_limit_this_bar:
                    raw_sl_exit = pos.sl_price
                elif direction is Direction.LONG:
                    raw_sl_exit = min(o_px, pos.sl_price)
                else:
                    raw_sl_exit = max(o_px, pos.sl_price)
                _finalize_close(
                    st=st,
                    pos=pos,
                    exit_bar_idx=bar_idx,
                    exit_reason=ExitReason.SL,
                    rem_raw_exit=raw_sl_exit,
                    is_maker_exit=False,
                )
                return True

            # Variant B fill bar: NEVER claim TP1/TP2 on the same bar as the limit entry.
            if not filled_via_limit_this_bar:
                tp1_hit = (
                    (direction is Direction.LONG and h_px >= pos.tp1_price)
                    or (direction is Direction.SHORT and l_px <= pos.tp1_price)
                )
                if tp1_hit:
                    tp1_qty = pos.entry_qty * backtest_config.tp1_partial_pct
                    tp1_fee = tp1_qty * pos.tp1_price * backtest_config.maker_fee_pct
                    tp1_time_ns = int(s.close_ns[bar_idx])

                    # Realize partial TP1 price PnL minus TP1 fee and pro-rata entry fee.
                    tp1_delta = (
                        direction.sign * tp1_qty * (pos.tp1_price - pos.entry_fill_price)
                        - tp1_fee
                        - pos.entry_fee_usd * backtest_config.tp1_partial_pct
                    )
                    pos.tp1_hit = True
                    pos.tp1_bar_idx = bar_idx
                    pos.tp1_time_ns = tp1_time_ns
                    pos.tp1_qty = tp1_qty
                    pos.tp1_fee_usd = tp1_fee
                    pos.tp1_realized_equity_delta = tp1_delta
                    buf = backtest_config.breakeven_fee_buffer_pct
                    pos.be_stop_price = (
                        pos.entry_fill_price * (1.0 + buf)
                        if direction is Direction.LONG
                        else pos.entry_fill_price * (1.0 - buf)
                    )
                    current_equity += tp1_delta
                    _append_equity_point(ts_ns=tp1_time_ns, event_type="TP1_PARTIAL", pos=pos)

                    if is_last_bar:
                        _finalize_close(
                            st=st,
                            pos=pos,
                            exit_bar_idx=bar_idx,
                            exit_reason=ExitReason.TP1_THEN_EOD,
                            rem_raw_exit=c_px,
                            is_maker_exit=False,
                        )
                        return True
                    # Strictly stop bar evaluation here: BE_STOP, TP2, and BAND_INVALIDATION
                    # activate exclusively from bar k + 1 onward.
                    return False
        else:
            # Phase 2 (post-TP1 runner): strictly active from bar k + 1 onward.
            be_px = pos.be_stop_price
            assert be_px is not None

            # 1. BE_STOP checked FIRST (pessimistic intrabar order).
            be_hit = (
                (direction is Direction.LONG and l_px <= be_px)
                or (direction is Direction.SHORT and h_px >= be_px)
            )
            if be_hit:
                raw_be_exit = min(o_px, be_px) if direction is Direction.LONG else max(o_px, be_px)
                _finalize_close(
                    st=st,
                    pos=pos,
                    exit_bar_idx=bar_idx,
                    exit_reason=ExitReason.TP1_THEN_BE,
                    rem_raw_exit=raw_be_exit,
                    is_maker_exit=False,
                )
                return True

            # 2. TP2 passive maker limit.
            tp2_hit = (
                (direction is Direction.LONG and h_px >= pos.tp2_price)
                or (direction is Direction.SHORT and l_px <= pos.tp2_price)
            )
            if tp2_hit:
                _finalize_close(
                    st=st,
                    pos=pos,
                    exit_bar_idx=bar_idx,
                    exit_reason=ExitReason.TP1_THEN_TP2,
                    rem_raw_exit=pos.tp2_price,
                    is_maker_exit=True,
                )
                return True

            # 3. Closed-bar band invalidation runner exit (if enabled).
            if backtest_config.runner_band_invalidation_exit:
                b_lo = float(s.band_lower[bar_idx])
                b_up = float(s.band_upper[bar_idx])
                band_breached = (
                    (direction is Direction.LONG and np.isfinite(b_lo) and c_px < b_lo)
                    or (direction is Direction.SHORT and np.isfinite(b_up) and c_px > b_up)
                )
                if band_breached:
                    _finalize_close(
                        st=st,
                        pos=pos,
                        exit_bar_idx=bar_idx,
                        exit_reason=ExitReason.TP1_THEN_BAND_EXIT,
                        rem_raw_exit=c_px,
                        is_maker_exit=False,
                    )
                    return True

        if is_last_bar:
            _finalize_close(
                st=st,
                pos=pos,
                exit_bar_idx=bar_idx,
                exit_reason=ExitReason.TP1_THEN_EOD if pos.tp1_hit else ExitReason.END_OF_DATA,
                rem_raw_exit=c_px,
                is_maker_exit=False,
            )
            return True

        return False

    for _, prio, sym, tf, bar_idx in events:
        st = states[(sym, tf)]
        s = st.stream

        if prio == 1:
            # --- BAR_OPEN ---
            o_px = float(s.opens[bar_idx])
            entry_time_ns = int(s.open_ns[bar_idx])

            # Variant A: open pending market orders scheduled for bar i + 1.
            if st.pending_market:
                remaining_market: list[_PendingMarketOrder] = []
                for order in st.pending_market:
                    if order.target_bar_idx != bar_idx:
                        remaining_market.append(order)
                        continue
                    sig = order.signal
                    if current_equity <= 0.0:
                        order_records.append(
                            SignalOrderRecord(
                                signal_id=sig.signal_id,
                                symbol=sym,
                                entry_tf=tf,
                                signal_time_utc=sig.timestamp_utc,
                                variant=variant,
                                outcome=OrderOutcome.SKIPPED_ZERO_EQUITY,
                            )
                        )
                        continue

                    # Gap guards strictly using open[i + 1] (known at bar open).
                    if (sig.direction is Direction.LONG and o_px <= sig.sl_price) or (
                        sig.direction is Direction.SHORT and o_px >= sig.sl_price
                    ):
                        order_records.append(
                            SignalOrderRecord(
                                signal_id=sig.signal_id,
                                symbol=sym,
                                entry_tf=tf,
                                signal_time_utc=sig.timestamp_utc,
                                variant=variant,
                                outcome=OrderOutcome.SKIPPED_GAP_PAST_SL,
                            )
                        )
                        continue
                    if (sig.direction is Direction.LONG and o_px >= sig.tp1_price) or (
                        sig.direction is Direction.SHORT and o_px <= sig.tp1_price
                    ):
                        order_records.append(
                            SignalOrderRecord(
                                signal_id=sig.signal_id,
                                symbol=sym,
                                entry_tf=tf,
                                signal_time_utc=sig.timestamp_utc,
                                variant=variant,
                                outcome=OrderOutcome.SKIPPED_GAP_PAST_TP1,
                            )
                        )
                        continue

                    init_risk, notional, qty, eff_lev, lev_cap = _compute_position_sizing(
                        current_equity=current_equity,
                        raw_entry=o_px,
                        sl_price=sig.sl_price,
                        effective_risk_pct=sig.effective_risk_pct,
                        risk_config=risk_config,
                    )
                    entry_fill = _apply_adverse_slippage(
                        o_px, sig.direction, True, backtest_config.slippage_pct
                    )
                    entry_slip = qty * abs(entry_fill - o_px)
                    entry_fee = qty * entry_fill * backtest_config.taker_fee_pct

                    pos = _OpenPosition(
                        stream_key=s.key,
                        signal=sig,
                        variant=variant,
                        signal_bar_idx=order.signal_bar_idx,
                        signal_time_ns=int(s.close_ns[order.signal_bar_idx]),
                        entry_bar_idx=bar_idx,
                        entry_time_ns=entry_time_ns,
                        raw_entry_price=o_px,
                        entry_fill_price=entry_fill,
                        sl_price=sig.sl_price,
                        tp1_price=sig.tp1_price,
                        tp2_price=sig.tp2_price,
                        equity_at_entry_usd=current_equity,
                        initial_risk_usd=init_risk,
                        entry_notional_usd=notional,
                        entry_qty=qty,
                        effective_leverage=eff_lev,
                        leverage_capped=lev_cap,
                        entry_fee_usd=entry_fee,
                        entry_slippage_usd=entry_slip,
                        is_limit_entry=False,
                    )
                    st.open_positions.append(pos)
                    order_records.append(
                        SignalOrderRecord(
                            signal_id=sig.signal_id,
                            symbol=sym,
                            entry_tf=tf,
                            signal_time_utc=sig.timestamp_utc,
                            variant=variant,
                            outcome=OrderOutcome.FILLED,
                        )
                    )
                    _record_concurrency_peak()
                st.pending_market = remaining_market

            # Variant B: strict Post-Only non-crossing check at placement bar open (j == i + 1).
            if st.pending_limits:
                surviving_limits: list[_PendingLimitOrder] = []
                for lorder in st.pending_limits:
                    if bar_idx == lorder.first_bar_idx:
                        sig = lorder.signal
                        would_cross = (
                            (sig.direction is Direction.LONG and o_px < lorder.limit_price)
                            or (sig.direction is Direction.SHORT and o_px > lorder.limit_price)
                        )
                        if would_cross:
                            order_records.append(
                                SignalOrderRecord(
                                    signal_id=sig.signal_id,
                                    symbol=sym,
                                    entry_tf=tf,
                                    signal_time_utc=sig.timestamp_utc,
                                    variant=variant,
                                    outcome=OrderOutcome.EXPIRED_POST_ONLY,
                                    limit_price=lorder.limit_price,
                                )
                            )
                            continue
                    surviving_limits.append(lorder)
                st.pending_limits = surviving_limits

        else:
            # --- BAR_CLOSE ---
            # 1. Evaluate already-open positions on this closed bar.
            still_open: list[_OpenPosition] = []
            for pos in st.open_positions:
                closed = _evaluate_open_position_on_bar(
                    st=st,
                    pos=pos,
                    bar_idx=bar_idx,
                    filled_via_limit_this_bar=False,
                )
                if not closed:
                    still_open.append(pos)
            st.open_positions = still_open

            # 2. Evaluate pending Variant B passive limit orders on this closed bar.
            if st.pending_limits:
                h_px = float(s.highs[bar_idx])
                l_px = float(s.lows[bar_idx])
                next_limits: list[_PendingLimitOrder] = []
                for lorder in st.pending_limits:
                    sig = lorder.signal
                    lim_px = lorder.limit_price
                    touched = (
                        (sig.direction is Direction.LONG and l_px <= lim_px)
                        or (sig.direction is Direction.SHORT and h_px >= lim_px)
                    )
                    if touched:
                        if current_equity <= 0.0:
                            order_records.append(
                                SignalOrderRecord(
                                    signal_id=sig.signal_id,
                                    symbol=sym,
                                    entry_tf=tf,
                                    signal_time_utc=sig.timestamp_utc,
                                    variant=variant,
                                    outcome=OrderOutcome.SKIPPED_ZERO_EQUITY,
                                    limit_price=lim_px,
                                )
                            )
                            continue

                        init_risk, notional, qty, eff_lev, lev_cap = _compute_position_sizing(
                            current_equity=current_equity,
                            raw_entry=lim_px,
                            sl_price=sig.sl_price,
                            effective_risk_pct=sig.effective_risk_pct,
                            risk_config=risk_config,
                        )
                        entry_fee = qty * lim_px * backtest_config.maker_fee_pct
                        pos = _OpenPosition(
                            stream_key=s.key,
                            signal=sig,
                            variant=variant,
                            signal_bar_idx=lorder.signal_bar_idx,
                            signal_time_ns=int(s.close_ns[lorder.signal_bar_idx]),
                            entry_bar_idx=bar_idx,
                            entry_time_ns=int(s.open_ns[bar_idx]),
                            raw_entry_price=lim_px,
                            entry_fill_price=lim_px,
                            sl_price=sig.sl_price,
                            tp1_price=sig.tp1_price,
                            tp2_price=sig.tp2_price,
                            equity_at_entry_usd=current_equity,
                            initial_risk_usd=init_risk,
                            entry_notional_usd=notional,
                            entry_qty=qty,
                            effective_leverage=eff_lev,
                            leverage_capped=lev_cap,
                            entry_fee_usd=entry_fee,
                            entry_slippage_usd=0.0,
                            is_limit_entry=True,
                        )
                        st.open_positions.append(pos)
                        order_records.append(
                            SignalOrderRecord(
                                signal_id=sig.signal_id,
                                symbol=sym,
                                entry_tf=tf,
                                signal_time_utc=sig.timestamp_utc,
                                variant=variant,
                                outcome=OrderOutcome.FILLED,
                                limit_price=lim_px,
                            )
                        )
                        _record_concurrency_peak()

                        # Pessimistic same-bar SL check (TP1/TP2 strictly blocked on fill bar).
                        closed_same_bar = _evaluate_open_position_on_bar(
                            st=st,
                            pos=pos,
                            bar_idx=bar_idx,
                            filled_via_limit_this_bar=True,
                        )
                        if closed_same_bar:
                            st.open_positions.remove(pos)
                    elif bar_idx >= lorder.expiry_bar_idx or bar_idx == s.n_bars - 1:
                        order_records.append(
                            SignalOrderRecord(
                                signal_id=sig.signal_id,
                                symbol=sym,
                                entry_tf=tf,
                                signal_time_utc=sig.timestamp_utc,
                                variant=variant,
                                outcome=OrderOutcome.EXPIRED_TTL,
                                limit_price=lim_px,
                            )
                        )
                    else:
                        next_limits.append(lorder)
                st.pending_limits = next_limits

            # 3. Queue any CONFIRMED signals emitted on close of bar `bar_idx` (NEVER fill on i).
            bar_signals = s.signals_by_bar.get(bar_idx)
            if bar_signals:
                for sig in bar_signals:
                    if st.active_slot_count >= backtest_config.max_concurrent_positions_per_symbol_tf:
                        order_records.append(
                            SignalOrderRecord(
                                signal_id=sig.signal_id,
                                symbol=sym,
                                entry_tf=tf,
                                signal_time_utc=sig.timestamp_utc,
                                variant=variant,
                                outcome=OrderOutcome.SKIPPED_CONCURRENT,
                            )
                        )
                        continue
                    if bar_idx + 1 >= s.n_bars:
                        order_records.append(
                            SignalOrderRecord(
                                signal_id=sig.signal_id,
                                symbol=sym,
                                entry_tf=tf,
                                signal_time_utc=sig.timestamp_utc,
                                variant=variant,
                                outcome=OrderOutcome.SKIPPED_NO_NEXT_BAR,
                            )
                        )
                        continue

                    if variant is ExecutionVariant.CLOSED_CANDLE:
                        st.pending_market.append(
                            _PendingMarketOrder(
                                signal=sig,
                                signal_bar_idx=bar_idx,
                                target_bar_idx=bar_idx + 1,
                            )
                        )
                    else:
                        lim_px = _resolve_limit_price(s, bar_idx, sig)
                        invalid_geom = (
                            lim_px is None
                            or (
                                sig.direction is Direction.LONG
                                and (lim_px <= sig.sl_price or lim_px >= sig.tp1_price)
                            )
                            or (
                                sig.direction is Direction.SHORT
                                and (lim_px >= sig.sl_price or lim_px <= sig.tp1_price)
                            )
                        )
                        if invalid_geom or lim_px is None:
                            order_records.append(
                                SignalOrderRecord(
                                    signal_id=sig.signal_id,
                                    symbol=sym,
                                    entry_tf=tf,
                                    signal_time_utc=sig.timestamp_utc,
                                    variant=variant,
                                    outcome=OrderOutcome.SKIPPED_INVALID_GEOMETRY,
                                    limit_price=lim_px,
                                )
                            )
                            continue
                        st.pending_limits.append(
                            _PendingLimitOrder(
                                signal=sig,
                                signal_bar_idx=bar_idx,
                                first_bar_idx=bar_idx + 1,
                                expiry_bar_idx=bar_idx + backtest_config.limit_order_ttl_bars,
                                limit_price=lim_px,
                            )
                        )

    trades.sort(key=lambda t: (t.exit_time_utc, t.entry_time_utc, t.signal_id))
    return SimulationResult(
        variant=variant,
        initial_equity_usd=init_eq,
        final_equity_usd=current_equity,
        start_utc=_ns_to_utc_dt(start_ns),
        end_utc=_ns_to_utc_dt(end_ns),
        trades=trades,
        equity_curve=equity_curve,
        order_records=order_records,
        max_concurrent_open_positions=max_concurrent_open,
        max_open_risk_pct=max_open_risk_pct,
        stream_bar_ranges=stream_bar_ranges,
    )


def simulate_stream(
    stream: StreamInput,
    *,
    variant: ExecutionVariant = ExecutionVariant.CLOSED_CANDLE,
    backtest_config: BacktestConfig | None = None,
    risk_config: RiskConfig | None = None,
) -> SimulationResult:
    """Run deterministic event-driven backtest for a single ``(symbol, entry_tf)`` stream."""
    return _run_event_loop(
        [stream],
        variant=variant,
        backtest_config=backtest_config or BacktestConfig(),
        risk_config=risk_config or RiskConfig(),
    )


def simulate_portfolio(
    streams: list[StreamInput],
    *,
    variant: ExecutionVariant = ExecutionVariant.CLOSED_CANDLE,
    backtest_config: BacktestConfig | None = None,
    risk_config: RiskConfig | None = None,
) -> SimulationResult:
    """Run chronological multi-stream compounding backtest with shared account equity."""
    return _run_event_loop(
        streams,
        variant=variant,
        backtest_config=backtest_config or BacktestConfig(),
        risk_config=risk_config or RiskConfig(),
    )

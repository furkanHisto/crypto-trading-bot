"""Phase 5A unit tests: shared SQLite ledger, Telegram notifier & Track 1A paper runner.

Covers:
  1. Config validation, frozen defaults, backward compatibility, forbidden YAML secrets,
     and OS environment variable precedence over ``.env`` (``override=False``).
  2. Idempotency: running ``run_track1a_cycle`` twice on the exact same closed bar creates
     0 duplicate signals/positions/snapshots/trades and emits 0 alerts on the second run;
     DB-level ``UNIQUE`` constraints reject duplicate signals and cross-timeframe concurrent
     positions for the same ``(strategy_id, symbol)``.
  3. Restart recovery: closing and reopening ``StateDB`` restores open positions, frozen
     ``active_stop``, trailing state, funding counters, and realized equity bit-for-bit.
  4. Exact paper-vs-backtest parity (``<= 1e-9``): step-by-step multi-bar, multi-asset
     replay via ``run_track1a_cycle`` matches ``simulate_trend_breakout_portfolio`` on every
     closed trade (entry, trailing stops, gap-aware exits, funding, fees, slippage, net PnL,
     R-multiple, and compounding equity), for both fast multi-scenario params AND frozen
     ``N=40, k=3.0, EMA-200, donchian_half (M=20)`` params.
  5. Signal-close fallback (``SIGNAL_CLOSE_FALLBACK``), read-only ``fetch_open_candle_open_price``,
     and multi-day downtime catch-up.
  6. Strict ``strategy_id`` isolation against ``mwhalekiller_scanner_v1``.
  7. ``--dry-run`` console alerts, Telegram mock HTTP dispatch (0 real network calls),
     token redaction on HTTP/timeout failures without corrupting SQLite state, and CLI flags.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from scripts.run_track1a_paper import main as cli_main
from src.config import (
    BacktestConfig,
    PaperTradingConfig,
    RiskConfig,
    Settings,
    TelegramConfig,
    Track1AConfig,
    load_settings,
)
from src.data.exchange_client import (
    CCXTExchangeClient,
    ExchangeClient,
    empty_funding_dataframe,
    empty_ohlcv_dataframe,
)
from src.data.storage import (
    load_ohlcv,
    save_ohlcv,
    upsert_funding_rates,
    validate_ohlcv_dataframe,
)
from src.notifications.telegram import (
    AlertEvent,
    AlertEventType,
    TelegramNotifier,
    format_alert_message,
)
from src.paper.track1a_runner import (
    FILL_SOURCE_NEXT_BAR_OPEN,
    FILL_SOURCE_SIGNAL_CLOSE_FALLBACK,
    run_track1a_cycle,
)
from src.state.db import (
    EquitySnapshotRecord,
    PaperPositionRecord,
    PaperTradeRecord,
    SignalRecord,
    StateDB,
)
from src.strategy.trend_breakout import (
    TrendBreakoutExitReason,
    TrendBreakoutOrderOutcome,
    TrendBreakoutParams,
    prepare_trend_breakout_stream,
    simulate_trend_breakout_portfolio,
)

# ---------------------------------------------------------------------------
# Helpers for deterministic synthetic 1d OHLCV & 8h funding DataFrames
# ---------------------------------------------------------------------------


def _make_ohlcv_df(
    opens: list[float] | np.ndarray,
    highs: list[float] | np.ndarray,
    lows: list[float] | np.ndarray,
    closes: list[float] | np.ndarray,
    *,
    start_utc: datetime = datetime(2025, 1, 1, 0, 0, tzinfo=UTC),
    step_hours: int = 24,
) -> pd.DataFrame:
    n = len(closes)
    o = np.asarray(opens, dtype=np.float64)
    h = np.asarray(highs, dtype=np.float64)
    lo = np.asarray(lows, dtype=np.float64)
    c = np.asarray(closes, dtype=np.float64)
    # Enforce valid OHLC geometry while keeping exact intended highs/lows.
    h = np.maximum(h, np.maximum(o, c))
    lo = np.minimum(lo, np.minimum(o, c))
    ts = [start_utc + timedelta(hours=step_hours * i) for i in range(n)]
    close_ts = [t + timedelta(hours=step_hours) for t in ts]
    return pd.DataFrame(
        {
            "timestamp": pd.to_datetime(ts, utc=True),
            "close_time": pd.to_datetime(close_ts, utc=True),
            "open": o,
            "high": h,
            "low": lo,
            "close": c,
            "volume": np.full(n, 1_000.0, dtype=np.float64),
            "is_closed": np.ones(n, dtype=bool),
        }
    )


def _make_funding_df(
    symbol: str,
    start_utc: datetime,
    n_events: int,
    rate_fn: Any,
) -> pd.DataFrame:
    ts = [start_utc + timedelta(hours=8 * i) for i in range(n_events)]
    rates = [float(rate_fn(i)) for i in range(n_events)]
    return pd.DataFrame(
        {
            "timestamp": pd.to_datetime(ts, utc=True),
            "symbol": pd.Series([symbol] * n_events, dtype="string"),
            "funding_rate": np.asarray(rates, dtype=np.float64),
        }
    )


def _make_test_settings(
    tmp_path: Path,
    *,
    symbols: list[str],
    entry_lookback: int = 10,
    atr_sl_mult: float = 2.0,
    macro_ema_period: int = 20,
    exit_mode: str = "donchian_half",
    risk_per_trade_pct: float = 0.01,
    initial_equity_usd: float = 10_000.0,
    telegram_enabled: bool = False,
) -> Settings:
    return Settings(
        exchange_id="okx",
        symbols=list(symbols),
        timeframes=["1d"],
        warmup_bars=200,
        data_dir=tmp_path / "parquet",
        track1a=Track1AConfig(
            strategy_id="trend_breakout_v1",
            timeframe="1d",
            entry_lookback=entry_lookback,
            atr_sl_mult=atr_sl_mult,
            macro_ema_period=macro_ema_period,
            exit_mode=exit_mode,  # type: ignore[arg-type]
            risk_per_trade_pct=risk_per_trade_pct,
            max_leverage=10.0,
            min_sl_pct=0.005,
            taker_fee_pct=0.0005,
            slippage_pct=0.0002,
            initial_equity_usd=initial_equity_usd,
            max_concurrent_positions_per_symbol=1,
            ai_enabled=False,
            symbols=list(symbols),
        ),
        paper_trading=PaperTradingConfig(db_path=tmp_path / "state" / "bot_state.db"),
        telegram=TelegramConfig(enabled=telegram_enabled),
    )


def _build_btc_long_scenario() -> pd.DataFrame:
    """1d bars for BTC exercising:
    - EMA-20 warmup in gentle uptrend
    - LONG breakout -> rally (donchian_half trailing activates + concurrent breakout skipped)
    - Pullback hit on trailing stop (DONCHIAN_EXIT)
    - Second LONG breakout whose next bar gaps DOWN below initial_sl (SKIPPED_GAP_PAST_SL)
    - Third LONG breakout that rises and exits via DONCHIAN_EXIT
    """
    n = 110
    o = np.zeros(n)
    h = np.zeros(n)
    lo = np.zeros(n)
    c = np.zeros(n)

    # Bars 0..24: flat base around 100
    for i in range(25):
        base = 100.0 + 0.05 * i
        o[i], h[i], lo[i], c[i] = base, base + 0.6, base - 0.6, base + 0.05

    # Bar 25: strong LONG breakout above prior 10-bar high (~101.8)
    o[25], h[25], lo[25], c[25] = 101.3, 105.0, 101.0, 104.5

    # Bars 26..42: steady rally -> triggers trailing stop ratchet AND concurrent signals
    for i in range(26, 43):
        prev = c[i - 1]
        o[i] = prev + 0.2
        lo[i] = prev
        h[i] = prev + 2.4
        c[i] = prev + 2.0

    # Bar 43: sharp pullback breaking 5-bar exit low (DONCHIAN_EXIT)
    o[43] = c[42] - 0.5
    h[43] = c[42]
    lo[43] = c[42] - 18.0
    c[43] = c[42] - 14.0

    # Bars 44..58: calm consolidation above EMA-20
    lvl = c[43]
    for i in range(44, 59):
        o[i], h[i], lo[i], c[i] = lvl, lvl + 0.8, lvl - 0.8, lvl + 0.1

    # Bar 59: breakout LONG, but bar 60 gaps DOWN far below initial_sl -> SKIPPED_GAP_PAST_SL
    o[59], h[59], lo[59], c[59] = lvl + 0.2, lvl + 4.5, lvl, lvl + 4.2
    o[60], h[60], lo[60], c[60] = lvl - 12.0, lvl - 11.0, lvl - 13.0, lvl - 11.5

    # Bars 61..78: recover smoothly above EMA-20 and consolidate
    for i in range(61, 79):
        base = lvl - 10.0 + (i - 60) * 1.1
        o[i], h[i], lo[i], c[i] = base, base + 0.8, base - 0.8, base + 0.6
    # Flat range 79..90 so no accidental breakout before bar 91
    flat = c[78]
    for i in range(79, 91):
        o[i], h[i], lo[i], c[i] = flat, flat + 0.7, flat - 0.7, flat

    # Bar 91: third LONG breakout
    o[91], h[91], lo[91], c[91] = flat + 0.2, flat + 4.5, flat, flat + 4.0
    # Bars 92..99: rally
    for i in range(92, 100):
        prev = c[i - 1]
        o[i], h[i], lo[i], c[i] = prev + 0.1, prev + 2.2, prev - 0.1, prev + 1.8
    # Bar 100: drop hits trailing stop
    o[100], h[100], lo[100], c[100] = c[99] - 1.0, c[99], c[99] - 15.0, c[99] - 12.0

    # Bars 101..109: quiet range
    q = c[100]
    for i in range(101, n):
        o[i], h[i], lo[i], c[i] = q, q + 0.5, q - 0.5, q

    return _make_ohlcv_df(o, h, lo, c)


def _build_eth_short_scenario() -> pd.DataFrame:
    """1d bars for ETH exercising:
    - SHORT breakout -> rally straight into initial_sl on fill bar (INITIAL_SL)
    - Second SHORT breakout -> steady drop -> gap UP above active trailing stop (DONCHIAN_EXIT)
    """
    n = 110
    o = np.zeros(n)
    h = np.zeros(n)
    lo = np.zeros(n)
    c = np.zeros(n)

    # Bars 0..24: gentle drift downward from 200
    for i in range(25):
        base = 200.0 - 0.15 * i
        o[i], h[i], lo[i], c[i] = base, base + 0.8, base - 0.8, base - 0.1

    # Bar 25: SHORT breakout below 10-bar low
    o[25], h[25], lo[25], c[25] = 196.2, 196.5, 191.5, 192.0
    # Bar 26 (fill bar): opens slightly lower then spikes straight through initial_sl -> INITIAL_SL
    o[26], h[26], lo[26], c[26] = 191.8, 204.0, 191.2, 193.0

    # Bars 27..45: quiet range below EMA-20
    for i in range(27, 46):
        base = 190.0 - 0.05 * (i - 27)
        o[i], h[i], lo[i], c[i] = base, base + 0.9, base - 0.9, base - 0.05

    # Bar 46: SHORT breakout
    o[46], h[46], lo[46], c[46] = 188.5, 189.0, 182.0, 182.5
    # Bars 47..64: steady downtrend (trailing stop ratchets strictly down)
    for i in range(47, 65):
        prev = c[i - 1]
        o[i] = prev - 0.2
        h[i] = prev + 0.1
        lo[i] = prev - 2.6
        c[i] = prev - 2.2

    # Bar 65: gap UP cleanly past active trailing stop (tests max(open, stop) gap fill)
    o[65] = c[64] + 22.0
    h[65] = o[65] + 2.0
    lo[65] = o[65] - 1.0
    c[65] = o[65] + 0.5

    # Bars 66..109: quiet range
    q = c[65]
    for i in range(66, n):
        o[i], h[i], lo[i], c[i] = q, q + 0.8, q - 0.8, q

    return _make_ohlcv_df(o, h, lo, c)


def _build_sol_same_day_exit_entry_scenario() -> pd.DataFrame:
    """1d bars for SOL triggering a fresh LONG breakout on bar 43 — the EXACT same close bar
    where BTC exits via DONCHIAN_EXIT — verifying cross-symbol equity ordering parity."""
    n = 110
    o = np.zeros(n)
    h = np.zeros(n)
    lo = np.zeros(n)
    c = np.zeros(n)

    for i in range(43):
        base = 50.0 + 0.02 * i
        o[i], h[i], lo[i], c[i] = base, base + 0.4, base - 0.4, base + 0.02

    # Bar 43: LONG breakout right as BTC exits on bar 43!
    o[43], h[43], lo[43], c[43] = 50.9, 53.5, 50.8, 53.2
    for i in range(44, 58):
        prev = c[i - 1]
        o[i], h[i], lo[i], c[i] = prev + 0.1, prev + 1.4, prev - 0.1, prev + 1.1
    # Bar 58: stop hit on trailing stop
    o[58], h[58], lo[58], c[58] = c[57] - 0.4, c[57], c[57] - 10.0, c[57] - 8.5

    q = c[58]
    for i in range(59, n):
        o[i], h[i], lo[i], c[i] = q, q + 0.3, q - 0.3, q

    return _make_ohlcv_df(o, h, lo, c)


class _FakeReadOnlyExchange(ExchangeClient):
    """In-memory async read-only ExchangeClient stub (zero network calls)."""

    def __init__(
        self,
        ohlcv_by_sym: dict[str, pd.DataFrame],
        funding_by_sym: dict[str, pd.DataFrame] | None = None,
        next_open_by_sym: dict[str, float | None] | None = None,
        raise_on_next_open: bool = False,
    ) -> None:
        self.ohlcv_by_sym = ohlcv_by_sym
        self.funding_by_sym = funding_by_sym or {}
        self.next_open_by_sym = next_open_by_sym or {}
        self.raise_on_next_open = raise_on_next_open
        self.ohlcv_calls = 0
        self.funding_calls = 0
        self.next_open_calls = 0

    async def close(self) -> None:
        return None

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        since: int | None = None,
        limit: int = 1_000,
        now_utc: datetime | None = None,
        before_ts_ms: int | None = None,
    ) -> pd.DataFrame:
        self.ohlcv_calls += 1
        df = self.ohlcv_by_sym.get(symbol, empty_ohlcv_dataframe()).copy()
        if df.empty:
            return df
        if now_utc is not None:
            df = df.loc[df["close_time"] <= pd.Timestamp(now_utc).tz_convert("UTC")]
        if since is not None:
            since_ts = pd.Timestamp(since, unit="ms", tz="UTC")
            df = df.loc[df["timestamp"] >= since_ts]
        if before_ts_ms is not None:
            b_ts = pd.Timestamp(before_ts_ms, unit="ms", tz="UTC")
            df = df.loc[df["timestamp"] < b_ts]
        return df.tail(limit).reset_index(drop=True)

    async def fetch_funding_rates(
        self,
        symbol: str,
        since: int | None = None,
        limit: int = 1_000,
        now_utc: datetime | None = None,
        before_ts_ms: int | None = None,
    ) -> pd.DataFrame:
        self.funding_calls += 1
        df = self.funding_by_sym.get(symbol, empty_funding_dataframe()).copy()
        if df.empty:
            return df
        if now_utc is not None:
            df = df.loc[df["timestamp"] <= pd.Timestamp(now_utc).tz_convert("UTC")]
        if since is not None:
            df = df.loc[df["timestamp"] >= pd.Timestamp(since, unit="ms", tz="UTC")]
        return df.tail(limit).reset_index(drop=True)

    async def fetch_open_candle_open_price(
        self,
        symbol: str,
        timeframe: str,
        expected_open_ts_ms: int,
    ) -> float | None:
        self.next_open_calls += 1
        if self.raise_on_next_open:
            raise TimeoutError("simulated exchange open-candle timeout")
        return self.next_open_by_sym.get(symbol)


# ---------------------------------------------------------------------------
# 1. Config, backward compatibility, forbidden secrets & .env precedence
# ---------------------------------------------------------------------------


def test_phase5a_config_defaults_and_backward_compatibility(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = load_settings("config/settings.yaml", env_path=None)
    t1a = settings.track1a
    assert t1a.strategy_id == "trend_breakout_v1"
    assert t1a.timeframe == "1d"
    assert t1a.entry_lookback == 40
    assert t1a.atr_sl_mult == 3.0
    assert t1a.macro_ema_period == 200
    assert t1a.exit_mode == "donchian_half"
    assert t1a.risk_per_trade_pct == 0.01
    assert t1a.max_leverage == 10.0
    assert t1a.min_sl_pct == 0.005
    assert t1a.taker_fee_pct == 0.0005
    assert t1a.slippage_pct == 0.0002
    assert t1a.initial_equity_usd == 10_000.0
    assert t1a.max_concurrent_positions_per_symbol == 1
    assert t1a.ai_enabled is False
    assert t1a.symbols == [
        "BTC/USDT:USDT",
        "ETH/USDT:USDT",
        "SOL/USDT:USDT",
        "BNB/USDT:USDT",
        "XRP/USDT:USDT",
        "LINK/USDT:USDT",
        "AVAX/USDT:USDT",
    ]
    assert settings.paper_trading.db_path == Path("data/state/bot_state.db")
    assert isinstance(settings.telegram.enabled, bool)
    assert settings.telegram.parse_mode == "HTML"
    # Safe Pydantic default when omitted from YAML is strictly disabled.
    assert TelegramConfig().enabled is False

    # Legacy YAML without Phase 5A keys still loads cleanly via default_factory.
    legacy = tmp_path / "legacy.yaml"
    legacy.write_text(
        "exchange_id: okx\nsymbols: [BTC/USDT:USDT]\ntimeframes: [1d]\nwarmup_bars: 1000\n",
        encoding="utf-8",
    )
    loaded = load_settings(legacy, env_path=None)
    assert loaded.track1a == Track1AConfig()
    assert loaded.paper_trading == PaperTradingConfig()
    assert loaded.telegram == TelegramConfig()

    # Track 1A AI filter is disabled by design.
    with pytest.raises(ValidationError):
        Track1AConfig(ai_enabled=True)

    # TelegramConfig forbids accidental secret keys inside YAML.
    with pytest.raises(ValidationError):
        TelegramConfig.model_validate({"enabled": True, "bot_token": "secret123"})
    with pytest.raises(ValidationError):
        TelegramConfig.model_validate({"enabled": True, "chat_id": "99999"})

    # Existing OS env vars MUST always take precedence over .env (override=False).
    env_file = tmp_path / ".env"
    env_file.write_text(
        "TELEGRAM_BOT_TOKEN=from_dotenv_token\nTELEGRAM_CHAT_ID=from_dotenv_chat\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "from_os_env_token")
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    load_settings(legacy, env_path=env_file)
    assert os.environ["TELEGRAM_BOT_TOKEN"] == "from_os_env_token"
    assert os.environ["TELEGRAM_CHAT_ID"] == "from_dotenv_chat"


# ---------------------------------------------------------------------------
# 2. Idempotency & DB UNIQUE constraints (incl. cross-TF UNIQUE(strategy_id, symbol))
# ---------------------------------------------------------------------------


async def test_idempotency_double_run_and_db_unique_constraints(tmp_path: Path) -> None:
    sym = "BTC/USDT:USDT"
    df = _build_btc_long_scenario()
    settings = _make_test_settings(tmp_path, symbols=[sym])
    save_ohlcv(df, settings.data_dir, settings.exchange_id, sym, "1d")

    # Bar 25 is the first LONG breakout.
    bar25_close = df["close_time"].iloc[25].to_pydatetime()
    buf1 = io.StringIO()
    notifier1 = TelegramNotifier(settings.telegram, output_stream=buf1)

    res1 = await run_track1a_cycle(
        settings,
        as_of_utc=bar25_close,
        dry_run=True,
        offline=True,
        notifier=notifier1,
    )
    assert res1.entries_opened == 1
    assert res1.open_positions_count == 1
    assert [a.event_type for a in res1.alerts_emitted] == [
        AlertEventType.ENTRY_CONFIRMED,
        AlertEventType.DAILY_HEARTBEAT,
    ]
    assert "🟩 LONG · BTC/USDT (1d)" in buf1.getvalue()
    assert "[PAPER | Track 1A]" in buf1.getvalue()

    # Snapshot exact DB row counts after first run.
    with StateDB(settings.paper_trading.db_path) as db:
        sig_count_1 = len(db.list_signals("trend_breakout_v1"))
        pos_count_1 = len(db.list_open_positions("trend_breakout_v1"))
        trd_count_1 = len(db.list_trades("trend_breakout_v1"))
        eq_count_1 = len(db.list_equity_snapshots("trend_breakout_v1"))

    # Second run on the EXACT same closed bar -> 0 duplicates, 0 alerts.
    buf2 = io.StringIO()
    notifier2 = TelegramNotifier(settings.telegram, output_stream=buf2)
    res2 = await run_track1a_cycle(
        settings,
        as_of_utc=bar25_close,
        dry_run=True,
        offline=True,
        notifier=notifier2,
    )
    assert res2.signals_detected == 0
    assert res2.entries_opened == 0
    assert res2.positions_managed == 0
    assert res2.positions_closed == 0
    assert res2.stops_trailed == 0
    assert res2.alerts_emitted == []
    assert buf2.getvalue() == ""

    with StateDB(settings.paper_trading.db_path) as db:
        assert len(db.list_signals("trend_breakout_v1")) == sig_count_1 == 1
        assert len(db.list_open_positions("trend_breakout_v1")) == pos_count_1 == 1
        assert len(db.list_trades("trend_breakout_v1")) == trd_count_1 == 0
        assert len(db.list_equity_snapshots("trend_breakout_v1")) == eq_count_1 == 2  # INIT + CYCLE

        # Hard DB-level UNIQUE(strategy_id, symbol, timeframe, signal_bar_close_time_utc) on signals.
        dup_sig = SignalRecord(
            strategy_id="trend_breakout_v1",
            signal_id="DUP_SIG_ID",
            symbol=sym,
            timeframe="1d",
            signal_bar_close_time_utc=bar25_close,
            direction="LONG",
            close_price=104.5,
            initial_sl=100.0,
            outcome="FILLED",
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.insert_signal(dup_sig, ignore_duplicate=False)
        assert db.insert_signal(dup_sig, ignore_duplicate=True) is False

        # Hard DB-level UNIQUE(strategy_id, symbol) across DIFFERENT timeframes (Phase 5B ready).
        existing_pos = db.get_open_position("trend_breakout_v1", sym)
        assert existing_pos is not None
        cross_tf_pos = PaperPositionRecord(
            **{
                **existing_pos.__dict__,
                "signal_id": "DIFFERENT_TF_SIGNAL",
                "timeframe": "4h",  # different timeframe, same (strategy_id, symbol)!
            }
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.insert_open_position(cross_tf_pos)


# ---------------------------------------------------------------------------
# 3. Restart recovery test
# ---------------------------------------------------------------------------


async def test_restart_recovery_preserves_open_positions_and_frozen_stop(tmp_path: Path) -> None:
    sym = "BTC/USDT:USDT"
    df = _build_btc_long_scenario()
    funding_df = _make_funding_df(
        sym,
        start_utc=df["timestamp"].iloc[20].to_pydatetime(),
        n_events=90,
        rate_fn=lambda i: 0.0001 if i % 2 == 0 else -0.00005,
    )
    settings = _make_test_settings(tmp_path, symbols=[sym])
    save_ohlcv(df, settings.data_dir, settings.exchange_id, sym, "1d")
    upsert_funding_rates(funding_df, settings.data_dir, settings.exchange_id, sym)
    silent = TelegramNotifier(settings.telegram, output_stream=io.StringIO())

    # Open on bar 25 and step forward to bar 42 so trailing stop ratchets strictly > initial_sl.
    for b in range(25, 43):
        bar_close = df["close_time"].iloc[b].to_pydatetime()
        await run_track1a_cycle(
            settings,
            as_of_utc=bar_close,
            dry_run=True,
            offline=True,
            notifier=silent,
        )

    db1 = StateDB(settings.paper_trading.db_path)
    pos_before = db1.get_open_position("trend_breakout_v1", sym)
    state_before = db1.get_runner_state("trend_breakout_v1", "*", "1d")
    db1.close()

    assert pos_before is not None
    assert state_before is not None
    assert pos_before.trailing_activated is True
    assert pos_before.active_stop > pos_before.initial_sl
    assert pos_before.funding_events_matched > 0
    assert pos_before.accrued_funding_usd != 0.0

    # Reopen brand-new StateDB connection and verify exact bit-for-bit restoration.
    with StateDB(settings.paper_trading.db_path) as db2:
        pos_after = db2.get_open_position("trend_breakout_v1", sym)
        state_after = db2.get_runner_state("trend_breakout_v1", "*", "1d")
        assert pos_after is not None
        assert state_after is not None
        assert pos_after.active_stop == pos_before.active_stop
        assert pos_after.initial_sl == pos_before.initial_sl
        assert pos_after.notional_usd == pos_before.notional_usd
        assert pos_after.qty == pos_before.qty
        assert pos_after.entry_price == pos_before.entry_price
        assert pos_after.fill_price == pos_before.fill_price
        assert pos_after.trailing_activated == pos_before.trailing_activated
        assert pos_after.accrued_funding_usd == pos_before.accrued_funding_usd
        assert pos_after.last_managed_bar_close_utc == pos_before.last_managed_bar_close_utc
        assert state_after.realized_equity_usd == state_before.realized_equity_usd

    # Bar 43 pullback must exit cleanly against the restored frozen active_stop.
    bar43_close = df["close_time"].iloc[43].to_pydatetime()
    res43 = await run_track1a_cycle(
        settings,
        as_of_utc=bar43_close,
        dry_run=True,
        offline=True,
        notifier=silent,
    )
    assert res43.positions_closed == 1
    assert res43.open_positions_count == 0
    with StateDB(settings.paper_trading.db_path) as db3:
        trades = db3.list_trades("trend_breakout_v1")
        assert len(trades) == 1
        assert trades[0].exit_reason == TrendBreakoutExitReason.DONCHIAN_EXIT.value
        assert trades[0].final_stop == pos_before.active_stop
        assert trades[0].raw_exit_price == pos_before.active_stop
        # Exact 1e-9 accounting identity.
        rebuilt = (
            trades[0].gross_pnl_usd
            - trades[0].slippage_usd
            - trades[0].fees_usd
            + trades[0].funding_pnl_usd
        )
        assert abs(trades[0].net_pnl_usd - rebuilt) <= 1e-9


# ---------------------------------------------------------------------------
# 4. Exact paper-vs-backtest parity (<= 1e-9)
# ---------------------------------------------------------------------------


async def test_exact_paper_vs_backtest_parity_multi_asset_1e9(tmp_path: Path) -> None:
    btc_df = _build_btc_long_scenario()
    eth_df = _build_eth_short_scenario()
    sol_df = _build_sol_same_day_exit_entry_scenario()

    dfs = {
        "BTC/USDT:USDT": btc_df,
        "ETH/USDT:USDT": eth_df,
        "SOL/USDT:USDT": sol_df,
    }
    # Funding intentionally starts at bar 35 so earlier 8h events are missing (booked at 0.0).
    funding_start = btc_df["timestamp"].iloc[35].to_pydatetime()
    funding_dfs = {
        "BTC/USDT:USDT": _make_funding_df(
            "BTC/USDT:USDT", funding_start, 200, lambda i: 0.00012 if i % 3 != 0 else -0.00004
        ),
        "ETH/USDT:USDT": _make_funding_df(
            "ETH/USDT:USDT", funding_start, 200, lambda i: 0.00009 if i % 2 == 0 else -0.00003
        ),
        "SOL/USDT:USDT": _make_funding_df(
            "SOL/USDT:USDT", funding_start, 200, lambda i: 0.00015
        ),
    }

    symbols = list(dfs.keys())
    settings = _make_test_settings(
        tmp_path,
        symbols=symbols,
        entry_lookback=10,
        atr_sl_mult=2.0,
        macro_ema_period=20,
        exit_mode="donchian_half",
    )
    for sym, df in dfs.items():
        save_ohlcv(df, settings.data_dir, settings.exchange_id, sym, "1d")
        upsert_funding_rates(funding_dfs[sym], settings.data_dir, settings.exchange_id, sym)

    # Reference backtest using canonical simulate_trend_breakout_portfolio.
    params = TrendBreakoutParams(
        entry_lookback=10,
        atr_sl_mult=2.0,
        macro_ema_period=20,
        exit_mode="donchian_half",
    )
    streams = [
        prepare_trend_breakout_stream(
            symbol=sym,
            entry_tf="1d",
            entry_df=dfs[sym],
            funding_df=funding_dfs[sym],
            macro_ema_period=20,
        )
        for sym in symbols
    ]
    bt = simulate_trend_breakout_portfolio(
        streams,
        params=params,
        backtest_config=BacktestConfig(
            initial_equity_usd=10_000.0,
            taker_fee_pct=0.0005,
            slippage_pct=0.0002,
        ),
        risk_config=RiskConfig(
            risk_per_trade_pct=0.01,
            max_leverage=10.0,
            min_sl_pct_htf=0.005,
        ),
    )
    bt_closed = [t for t in bt.trades if t.exit_reason is not TrendBreakoutExitReason.END_OF_DATA]

    # Step-by-step live-style replay across every closed 1d bar.
    silent = TelegramNotifier(settings.telegram, output_stream=io.StringIO())
    with StateDB(settings.paper_trading.db_path) as db:
        for b in range(len(btc_df)):
            bar_close = btc_df["close_time"].iloc[b].to_pydatetime()
            await run_track1a_cycle(
                settings,
                as_of_utc=bar_close,
                dry_run=True,
                offline=True,
                db=db,
                notifier=silent,
            )
        paper_trades = db.list_trades("trend_breakout_v1")
        paper_signals = db.list_signals("trend_breakout_v1")
        p_state = db.get_runner_state("trend_breakout_v1", "*", "1d")

    # Sanity checks that the synthetic scenario genuinely exercised all code paths.
    assert len(bt_closed) >= 5
    assert {t.direction.value for t in bt_closed} == {"LONG", "SHORT"}
    assert {t.exit_reason for t in bt_closed} == {
        TrendBreakoutExitReason.INITIAL_SL,
        TrendBreakoutExitReason.DONCHIAN_EXIT,
    }
    assert any(t.funding_pnl_usd != 0.0 for t in bt_closed)
    assert any(t.funding_events_missing > 0 for t in bt_closed)
    assert any(s.outcome == TrendBreakoutOrderOutcome.SKIPPED_CONCURRENT.value for s in paper_signals)
    assert any(
        s.outcome == TrendBreakoutOrderOutcome.SKIPPED_GAP_PAST_SL.value for s in paper_signals
    )

    # Exact trade-by-trade parity <= 1e-9.
    assert len(paper_trades) == len(bt_closed)
    for pt, btt in zip(paper_trades, bt_closed, strict=True):
        assert pt.signal_id == btt.signal_id
        assert pt.symbol == btt.symbol
        assert pt.direction == btt.direction.value
        assert pt.exit_reason == btt.exit_reason.value
        assert pt.fill_source == FILL_SOURCE_NEXT_BAR_OPEN
        assert pt.entry_time_utc == btt.entry_time_utc
        assert pt.exit_time_utc == btt.exit_time_utc
        assert pt.funding_events_expected == btt.funding_events_expected
        assert pt.funding_events_matched == btt.funding_events_matched
        assert pt.funding_events_missing == btt.funding_events_missing
        assert pt.entry_price == pytest.approx(btt.raw_entry_price, abs=1e-9)
        assert pt.fill_price == pytest.approx(btt.entry_fill_price, abs=1e-9)
        assert pt.initial_sl == pytest.approx(btt.initial_sl_price, abs=1e-9)
        assert pt.final_stop == pytest.approx(btt.final_stop_price, abs=1e-9)
        assert pt.raw_exit_price == pytest.approx(btt.raw_exit_price, abs=1e-9)
        assert pt.exit_fill_price == pytest.approx(btt.exit_fill_price, abs=1e-9)
        assert pt.qty == pytest.approx(btt.entry_qty, abs=1e-9)
        assert pt.notional_usd == pytest.approx(btt.entry_notional_usd, abs=1e-9)
        assert pt.equity_at_entry_usd == pytest.approx(btt.equity_at_entry_usd, abs=1e-9)
        assert pt.gross_pnl_usd == pytest.approx(btt.gross_pnl_usd, abs=1e-9)
        assert pt.slippage_usd == pytest.approx(btt.slippage_usd, abs=1e-9)
        assert pt.fees_usd == pytest.approx(btt.fees_usd, abs=1e-9)
        assert pt.funding_pnl_usd == pytest.approx(btt.funding_pnl_usd, abs=1e-9)
        assert pt.net_pnl_usd == pytest.approx(btt.net_pnl_usd, abs=1e-9)
        assert pt.r_multiple == pytest.approx(btt.r_multiple, abs=1e-9)
        assert pt.equity_after_exit_usd == pytest.approx(btt.equity_after_exit_usd, abs=1e-9)
        # Accounting identity invariant on every persisted trade.
        assert abs(
            pt.net_pnl_usd
            - (pt.gross_pnl_usd - pt.slippage_usd - pt.fees_usd + pt.funding_pnl_usd)
        ) <= 1e-9

    assert p_state is not None
    assert p_state.realized_equity_usd == pytest.approx(bt_closed[-1].equity_after_exit_usd, abs=1e-9)


async def test_exact_parity_with_frozen_track1a_params_n40_k3_ema200(tmp_path: Path) -> None:
    """Verify exact <= 1e-9 parity with the production frozen params (N=40, k=3.0, EMA-200, M=20)."""
    sym = "BTC/USDT:USDT"
    n = 285
    o = np.zeros(n)
    h = np.zeros(n)
    lo = np.zeros(n)
    c = np.zeros(n)
    for i in range(215):
        base = 100.0 + 0.02 * i
        o[i], h[i], lo[i], c[i] = base, base + 0.5, base - 0.5, base + 0.02
    # Breakout on bar 215 after full EMA-200 & Donchian-40 warmup
    o[215], h[215], lo[215], c[215] = 104.5, 110.0, 104.2, 109.5
    for i in range(216, 260):
        prev = c[i - 1]
        o[i], h[i], lo[i], c[i] = prev + 0.2, prev + 2.0, prev, prev + 1.6
    # Breakdown on bar 260 hitting 20-bar Donchian exit low
    o[260], h[260], lo[260], c[260] = c[259] - 1.0, c[259], c[259] - 45.0, c[259] - 40.0
    q = c[260]
    for i in range(261, n):
        o[i], h[i], lo[i], c[i] = q, q + 0.5, q - 0.5, q

    df = _make_ohlcv_df(o, h, lo, c, start_utc=datetime(2024, 1, 1, 0, 0, tzinfo=UTC))
    settings = _make_test_settings(
        tmp_path,
        symbols=[sym],
        entry_lookback=40,
        atr_sl_mult=3.0,
        macro_ema_period=200,
        exit_mode="donchian_half",
    )
    save_ohlcv(df, settings.data_dir, settings.exchange_id, sym, "1d")

    params = TrendBreakoutParams(
        entry_lookback=40, atr_sl_mult=3.0, macro_ema_period=200, exit_mode="donchian_half"
    )
    bt = simulate_trend_breakout_portfolio(
        [prepare_trend_breakout_stream(symbol=sym, entry_tf="1d", entry_df=df, macro_ema_period=200)],
        params=params,
    )
    assert len(bt.trades) == 1
    assert bt.trades[0].exit_reason is TrendBreakoutExitReason.DONCHIAN_EXIT

    silent = TelegramNotifier(settings.telegram, output_stream=io.StringIO())
    with StateDB(settings.paper_trading.db_path) as db:
        for b in range(210, n):
            await run_track1a_cycle(
                settings,
                as_of_utc=df["close_time"].iloc[b].to_pydatetime(),
                dry_run=True,
                offline=True,
                db=db,
                notifier=silent,
            )
        trades = db.list_trades("trend_breakout_v1")

    assert len(trades) == 1
    assert trades[0].net_pnl_usd == pytest.approx(bt.trades[0].net_pnl_usd, abs=1e-9)
    assert trades[0].final_stop == pytest.approx(bt.trades[0].final_stop_price, abs=1e-9)
    assert trades[0].entry_price == pytest.approx(bt.trades[0].raw_entry_price, abs=1e-9)


# ---------------------------------------------------------------------------
# 5. Live read-only open[i+1], SIGNAL_CLOSE_FALLBACK & multi-day catch-up
# ---------------------------------------------------------------------------


async def test_live_sync_next_bar_open_and_close_fallback_and_catchup(tmp_path: Path) -> None:
    sym = "BTC/USDT:USDT"
    full_df = _build_btc_long_scenario()
    bar25_close = full_df["close_time"].iloc[25].to_pydatetime()

    # Case A: live exchange provides scalar open[i+1] without writing unclosed bar to Parquet.
    s_live = _make_test_settings(tmp_path / "live", symbols=[sym])
    fake_live = _FakeReadOnlyExchange(
        ohlcv_by_sym={sym: full_df},
        next_open_by_sym={sym: 104.88},
    )
    silent = TelegramNotifier(s_live.telegram, output_stream=io.StringIO())
    res_live = await run_track1a_cycle(
        s_live,
        as_of_utc=bar25_close,
        dry_run=True,
        offline=False,
        exchange_client=fake_live,
        notifier=silent,
    )
    assert fake_live.ohlcv_calls >= 1
    assert fake_live.next_open_calls == 1
    assert res_live.entries_opened == 1
    persisted_df = load_ohlcv(s_live.data_dir, s_live.exchange_id, sym, "1d")
    assert validate_ohlcv_dataframe(persisted_df, "1d").is_valid
    assert len(persisted_df) == 26  # strictly bars 0..25 (no unclosed bar 26 persisted!)
    with StateDB(s_live.paper_trading.db_path) as db:
        pos = db.get_open_position("trend_breakout_v1", sym)
        assert pos is not None
        assert pos.fill_source == FILL_SOURCE_NEXT_BAR_OPEN
        assert pos.entry_price == pytest.approx(104.88, abs=1e-12)

    # Multi-day downtime catch-up: jump directly from bar 25 to bar 48 (skips bars 26..47).
    # Must replay every missed bar chronologically and stop out on bar 43!
    bar48_close = full_df["close_time"].iloc[48].to_pydatetime()
    res_catchup = await run_track1a_cycle(
        s_live,
        as_of_utc=bar48_close,
        dry_run=True,
        offline=False,
        exchange_client=fake_live,
        notifier=silent,
    )
    assert res_catchup.positions_closed == 1
    with StateDB(s_live.paper_trading.db_path) as db:
        trds = db.list_trades("trend_breakout_v1")
        assert len(trds) == 1
        assert trds[0].exit_time_utc == full_df["close_time"].iloc[43].to_pydatetime()
        assert trds[0].exit_reason == TrendBreakoutExitReason.DONCHIAN_EXIT.value

    # Case B: exchange open[i+1] lookup times out -> explicit SIGNAL_CLOSE_FALLBACK.
    s_fb = _make_test_settings(tmp_path / "fallback", symbols=[sym])
    fake_fb = _FakeReadOnlyExchange(
        ohlcv_by_sym={sym: full_df},
        raise_on_next_open=True,
    )
    buf_fb = io.StringIO()
    res_fb = await run_track1a_cycle(
        s_fb,
        as_of_utc=bar25_close,
        dry_run=True,
        offline=False,
        exchange_client=fake_fb,
        notifier=TelegramNotifier(s_fb.telegram, output_stream=buf_fb),
    )
    assert res_fb.entries_opened == 1
    assert any("open[i+1] lookup failed" in w for w in res_fb.warnings)
    assert FILL_SOURCE_SIGNAL_CLOSE_FALLBACK in buf_fb.getvalue()
    with StateDB(s_fb.paper_trading.db_path) as db:
        pos_fb = db.get_open_position("trend_breakout_v1", sym)
        assert pos_fb is not None
        assert pos_fb.fill_source == FILL_SOURCE_SIGNAL_CLOSE_FALLBACK
        assert pos_fb.entry_price == pytest.approx(float(full_df["close"].iloc[25]), abs=1e-12)


async def test_ccxt_client_fetch_open_candle_open_price_read_only() -> None:
    target_ms = 1_764_892_800_000

    class _StubCCXT:
        async def load_markets(self) -> dict[str, Any]:
            return {}

        async def fetch_ohlcv(
            self,
            symbol: str,
            timeframe: str = "1d",
            since: int | None = None,
            limit: int = 3,
        ) -> list[list[float]]:
            if since is None:
                return [
                    [target_ms - 86_400_000, 99.0, 102.0, 98.0, 101.0, 500.0],
                    [target_ms, 101.25, 105.0, 100.5, 104.0, 12.0],
                ]
            return []

        async def close(self) -> None:
            return None

    async with CCXTExchangeClient("okx", exchange_instance=_StubCCXT()) as client:
        found = await client.fetch_open_candle_open_price("BTC/USDT:USDT", "1d", target_ms)
        missing = await client.fetch_open_candle_open_price(
            "BTC/USDT:USDT", "1d", target_ms + 86_400_000
        )
    assert found == pytest.approx(101.25, abs=1e-12)
    assert missing is None


# ---------------------------------------------------------------------------
# 6. Strict strategy_id isolation
# ---------------------------------------------------------------------------


async def test_strategy_id_isolation_zero_crosstalk(tmp_path: Path) -> None:
    sym = "BTC/USDT:USDT"
    df = _build_btc_long_scenario()
    bar25_close = df["close_time"].iloc[25].to_pydatetime()
    settings = _make_test_settings(tmp_path, symbols=[sym])
    save_ohlcv(df, settings.data_dir, settings.exchange_id, sym, "1d")

    other_id = "mwhalekiller_scanner_v1"
    with StateDB(settings.paper_trading.db_path) as db:
        db.bootstrap_strategy(
            strategy_id=other_id,
            timeframe="4h",
            initial_equity_usd=25_000.0,
            timestamp_utc=bar25_close,
        )
        # Same symbol, timeframe, AND signal_bar_close_time_utc under Track 2.
        db.insert_signal(
            SignalRecord(
                strategy_id=other_id,
                signal_id="TRACK2_SIG_1",
                symbol=sym,
                timeframe="1d",
                signal_bar_close_time_utc=bar25_close,
                direction="SHORT",
                close_price=104.5,
                initial_sl=110.0,
                outcome="TAKEN",
            )
        )
        db.insert_open_position(
            PaperPositionRecord(
                strategy_id=other_id,
                signal_id="TRACK2_SIG_1",
                symbol=sym,
                timeframe="4h",
                direction="SHORT",
                exit_mode="manual",
                entry_lookback=20,
                atr_sl_mult=1.5,
                macro_ema_period=200,
                signal_bar_close_time_utc=bar25_close,
                entry_time_utc=bar25_close,
                signal_close_price=104.5,
                entry_price=104.5,
                fill_price=104.48,
                fill_source="NEXT_BAR_OPEN",
                initial_sl=110.0,
                active_stop=110.0,
                trailing_activated=False,
                highest_high=None,
                lowest_low=None,
                equity_at_entry_usd=25_000.0,
                effective_risk_pct=0.01,
                initial_risk_usd=250.0,
                notional_usd=4_750.0,
                qty=45.45,
                effective_leverage=0.19,
                leverage_capped=False,
                entry_fee_usd=2.37,
                entry_slippage_usd=0.91,
                last_managed_bar_close_utc=bar25_close,
            )
        )
        db.insert_trade(
            PaperTradeRecord(
                strategy_id=other_id,
                signal_id="TRACK2_OLD_TRADE",
                symbol=sym,
                timeframe="4h",
                direction="LONG",
                exit_mode="manual",
                entry_lookback=20,
                atr_sl_mult=1.5,
                macro_ema_period=200,
                signal_bar_close_time_utc=bar25_close - timedelta(days=5),
                entry_time_utc=bar25_close - timedelta(days=5),
                exit_time_utc=bar25_close - timedelta(days=2),
                hold_hours=72.0,
                signal_close_price=100.0,
                entry_price=100.0,
                fill_price=100.02,
                fill_source="NEXT_BAR_OPEN",
                initial_sl=95.0,
                final_stop=95.0,
                raw_exit_price=110.0,
                exit_fill_price=109.98,
                equity_at_entry_usd=25_000.0,
                effective_risk_pct=0.01,
                initial_risk_usd=250.0,
                notional_usd=5_000.0,
                qty=50.0,
                effective_leverage=0.20,
                leverage_capped=False,
                exit_reason="TP2",
                gross_pnl_usd=500.0,
                slippage_usd=2.0,
                fees_usd=5.0,
                funding_pnl_usd=-1.0,
                net_pnl_usd=492.0,
                r_multiple=1.968,
                equity_after_exit_usd=25_492.0,
            )
        )
        db.insert_equity_snapshot(
            EquitySnapshotRecord(
                strategy_id=other_id,
                timestamp_utc=bar25_close,
                event_type="CYCLE",
                realized_equity_usd=25_492.0,
                unrealized_pnl_usd=0.0,
                total_equity_usd=25_492.0,
                peak_realized_equity_usd=25_492.0,
                drawdown_pct=0.0,
                cumulative_r=1.968,
            )
        )

    # Track 1A must open cleanly without UNIQUE conflict or equity/heat bleed from Track 2.
    res = await run_track1a_cycle(
        settings,
        as_of_utc=bar25_close,
        dry_run=True,
        offline=True,
        notifier=TelegramNotifier(settings.telegram, output_stream=io.StringIO()),
    )
    assert res.entries_opened == 1
    assert res.realized_equity_usd == pytest.approx(10_000.0, abs=1e-9)
    assert res.open_positions_count == 1
    assert res.open_risk_pct == pytest.approx(1.0, abs=1e-6)

    with StateDB(settings.paper_trading.db_path) as db:
        t1_summary = db.get_portfolio_summary("trend_breakout_v1", "1d")
        t2_summary = db.get_portfolio_summary(other_id, "4h")
        assert t1_summary["open_positions_count"] == 1
        assert t1_summary["closed_trades_count"] == 0
        assert t1_summary["signals_logged_count"] == 1
        assert t1_summary["realized_equity_usd"] == pytest.approx(10_000.0, abs=1e-9)

        assert t2_summary["open_positions_count"] == 1
        assert t2_summary["open_positions"][0].direction == "SHORT"
        assert t2_summary["closed_trades_count"] == 1
        assert t2_summary["signals_logged_count"] == 1
        assert t2_summary["realized_equity_usd"] == pytest.approx(25_000.0, abs=1e-9)


# ---------------------------------------------------------------------------
# 7. Telegram mock, dry-run, token redaction, failure isolation & CLI smoke
# ---------------------------------------------------------------------------


async def test_telegram_mock_dry_run_redaction_and_failure_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_token = "999888777:SUPER_SECRET_BOT_TOKEN_XYZ"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", secret_token)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456789")

    calls: list[tuple[str, dict[str, Any], float]] = []

    def _ok_transport(url: str, payload: dict[str, Any], timeout: float) -> tuple[int, str]:
        calls.append((url, payload, timeout))
        return 200, json.dumps({"ok": True, "result": {"message_id": 42}})

    ev = AlertEvent(
        strategy_id="trend_breakout_v1",
        event_type=AlertEventType.ENTRY_CONFIRMED,
        timestamp_utc=datetime(2026, 12, 5, 0, 0, tzinfo=UTC),
        timeframe="1d",
        symbol="BTC/USDT:USDT",
        direction="LONG",
        entry_price=95_000.0,
        fill_price=95_019.0,
        fill_source=FILL_SOURCE_NEXT_BAR_OPEN,
        initial_sl=88_000.0,
        active_stop=88_000.0,
        risk_usd=100.0,
        risk_pct=0.01,
        notional_usd=1_357.14,
        effective_leverage=0.14,
        open_positions_count=2,
        open_risk_usd=200.0,
        open_risk_pct=2.0,
    )

    # Dry-run writes console text and makes ZERO HTTP calls.
    console_buf = io.StringIO()
    notifier_ok = TelegramNotifier(
        TelegramConfig(enabled=True, timeout_seconds=5.0, parse_mode="HTML"),
        transport=_ok_transport,
        output_stream=console_buf,
    )
    dry_res = notifier_ok.send_event(ev, dry_run=True)
    assert dry_res.dry_run is True
    assert dry_res.sent is False
    assert len(calls) == 0
    assert "🟩 LONG · BTC/USDT (1d)" in console_buf.getvalue()
    assert "[PAPER | Track 1A]" in console_buf.getvalue()
    assert "$100.00" in console_buf.getvalue()
    assert "0.14x" in console_buf.getvalue()
    assert "2.00%" in console_buf.getvalue()

    # Live mocked dispatch sends formatted HTML payload.
    live_res = notifier_ok.send_event(ev, dry_run=False)
    assert live_res.sent is True
    assert live_res.error is None
    assert len(calls) == 1
    sent_url, sent_payload, sent_timeout = calls[0]
    assert sent_url.endswith("/sendMessage")
    assert sent_payload["chat_id"] == "-100123456789"
    assert sent_payload["parse_mode"] == "HTML"
    assert "<b>🟩 LONG · BTC/USDT (1d)</b>" in sent_payload["text"]
    assert ":USDT" not in sent_payload["text"]
    assert sent_timeout == 5.0

    # HTML escaping check on warning content containing <script> / &.
    hb_ev = AlertEvent(
        strategy_id="trend_breakout_v1",
        event_type=AlertEventType.DAILY_HEARTBEAT,
        timestamp_utc=datetime(2026, 12, 5, 0, 0, tzinfo=UTC),
        timeframe="1d",
        realized_equity_usd=10_120.5,
        warnings=["<gap & error>"],
    )
    hb_html = format_alert_message(hb_ev, html_mode=True)
    assert "&lt;gap &amp; error&gt;" in hb_html
    assert "<gap" not in hb_html

    # Telegram outage (URLError leaking token in message) MUST redact token & preserve SQLite DB.
    def _failing_transport(url: str, payload: dict[str, Any], timeout: float) -> tuple[int, str]:
        raise urllib.error.URLError(f"timeout calling {url}")

    sym = "BTC/USDT:USDT"
    df = _build_btc_long_scenario()
    bar25_close = df["close_time"].iloc[25].to_pydatetime()
    settings = _make_test_settings(tmp_path, symbols=[sym], telegram_enabled=True)
    save_ohlcv(df, settings.data_dir, settings.exchange_id, sym, "1d")

    failing_notifier = TelegramNotifier(
        settings.telegram,
        transport=_failing_transport,
    )
    cycle_res = await run_track1a_cycle(
        settings,
        as_of_utc=bar25_close,
        dry_run=False,
        offline=True,
        notifier=failing_notifier,
    )
    assert cycle_res.entries_opened == 1
    assert cycle_res.alerts_sent == 0
    assert cycle_res.alerts_failed == 2  # ENTRY_CONFIRMED + DAILY_HEARTBEAT
    for dr in cycle_res.dispatch_results:
        assert dr.error is not None
        assert secret_token not in dr.error
        assert "[REDACTED]" in dr.error

    # SQLite paper position & signal remain cleanly committed despite Telegram failure.
    with StateDB(settings.paper_trading.db_path) as db:
        assert db.get_open_position("trend_breakout_v1", sym) is not None
        assert len(db.list_signals("trend_breakout_v1")) == 1


def test_cli_offline_dry_run_and_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sym = "BTC/USDT:USDT"
    df = _build_btc_long_scenario()
    data_dir = tmp_path / "parquet"
    db_path = tmp_path / "state" / "cli_test.db"
    save_ohlcv(df, data_dir, "okx", sym, "1d")

    cfg_path = tmp_path / "settings.yaml"
    cfg_path.write_text(
        "\n".join(
            [
                "exchange_id: okx",
                "symbols: [BTC/USDT:USDT]",
                "timeframes: [1d]",
                "warmup_bars: 200",
                f"data_dir: {data_dir.as_posix()}",
                "track1a:",
                "  strategy_id: trend_breakout_v1",
                "  timeframe: 1d",
                "  entry_lookback: 10",
                "  atr_sl_mult: 2.0",
                "  macro_ema_period: 20",
                "  exit_mode: donchian_half",
                "  symbols: [BTC/USDT:USDT]",
                "paper_trading:",
                f"  db_path: {db_path.as_posix()}",
                "telegram:",
                "  enabled: false",
            ]
        ),
        encoding="utf-8",
    )

    as_of_str = df["close_time"].iloc[25].strftime("%Y-%m-%dT%H:%M:%SZ")
    rc1 = cli_main(
        ["--config", str(cfg_path), "--env-file", "", "--offline", "--dry-run", "--as-of", as_of_str]
    )
    assert rc1 == 0
    out1 = capsys.readouterr().out
    assert "🟩 LONG · BTC/USDT (1d)" in out1
    assert "opened=1" in out1

    rc_status = cli_main(["--config", str(cfg_path), "--env-file", "", "--status"])
    assert rc_status == 0
    out_status = capsys.readouterr().out
    assert "Paper Portfolio Status: trend_breakout_v1 (1d)" in out_status
    assert "BTC/USDT:USDT" in out_status


def test_telegram_formatter_emojis_compactness_html_and_cp1252_safety() -> None:
    ts = datetime(2026, 12, 5, 0, 0, tzinfo=UTC)

    # 1. LONG & SHORT entries
    long_entry = AlertEvent(
        strategy_id="trend_breakout_v1",
        event_type=AlertEventType.ENTRY_CONFIRMED,
        timestamp_utc=ts,
        timeframe="1d",
        symbol="BTC/USDT:USDT",
        direction="LONG",
        entry_price=95_000.0,
        fill_price=95_019.0,
        fill_source=FILL_SOURCE_NEXT_BAR_OPEN,
        initial_sl=88_000.0,
        risk_usd=100.0,
        risk_pct=0.01,
        notional_usd=1_357.14,
        effective_leverage=0.14,
        open_positions_count=1,
        open_risk_pct=1.0,
    )
    short_entry = long_entry.model_copy(
        update={"symbol": "SOL/USDT:USDT", "direction": "SHORT", "entry_price": 57.56, "fill_price": 57.548, "initial_sl": 73.987}
    )
    long_txt = format_alert_message(long_entry, html_mode=False)
    short_txt = format_alert_message(short_entry, html_mode=False)
    assert long_txt.splitlines()[0] == "🟩 LONG · BTC/USDT (1d)"
    assert short_txt.splitlines()[0] == "🟥 SHORT · SOL/USDT (1d)"
    assert "[PAPER | Track 1A]" in long_txt
    assert ":USDT" not in long_txt and ":USDT" not in short_txt
    assert len(long_txt.splitlines()) <= 6 and len(long_txt) <= 320
    assert len(short_txt.splitlines()) <= 6 and len(short_txt) <= 320

    # Track 2 badge readiness
    t2_entry = long_entry.model_copy(update={"strategy_id": "mwhalekiller_scanner_v1", "timeframe": "4h"})
    assert "[PAPER | Track 2]" in format_alert_message(t2_entry, html_mode=False)

    # 2. Trailing SL update
    trail_ev = AlertEvent(
        strategy_id="trend_breakout_v1",
        event_type=AlertEventType.STOP_TRAILED,
        timestamp_utc=ts,
        timeframe="1d",
        symbol="BTC/USDT:USDT",
        direction="LONG",
        entry_price=95_000.0,
        prev_stop=88_000.0,
        active_stop=92_400.0,
        exit_mode="donchian_half",
        exit_lookback=20,
        locked_r=-0.37,
    )
    trail_txt = format_alert_message(trail_ev, html_mode=False)
    assert trail_txt.splitlines()[0] == "🔄 SL UPDATE · BTC/USDT (1d)"
    assert "🟩 LONG · Entry: 95,000.00" in trail_txt
    assert "88,000.00 → 92,400.00" in trail_txt
    assert len(trail_txt.splitlines()) <= 5 and len(trail_txt) <= 260

    # 3. Exits: win (>0), breakeven (==0 -> ✅), loss (<0 -> ❌)
    win_ev = AlertEvent(
        strategy_id="trend_breakout_v1",
        event_type=AlertEventType.POSITION_CLOSED,
        timestamp_utc=ts,
        timeframe="1d",
        symbol="BTC/USDT:USDT",
        direction="LONG",
        fill_price=95_019.0,
        exit_fill_price=108_500.0,
        exit_reason="DONCHIAN_EXIT",
        hold_hours=312.0,
        net_pnl_usd=182.40,
        r_multiple=1.82,
        realized_equity_usd=10_182.40,
    )
    be_ev = win_ev.model_copy(update={"net_pnl_usd": 0.0, "r_multiple": 0.0})
    loss_ev = win_ev.model_copy(
        update={
            "symbol": "ETH/USDT:USDT",
            "direction": "SHORT",
            "net_pnl_usd": -102.30,
            "r_multiple": -1.02,
            "exit_reason": "INITIAL_SL",
            "hold_hours": 24.0,
            "realized_equity_usd": 9_897.70,
        }
    )
    win_txt = format_alert_message(win_ev, html_mode=False)
    be_txt = format_alert_message(be_ev, html_mode=False)
    loss_txt = format_alert_message(loss_ev, html_mode=False)
    assert win_txt.splitlines()[0] == "✅ CLOSED · BTC/USDT (1d)"
    assert "+$182.40 (+1.82R)" in win_txt
    assert "(13d)" in win_txt
    assert be_txt.splitlines()[0] == "✅ CLOSED · BTC/USDT (1d)"
    assert loss_txt.splitlines()[0] == "❌ CLOSED · ETH/USDT (1d)"
    assert "🟥 SHORT" in loss_txt
    assert "-$102.30 (-1.02R)" in loss_txt
    assert len(win_txt.splitlines()) <= 5 and len(win_txt) <= 280
    assert len(loss_txt.splitlines()) <= 5 and len(loss_txt) <= 280

    # 4. Heartbeat with % vs start equity and compact coin chips
    hb_ev = AlertEvent(
        strategy_id="trend_breakout_v1",
        event_type=AlertEventType.DAILY_HEARTBEAT,
        timestamp_utc=ts,
        timeframe="1d",
        initial_equity_usd=10_000.0,
        realized_equity_usd=10_250.0,
        unrealized_pnl_usd=-12.50,
        drawdown_pct=1.25,
        open_positions_count=2,
        open_positions_summary=[("BTC/USDT:USDT", "LONG"), ("SOL/USDT:USDT", "SHORT")],
        cycle_opened_count=1,
        cycle_trailed_count=1,
        cycle_closed_count=0,
    )
    hb_txt = format_alert_message(hb_ev, html_mode=False)
    assert hb_txt.splitlines()[0] == "📊 HEARTBEAT · Track 1A"
    assert "[PAPER | Track 1A]" in hb_txt
    assert "$10,250.00 (+2.50%)" in hb_txt
    assert "-$12.50" in hb_txt
    assert "🟩 BTC, 🟥 SOL" in hb_txt
    assert len(hb_txt.splitlines()) <= 6 and len(hb_txt) <= 320

    # 5. Standalone WARNING with HTML escaping
    warn_ev = AlertEvent(
        strategy_id="trend_breakout_v1",
        event_type=AlertEventType.WARNING,
        timestamp_utc=ts,
        timeframe="1d",
        symbol="SOL/USDT:USDT",
        warnings=["<gap & stale> bar detected"],
    )
    warn_html = format_alert_message(warn_ev, html_mode=True)
    assert warn_html.splitlines()[0] == "<b>⚠️ WARNING · Track 1A</b>"
    assert "&lt;gap &amp; stale&gt;" in warn_html
    assert "<gap" not in warn_html

    # 6. Windows cp1252 console stream safety (must never raise UnicodeEncodeError)
    raw_bytes = io.BytesIO()
    cp1252_stream = io.TextIOWrapper(raw_bytes, encoding="cp1252", errors="strict")
    notifier = TelegramNotifier(TelegramConfig(enabled=False), output_stream=cp1252_stream)
    res = notifier.send_event(long_entry, dry_run=True)
    assert res.dry_run is True
    assert "BTC/USDT (1d)" in raw_bytes.getvalue().decode("cp1252")

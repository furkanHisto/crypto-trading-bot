"""Stdlib SQLite state store and paper-trading ledger shared across Dual-Track strategies.

Every table is strictly partitioned by ``strategy_id`` so Track 1A (``trend_breakout_v1``)
and future Track 2 (``mwhalekiller_scanner_v1``) never collide on uniqueness constraints,
open positions, trade ledgers, or equity curves.

Key schema-level invariants:
  - ``signals``: ``UNIQUE(strategy_id, symbol, timeframe, signal_bar_close_time_utc)``
    prevents duplicate signal persistence and duplicate entry alerts across restarts/reruns.
  - ``paper_positions``: ``UNIQUE(strategy_id, symbol)`` enforces
    ``max_concurrent_positions_per_symbol = 1`` per ``strategy_id`` across all timeframes.
  - ``paper_trades``: ``UNIQUE(strategy_id, signal_id)`` prevents duplicate trade closes.
  - Explicit ``BEGIN IMMEDIATE`` transactions prevent write races on concurrent cron runs.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Self

SCHEMA_VERSION = 2
PORTFOLIO_SCOPE_SYMBOL = "*"
TELEGRAM_UPDATE_OFFSET_KEY = "telegram_update_offset"

USER_DECISION_UNREVIEWED = "UNREVIEWED"
USER_DECISION_TAKEN = "TAKEN"
USER_DECISION_SKIPPED = "SKIPPED"
VALID_USER_DECISIONS: tuple[str, ...] = (
    USER_DECISION_UNREVIEWED,
    USER_DECISION_TAKEN,
    USER_DECISION_SKIPPED,
)


def _validate_user_decision(value: str) -> str:
    norm = value.strip().upper()
    if norm not in VALID_USER_DECISIONS:
        raise ValueError(
            f"Invalid user_decision '{value}'. Allowed: {list(VALID_USER_DECISIONS)}."
        )
    return norm


def format_utc_iso(dt: datetime) -> str:
    """Serialize a timezone-aware ``datetime`` to canonical UTC ISO-8601 (``Z`` suffix)."""
    if dt.tzinfo is None:
        raise ValueError("Timestamp must be timezone-aware (UTC).")
    utc_dt = dt.astimezone(UTC)
    if utc_dt.microsecond == 0:
        return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_utc_iso(value: str) -> datetime:
    """Parse an ISO-8601 UTC timestamp string back into a UTC-aware ``datetime``."""
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        raise ValueError(f"Stored timestamp is naive (missing timezone): '{value}'")
    return dt.astimezone(UTC)


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class SignalRecord:
    """Persisted closed-candle signal row (idempotent per bar per strategy)."""

    strategy_id: str
    signal_id: str
    symbol: str
    timeframe: str
    signal_bar_close_time_utc: datetime
    direction: str
    close_price: float
    initial_sl: float
    outcome: str
    donchian_level: float | None = None
    atr_14: float | None = None
    macro_regime: int | None = None
    fill_source: str | None = None
    metadata_json: str | None = None
    created_at_utc: datetime | None = None
    setup_type: str | None = None
    priority_rank: int | None = None
    user_decision: str = USER_DECISION_UNREVIEWED
    user_decision_at_utc: datetime | None = None
    telegram_message_id: int | None = None


@dataclass
class PaperPositionRecord:
    """Open paper position row with complete frozen parameters for lossless restart recovery."""

    strategy_id: str
    signal_id: str
    symbol: str
    timeframe: str
    direction: str
    exit_mode: str
    entry_lookback: int
    atr_sl_mult: float
    macro_ema_period: int
    signal_bar_close_time_utc: datetime
    entry_time_utc: datetime
    signal_close_price: float
    entry_price: float  # un-slipped raw entry price
    fill_price: float  # slipped fill price
    fill_source: str
    initial_sl: float
    active_stop: float
    trailing_activated: bool
    highest_high: float | None
    lowest_low: float | None
    equity_at_entry_usd: float
    effective_risk_pct: float
    initial_risk_usd: float
    notional_usd: float
    qty: float
    effective_leverage: float
    leverage_capped: bool
    entry_fee_usd: float
    entry_slippage_usd: float
    last_managed_bar_close_utc: datetime
    accrued_funding_usd: float = 0.0
    funding_events_expected: int = 0
    funding_events_matched: int = 0
    funding_events_missing: int = 0
    opened_at_utc: datetime | None = None
    updated_at_utc: datetime | None = None
    setup_type: str | None = None
    priority_rank: int | None = None
    tp1_price: float | None = None
    tp2_price: float | None = None
    tp1_hit: bool = False
    tp1_time_utc: datetime | None = None
    tp1_qty: float = 0.0
    tp1_fee_usd: float = 0.0
    tp1_realized_equity_delta: float = 0.0
    be_stop_price: float | None = None
    user_decision: str = USER_DECISION_UNREVIEWED
    user_decision_at_utc: datetime | None = None
    telegram_message_id: int | None = None


@dataclass(frozen=True)
class PaperTradeRecord:
    """Closed paper trade ledger row with exact PnL cost breakdown."""

    strategy_id: str
    signal_id: str
    symbol: str
    timeframe: str
    direction: str
    exit_mode: str
    entry_lookback: int
    atr_sl_mult: float
    macro_ema_period: int
    signal_bar_close_time_utc: datetime
    entry_time_utc: datetime
    exit_time_utc: datetime
    hold_hours: float
    signal_close_price: float
    entry_price: float
    fill_price: float
    fill_source: str
    initial_sl: float
    final_stop: float
    raw_exit_price: float
    exit_fill_price: float
    equity_at_entry_usd: float
    effective_risk_pct: float
    initial_risk_usd: float
    notional_usd: float
    qty: float
    effective_leverage: float
    leverage_capped: bool
    exit_reason: str
    gross_pnl_usd: float
    slippage_usd: float
    fees_usd: float
    funding_pnl_usd: float
    net_pnl_usd: float
    r_multiple: float
    equity_after_exit_usd: float
    funding_events_expected: int = 0
    funding_events_matched: int = 0
    funding_events_missing: int = 0
    closed_at_utc: datetime | None = None
    setup_type: str | None = None
    priority_rank: int | None = None
    tp1_price: float | None = None
    tp2_price: float | None = None
    tp1_hit: bool = False
    tp1_time_utc: datetime | None = None
    user_decision: str = USER_DECISION_UNREVIEWED
    user_decision_at_utc: datetime | None = None
    telegram_message_id: int | None = None


@dataclass(frozen=True)
class EquitySnapshotRecord:
    """Isolated equity curve observation per ``strategy_id``."""

    strategy_id: str
    timestamp_utc: datetime
    event_type: str  # 'INIT' | 'EXIT' | 'CYCLE'
    realized_equity_usd: float
    unrealized_pnl_usd: float
    total_equity_usd: float
    peak_realized_equity_usd: float
    drawdown_pct: float
    cumulative_r: float
    open_positions_count: int = 0
    open_risk_usd: float = 0.0
    open_risk_pct: float = 0.0
    symbol: str | None = None
    signal_id: str | None = None
    created_at_utc: datetime | None = None


@dataclass(frozen=True)
class RunnerStateRecord:
    """Last-processed bar cursor and portfolio-level realized equity state."""

    strategy_id: str
    symbol: str  # '*' for portfolio-level state, or CCXT symbol for per-symbol cursor
    timeframe: str
    last_processed_close_time_utc: datetime | None
    realized_equity_usd: float | None = None
    peak_realized_equity_usd: float | None = None
    cumulative_r: float | None = None
    last_run_at_utc: datetime | None = None


_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS signals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        strategy_id TEXT NOT NULL,
        signal_id TEXT NOT NULL,
        symbol TEXT NOT NULL,
        timeframe TEXT NOT NULL,
        signal_bar_close_time_utc TEXT NOT NULL,
        direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
        close_price REAL NOT NULL,
        donchian_level REAL,
        atr_14 REAL,
        initial_sl REAL NOT NULL,
        macro_regime INTEGER,
        outcome TEXT NOT NULL,
        fill_source TEXT,
        metadata_json TEXT,
        created_at_utc TEXT NOT NULL,
        setup_type TEXT,
        priority_rank INTEGER,
        user_decision TEXT NOT NULL DEFAULT 'UNREVIEWED'
            CHECK (user_decision IN ('UNREVIEWED', 'TAKEN', 'SKIPPED')),
        user_decision_at_utc TEXT,
        telegram_message_id INTEGER,
        UNIQUE(strategy_id, symbol, timeframe, signal_bar_close_time_utc)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_signals_strategy_symbol
    ON signals (strategy_id, symbol, signal_bar_close_time_utc)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_signals_strategy_sigid
    ON signals (strategy_id, signal_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS paper_positions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        strategy_id TEXT NOT NULL,
        signal_id TEXT NOT NULL,
        symbol TEXT NOT NULL,
        timeframe TEXT NOT NULL,
        direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
        exit_mode TEXT NOT NULL,
        entry_lookback INTEGER NOT NULL,
        atr_sl_mult REAL NOT NULL,
        macro_ema_period INTEGER NOT NULL,
        signal_bar_close_time_utc TEXT NOT NULL,
        entry_time_utc TEXT NOT NULL,
        signal_close_price REAL NOT NULL,
        entry_price REAL NOT NULL,
        fill_price REAL NOT NULL,
        fill_source TEXT NOT NULL,
        initial_sl REAL NOT NULL,
        active_stop REAL NOT NULL,
        trailing_activated INTEGER NOT NULL DEFAULT 0 CHECK (trailing_activated IN (0, 1)),
        highest_high REAL,
        lowest_low REAL,
        equity_at_entry_usd REAL NOT NULL,
        effective_risk_pct REAL NOT NULL,
        initial_risk_usd REAL NOT NULL,
        notional_usd REAL NOT NULL,
        qty REAL NOT NULL,
        effective_leverage REAL NOT NULL,
        leverage_capped INTEGER NOT NULL DEFAULT 0 CHECK (leverage_capped IN (0, 1)),
        entry_fee_usd REAL NOT NULL,
        entry_slippage_usd REAL NOT NULL,
        accrued_funding_usd REAL NOT NULL DEFAULT 0.0,
        funding_events_expected INTEGER NOT NULL DEFAULT 0,
        funding_events_matched INTEGER NOT NULL DEFAULT 0,
        funding_events_missing INTEGER NOT NULL DEFAULT 0,
        last_managed_bar_close_utc TEXT NOT NULL,
        opened_at_utc TEXT NOT NULL,
        updated_at_utc TEXT NOT NULL,
        setup_type TEXT,
        priority_rank INTEGER,
        tp1_price REAL,
        tp2_price REAL,
        tp1_hit INTEGER NOT NULL DEFAULT 0 CHECK (tp1_hit IN (0, 1)),
        tp1_time_utc TEXT,
        tp1_qty REAL NOT NULL DEFAULT 0.0,
        tp1_fee_usd REAL NOT NULL DEFAULT 0.0,
        tp1_realized_equity_delta REAL NOT NULL DEFAULT 0.0,
        be_stop_price REAL,
        user_decision TEXT NOT NULL DEFAULT 'UNREVIEWED'
            CHECK (user_decision IN ('UNREVIEWED', 'TAKEN', 'SKIPPED')),
        user_decision_at_utc TEXT,
        telegram_message_id INTEGER,
        UNIQUE(strategy_id, symbol),
        UNIQUE(strategy_id, signal_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS paper_trades (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        strategy_id TEXT NOT NULL,
        signal_id TEXT NOT NULL,
        symbol TEXT NOT NULL,
        timeframe TEXT NOT NULL,
        direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
        exit_mode TEXT NOT NULL,
        entry_lookback INTEGER NOT NULL,
        atr_sl_mult REAL NOT NULL,
        macro_ema_period INTEGER NOT NULL,
        signal_bar_close_time_utc TEXT NOT NULL,
        entry_time_utc TEXT NOT NULL,
        exit_time_utc TEXT NOT NULL,
        hold_hours REAL NOT NULL,
        signal_close_price REAL NOT NULL,
        entry_price REAL NOT NULL,
        fill_price REAL NOT NULL,
        fill_source TEXT NOT NULL,
        initial_sl REAL NOT NULL,
        final_stop REAL NOT NULL,
        raw_exit_price REAL NOT NULL,
        exit_fill_price REAL NOT NULL,
        equity_at_entry_usd REAL NOT NULL,
        effective_risk_pct REAL NOT NULL,
        initial_risk_usd REAL NOT NULL,
        notional_usd REAL NOT NULL,
        qty REAL NOT NULL,
        effective_leverage REAL NOT NULL,
        leverage_capped INTEGER NOT NULL DEFAULT 0 CHECK (leverage_capped IN (0, 1)),
        exit_reason TEXT NOT NULL,
        gross_pnl_usd REAL NOT NULL,
        slippage_usd REAL NOT NULL,
        fees_usd REAL NOT NULL,
        funding_pnl_usd REAL NOT NULL,
        net_pnl_usd REAL NOT NULL,
        r_multiple REAL NOT NULL,
        equity_after_exit_usd REAL NOT NULL,
        funding_events_expected INTEGER NOT NULL DEFAULT 0,
        funding_events_matched INTEGER NOT NULL DEFAULT 0,
        funding_events_missing INTEGER NOT NULL DEFAULT 0,
        closed_at_utc TEXT NOT NULL,
        setup_type TEXT,
        priority_rank INTEGER,
        tp1_price REAL,
        tp2_price REAL,
        tp1_hit INTEGER NOT NULL DEFAULT 0 CHECK (tp1_hit IN (0, 1)),
        tp1_time_utc TEXT,
        user_decision TEXT NOT NULL DEFAULT 'UNREVIEWED'
            CHECK (user_decision IN ('UNREVIEWED', 'TAKEN', 'SKIPPED')),
        user_decision_at_utc TEXT,
        telegram_message_id INTEGER,
        UNIQUE(strategy_id, signal_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_paper_trades_strategy_exit
    ON paper_trades (strategy_id, exit_time_utc, id)
    """,
    """
    CREATE TABLE IF NOT EXISTS equity_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        strategy_id TEXT NOT NULL,
        timestamp_utc TEXT NOT NULL,
        event_type TEXT NOT NULL CHECK (event_type IN ('INIT', 'EXIT', 'CYCLE')),
        realized_equity_usd REAL NOT NULL,
        unrealized_pnl_usd REAL NOT NULL DEFAULT 0.0,
        total_equity_usd REAL NOT NULL,
        peak_realized_equity_usd REAL NOT NULL,
        drawdown_pct REAL NOT NULL DEFAULT 0.0,
        cumulative_r REAL NOT NULL DEFAULT 0.0,
        open_positions_count INTEGER NOT NULL DEFAULT 0,
        open_risk_usd REAL NOT NULL DEFAULT 0.0,
        open_risk_pct REAL NOT NULL DEFAULT 0.0,
        symbol TEXT,
        signal_id TEXT,
        created_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_equity_snapshots_strategy_ts
    ON equity_snapshots (strategy_id, timestamp_utc, id)
    """,
    """
    CREATE TABLE IF NOT EXISTS runner_state (
        strategy_id TEXT NOT NULL,
        symbol TEXT NOT NULL,
        timeframe TEXT NOT NULL,
        last_processed_close_time_utc TEXT,
        realized_equity_usd REAL,
        peak_realized_equity_usd REAL,
        cumulative_r REAL,
        last_run_at_utc TEXT NOT NULL,
        PRIMARY KEY (strategy_id, symbol, timeframe)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS kv_state (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at_utc TEXT NOT NULL
    )
    """,
)

_USER_DECISION_COL_SQL = (
    "TEXT NOT NULL DEFAULT 'UNREVIEWED' "
    "CHECK (user_decision IN ('UNREVIEWED', 'TAKEN', 'SKIPPED'))"
)

_V2_MIGRATION_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "signals": (
        ("setup_type", "TEXT"),
        ("priority_rank", "INTEGER"),
        ("user_decision", _USER_DECISION_COL_SQL),
        ("user_decision_at_utc", "TEXT"),
        ("telegram_message_id", "INTEGER"),
    ),
    "paper_positions": (
        ("setup_type", "TEXT"),
        ("priority_rank", "INTEGER"),
        ("tp1_price", "REAL"),
        ("tp2_price", "REAL"),
        ("tp1_hit", "INTEGER NOT NULL DEFAULT 0 CHECK (tp1_hit IN (0, 1))"),
        ("tp1_time_utc", "TEXT"),
        ("tp1_qty", "REAL NOT NULL DEFAULT 0.0"),
        ("tp1_fee_usd", "REAL NOT NULL DEFAULT 0.0"),
        ("tp1_realized_equity_delta", "REAL NOT NULL DEFAULT 0.0"),
        ("be_stop_price", "REAL"),
        ("user_decision", _USER_DECISION_COL_SQL),
        ("user_decision_at_utc", "TEXT"),
        ("telegram_message_id", "INTEGER"),
    ),
    "paper_trades": (
        ("setup_type", "TEXT"),
        ("priority_rank", "INTEGER"),
        ("tp1_price", "REAL"),
        ("tp2_price", "REAL"),
        ("tp1_hit", "INTEGER NOT NULL DEFAULT 0 CHECK (tp1_hit IN (0, 1))"),
        ("tp1_time_utc", "TEXT"),
        ("user_decision", _USER_DECISION_COL_SQL),
        ("user_decision_at_utc", "TEXT"),
        ("telegram_message_id", "INTEGER"),
    ),
}


def _ensure_v2_columns(conn: sqlite3.Connection) -> None:
    """Losslessly add Phase 5B (v2) columns onto existing v1 tables."""
    for table, col_defs in _V2_MIGRATION_COLUMNS.items():
        existing_cols = {
            str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        for col_name, col_sql in col_defs:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_sql}")


class StateDB:
    """Explicit-transaction stdlib SQLite ledger for Dual-Track paper trading."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        busy_timeout_ms: int = 5_000,
    ) -> None:
        raw_path = str(db_path)
        self._is_memory = raw_path == ":memory:"
        self.db_path = Path(db_path) if not self._is_memory else Path(":memory:")
        self.busy_timeout_ms = int(busy_timeout_ms)
        if not self._is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

        # isolation_level=None keeps sqlite3 in autocommit so explicit BEGIN IMMEDIATE
        # transactions are always deterministic and never masked by implicit DML begins.
        self._conn = sqlite3.connect(
            raw_path,
            timeout=max(0.1, self.busy_timeout_ms / 1_000.0),
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._tx_depth = 0
        self._closed = False

        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        if not self._is_memory:
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")

        self.initialize_schema()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            self._conn.close()
            self._closed = True

    @property
    def connection(self) -> sqlite3.Connection:
        if self._closed:
            raise RuntimeError("StateDB connection is already closed.")
        return self._conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute a block inside an explicit ``BEGIN IMMEDIATE`` transaction (or savepoint)."""
        conn = self.connection
        if self._tx_depth == 0:
            conn.execute("BEGIN IMMEDIATE")
            self._tx_depth = 1
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                self._tx_depth = 0
        else:
            sp_name = f"sp_{self._tx_depth}"
            conn.execute(f"SAVEPOINT {sp_name}")
            self._tx_depth += 1
            try:
                yield conn
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            except BaseException:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                raise
            finally:
                self._tx_depth -= 1

    def initialize_schema(self) -> None:
        """Create/migrate all tables and indexes idempotently and set ``PRAGMA user_version``."""
        with self.transaction() as conn:
            version_row = conn.execute("PRAGMA user_version").fetchone()
            current_ver = int(version_row[0]) if version_row is not None else 0
            if current_ver > SCHEMA_VERSION:
                raise RuntimeError(
                    f"SQLite schema user_version={current_ver} is newer than supported "
                    f"version {SCHEMA_VERSION}."
                )
            for stmt in _SCHEMA_STATEMENTS:
                conn.execute(stmt)
            if current_ver < 2:
                _ensure_v2_columns(conn)
            if current_ver != SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def schema_version(self) -> int:
        row = self.connection.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row is not None else 0

    # ------------------------------------------------------------------
    # Runner state & portfolio bootstrap
    # ------------------------------------------------------------------

    def bootstrap_strategy(
        self,
        *,
        strategy_id: str,
        timeframe: str,
        initial_equity_usd: float,
        timestamp_utc: datetime,
    ) -> RunnerStateRecord:
        """Idempotently initialize portfolio state and ``INIT`` snapshot for ``strategy_id``."""
        if initial_equity_usd <= 0.0:
            raise ValueError("initial_equity_usd must be > 0.")
        tf_norm = timeframe.strip().lower()
        with self.transaction():
            existing = self.get_runner_state(strategy_id, PORTFOLIO_SCOPE_SYMBOL, tf_norm)
            if existing is not None:
                return existing
            state = RunnerStateRecord(
                strategy_id=strategy_id,
                symbol=PORTFOLIO_SCOPE_SYMBOL,
                timeframe=tf_norm,
                last_processed_close_time_utc=None,
                realized_equity_usd=float(initial_equity_usd),
                peak_realized_equity_usd=float(initial_equity_usd),
                cumulative_r=0.0,
                last_run_at_utc=timestamp_utc,
            )
            self.upsert_runner_state(state)
            self.insert_equity_snapshot(
                EquitySnapshotRecord(
                    strategy_id=strategy_id,
                    timestamp_utc=timestamp_utc,
                    event_type="INIT",
                    realized_equity_usd=float(initial_equity_usd),
                    unrealized_pnl_usd=0.0,
                    total_equity_usd=float(initial_equity_usd),
                    peak_realized_equity_usd=float(initial_equity_usd),
                    drawdown_pct=0.0,
                    cumulative_r=0.0,
                    open_positions_count=0,
                    open_risk_usd=0.0,
                    open_risk_pct=0.0,
                    created_at_utc=timestamp_utc,
                )
            )
            return state

    def get_runner_state(
        self,
        strategy_id: str,
        symbol: str,
        timeframe: str,
    ) -> RunnerStateRecord | None:
        row = self.connection.execute(
            """
            SELECT * FROM runner_state
            WHERE strategy_id = ? AND symbol = ? AND timeframe = ?
            """,
            (strategy_id, symbol, timeframe.strip().lower()),
        ).fetchone()
        if row is None:
            return None
        return _row_to_runner_state(row)

    def upsert_runner_state(self, record: RunnerStateRecord) -> None:
        last_close = (
            format_utc_iso(record.last_processed_close_time_utc)
            if record.last_processed_close_time_utc is not None
            else None
        )
        last_run = format_utc_iso(record.last_run_at_utc or _utc_now())
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO runner_state (
                    strategy_id, symbol, timeframe,
                    last_processed_close_time_utc,
                    realized_equity_usd, peak_realized_equity_usd, cumulative_r,
                    last_run_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(strategy_id, symbol, timeframe) DO UPDATE SET
                    last_processed_close_time_utc = excluded.last_processed_close_time_utc,
                    realized_equity_usd = excluded.realized_equity_usd,
                    peak_realized_equity_usd = excluded.peak_realized_equity_usd,
                    cumulative_r = excluded.cumulative_r,
                    last_run_at_utc = excluded.last_run_at_utc
                """,
                (
                    record.strategy_id,
                    record.symbol,
                    record.timeframe.strip().lower(),
                    last_close,
                    record.realized_equity_usd,
                    record.peak_realized_equity_usd,
                    record.cumulative_r,
                    last_run,
                ),
            )

    # ------------------------------------------------------------------
    # Signals (idempotent closed-candle journal)
    # ------------------------------------------------------------------

    def signal_exists(
        self,
        strategy_id: str,
        symbol: str,
        timeframe: str,
        signal_bar_close_time_utc: datetime,
    ) -> bool:
        row = self.connection.execute(
            """
            SELECT 1 FROM signals
            WHERE strategy_id = ? AND symbol = ? AND timeframe = ?
              AND signal_bar_close_time_utc = ?
            LIMIT 1
            """,
            (
                strategy_id,
                symbol,
                timeframe.strip().lower(),
                format_utc_iso(signal_bar_close_time_utc),
            ),
        ).fetchone()
        return row is not None

    def insert_signal(
        self,
        record: SignalRecord,
        *,
        ignore_duplicate: bool = False,
    ) -> bool:
        """Insert a signal row.

        When ``ignore_duplicate=True``, returns ``False`` if the unique
        ``(strategy_id, symbol, timeframe, signal_bar_close_time_utc)`` key already exists.
        When ``ignore_duplicate=False``, raises ``sqlite3.IntegrityError`` on conflict.
        """
        verb = "INSERT OR IGNORE" if ignore_duplicate else "INSERT"
        created_iso = format_utc_iso(record.created_at_utc or _utc_now())
        decision = _validate_user_decision(record.user_decision)
        decision_iso = (
            format_utc_iso(record.user_decision_at_utc)
            if record.user_decision_at_utc is not None
            else None
        )
        with self.transaction() as conn:
            cur = conn.execute(
                f"""
                {verb} INTO signals (
                    strategy_id, signal_id, symbol, timeframe,
                    signal_bar_close_time_utc, direction,
                    close_price, donchian_level, atr_14, initial_sl,
                    macro_regime, outcome, fill_source, metadata_json, created_at_utc,
                    setup_type, priority_rank, user_decision, user_decision_at_utc,
                    telegram_message_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.strategy_id,
                    record.signal_id,
                    record.symbol,
                    record.timeframe.strip().lower(),
                    format_utc_iso(record.signal_bar_close_time_utc),
                    record.direction,
                    float(record.close_price),
                    float(record.donchian_level) if record.donchian_level is not None else None,
                    float(record.atr_14) if record.atr_14 is not None else None,
                    float(record.initial_sl),
                    int(record.macro_regime) if record.macro_regime is not None else None,
                    record.outcome,
                    record.fill_source,
                    record.metadata_json,
                    created_iso,
                    record.setup_type,
                    int(record.priority_rank) if record.priority_rank is not None else None,
                    decision,
                    decision_iso,
                    (
                        int(record.telegram_message_id)
                        if record.telegram_message_id is not None
                        else None
                    ),
                ),
            )
            return cur.rowcount == 1

    def list_signals(
        self,
        strategy_id: str,
        *,
        limit: int | None = None,
    ) -> list[SignalRecord]:
        sql = """
            SELECT * FROM signals
            WHERE strategy_id = ?
            ORDER BY signal_bar_close_time_utc ASC, id ASC
        """
        params: list[Any] = [strategy_id]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self.connection.execute(sql, params).fetchall()
        return [_row_to_signal(r) for r in rows]

    # ------------------------------------------------------------------
    # Open paper positions — UNIQUE(strategy_id, symbol)
    # ------------------------------------------------------------------

    def list_open_positions(self, strategy_id: str) -> list[PaperPositionRecord]:
        rows = self.connection.execute(
            """
            SELECT * FROM paper_positions
            WHERE strategy_id = ?
            ORDER BY symbol ASC
            """,
            (strategy_id,),
        ).fetchall()
        return [_row_to_position(r) for r in rows]

    def get_open_position(
        self,
        strategy_id: str,
        symbol: str,
    ) -> PaperPositionRecord | None:
        row = self.connection.execute(
            """
            SELECT * FROM paper_positions
            WHERE strategy_id = ? AND symbol = ?
            """,
            (strategy_id, symbol),
        ).fetchone()
        if row is None:
            return None
        return _row_to_position(row)

    def insert_open_position(self, record: PaperPositionRecord) -> None:
        now_iso = format_utc_iso(_utc_now())
        opened_iso = (
            format_utc_iso(record.opened_at_utc) if record.opened_at_utc is not None else now_iso
        )
        updated_iso = (
            format_utc_iso(record.updated_at_utc) if record.updated_at_utc is not None else now_iso
        )
        decision = _validate_user_decision(record.user_decision)
        decision_iso = (
            format_utc_iso(record.user_decision_at_utc)
            if record.user_decision_at_utc is not None
            else None
        )
        tp1_iso = format_utc_iso(record.tp1_time_utc) if record.tp1_time_utc is not None else None
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO paper_positions (
                    strategy_id, signal_id, symbol, timeframe, direction,
                    exit_mode, entry_lookback, atr_sl_mult, macro_ema_period,
                    signal_bar_close_time_utc, entry_time_utc,
                    signal_close_price, entry_price, fill_price, fill_source,
                    initial_sl, active_stop, trailing_activated,
                    highest_high, lowest_low,
                    equity_at_entry_usd, effective_risk_pct, initial_risk_usd,
                    notional_usd, qty, effective_leverage, leverage_capped,
                    entry_fee_usd, entry_slippage_usd,
                    accrued_funding_usd, funding_events_expected,
                    funding_events_matched, funding_events_missing,
                    last_managed_bar_close_utc, opened_at_utc, updated_at_utc,
                    setup_type, priority_rank, tp1_price, tp2_price,
                    tp1_hit, tp1_time_utc, tp1_qty, tp1_fee_usd,
                    tp1_realized_equity_delta, be_stop_price,
                    user_decision, user_decision_at_utc, telegram_message_id
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?,
                    ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?,
                    ?, ?, ?
                )
                """,
                (
                    record.strategy_id,
                    record.signal_id,
                    record.symbol,
                    record.timeframe.strip().lower(),
                    record.direction,
                    record.exit_mode,
                    int(record.entry_lookback),
                    float(record.atr_sl_mult),
                    int(record.macro_ema_period),
                    format_utc_iso(record.signal_bar_close_time_utc),
                    format_utc_iso(record.entry_time_utc),
                    float(record.signal_close_price),
                    float(record.entry_price),
                    float(record.fill_price),
                    record.fill_source,
                    float(record.initial_sl),
                    float(record.active_stop),
                    1 if record.trailing_activated else 0,
                    float(record.highest_high) if record.highest_high is not None else None,
                    float(record.lowest_low) if record.lowest_low is not None else None,
                    float(record.equity_at_entry_usd),
                    float(record.effective_risk_pct),
                    float(record.initial_risk_usd),
                    float(record.notional_usd),
                    float(record.qty),
                    float(record.effective_leverage),
                    1 if record.leverage_capped else 0,
                    float(record.entry_fee_usd),
                    float(record.entry_slippage_usd),
                    float(record.accrued_funding_usd),
                    int(record.funding_events_expected),
                    int(record.funding_events_matched),
                    int(record.funding_events_missing),
                    format_utc_iso(record.last_managed_bar_close_utc),
                    opened_iso,
                    updated_iso,
                    record.setup_type,
                    int(record.priority_rank) if record.priority_rank is not None else None,
                    float(record.tp1_price) if record.tp1_price is not None else None,
                    float(record.tp2_price) if record.tp2_price is not None else None,
                    1 if record.tp1_hit else 0,
                    tp1_iso,
                    float(record.tp1_qty),
                    float(record.tp1_fee_usd),
                    float(record.tp1_realized_equity_delta),
                    float(record.be_stop_price) if record.be_stop_price is not None else None,
                    decision,
                    decision_iso,
                    (
                        int(record.telegram_message_id)
                        if record.telegram_message_id is not None
                        else None
                    ),
                ),
            )

    def update_open_position(self, record: PaperPositionRecord) -> None:
        updated_iso = format_utc_iso(record.updated_at_utc or _utc_now())
        tp1_iso = format_utc_iso(record.tp1_time_utc) if record.tp1_time_utc is not None else None
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE paper_positions
                SET active_stop = ?,
                    trailing_activated = ?,
                    highest_high = ?,
                    lowest_low = ?,
                    accrued_funding_usd = ?,
                    funding_events_expected = ?,
                    funding_events_matched = ?,
                    funding_events_missing = ?,
                    last_managed_bar_close_utc = ?,
                    tp1_hit = ?,
                    tp1_time_utc = ?,
                    tp1_qty = ?,
                    tp1_fee_usd = ?,
                    tp1_realized_equity_delta = ?,
                    be_stop_price = ?,
                    updated_at_utc = ?
                WHERE strategy_id = ? AND symbol = ? AND signal_id = ?
                """,
                (
                    float(record.active_stop),
                    1 if record.trailing_activated else 0,
                    float(record.highest_high) if record.highest_high is not None else None,
                    float(record.lowest_low) if record.lowest_low is not None else None,
                    float(record.accrued_funding_usd),
                    int(record.funding_events_expected),
                    int(record.funding_events_matched),
                    int(record.funding_events_missing),
                    format_utc_iso(record.last_managed_bar_close_utc),
                    1 if record.tp1_hit else 0,
                    tp1_iso,
                    float(record.tp1_qty),
                    float(record.tp1_fee_usd),
                    float(record.tp1_realized_equity_delta),
                    float(record.be_stop_price) if record.be_stop_price is not None else None,
                    updated_iso,
                    record.strategy_id,
                    record.symbol,
                    record.signal_id,
                ),
            )
            if cur.rowcount != 1:
                raise RuntimeError(
                    f"Expected 1 open position row for ({record.strategy_id}, {record.symbol}, "
                    f"{record.signal_id}), updated {cur.rowcount}."
                )

    def _insert_trade_row(
        self,
        conn: sqlite3.Connection,
        trade: PaperTradeRecord,
        closed_iso: str,
    ) -> None:
        decision = _validate_user_decision(trade.user_decision)
        decision_iso = (
            format_utc_iso(trade.user_decision_at_utc)
            if trade.user_decision_at_utc is not None
            else None
        )
        tp1_iso = format_utc_iso(trade.tp1_time_utc) if trade.tp1_time_utc is not None else None
        conn.execute(
            """
            INSERT INTO paper_trades (
                strategy_id, signal_id, symbol, timeframe, direction,
                exit_mode, entry_lookback, atr_sl_mult, macro_ema_period,
                signal_bar_close_time_utc, entry_time_utc, exit_time_utc, hold_hours,
                signal_close_price, entry_price, fill_price, fill_source,
                initial_sl, final_stop, raw_exit_price, exit_fill_price,
                equity_at_entry_usd, effective_risk_pct, initial_risk_usd,
                notional_usd, qty, effective_leverage, leverage_capped,
                exit_reason, gross_pnl_usd, slippage_usd, fees_usd,
                funding_pnl_usd, net_pnl_usd, r_multiple, equity_after_exit_usd,
                funding_events_expected, funding_events_matched, funding_events_missing,
                closed_at_utc,
                setup_type, priority_rank, tp1_price, tp2_price,
                tp1_hit, tp1_time_utc, user_decision, user_decision_at_utc,
                telegram_message_id
            ) VALUES (
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?
            )
            """,
            (
                trade.strategy_id,
                trade.signal_id,
                trade.symbol,
                trade.timeframe.strip().lower(),
                trade.direction,
                trade.exit_mode,
                int(trade.entry_lookback),
                float(trade.atr_sl_mult),
                int(trade.macro_ema_period),
                format_utc_iso(trade.signal_bar_close_time_utc),
                format_utc_iso(trade.entry_time_utc),
                format_utc_iso(trade.exit_time_utc),
                float(trade.hold_hours),
                float(trade.signal_close_price),
                float(trade.entry_price),
                float(trade.fill_price),
                trade.fill_source,
                float(trade.initial_sl),
                float(trade.final_stop),
                float(trade.raw_exit_price),
                float(trade.exit_fill_price),
                float(trade.equity_at_entry_usd),
                float(trade.effective_risk_pct),
                float(trade.initial_risk_usd),
                float(trade.notional_usd),
                float(trade.qty),
                float(trade.effective_leverage),
                1 if trade.leverage_capped else 0,
                trade.exit_reason,
                float(trade.gross_pnl_usd),
                float(trade.slippage_usd),
                float(trade.fees_usd),
                float(trade.funding_pnl_usd),
                float(trade.net_pnl_usd),
                float(trade.r_multiple),
                float(trade.equity_after_exit_usd),
                int(trade.funding_events_expected),
                int(trade.funding_events_matched),
                int(trade.funding_events_missing),
                closed_iso,
                trade.setup_type,
                int(trade.priority_rank) if trade.priority_rank is not None else None,
                float(trade.tp1_price) if trade.tp1_price is not None else None,
                float(trade.tp2_price) if trade.tp2_price is not None else None,
                1 if trade.tp1_hit else 0,
                tp1_iso,
                decision,
                decision_iso,
                (
                    int(trade.telegram_message_id)
                    if trade.telegram_message_id is not None
                    else None
                ),
            ),
        )

    def close_position_to_trade(self, trade: PaperTradeRecord) -> None:
        """Atomically delete an open position and record its immutable closed trade row."""
        closed_iso = format_utc_iso(trade.closed_at_utc or _utc_now())
        with self.transaction() as conn:
            del_cur = conn.execute(
                """
                DELETE FROM paper_positions
                WHERE strategy_id = ? AND symbol = ? AND signal_id = ?
                """,
                (trade.strategy_id, trade.symbol, trade.signal_id),
            )
            if del_cur.rowcount != 1:
                raise RuntimeError(
                    f"Cannot close missing open position ({trade.strategy_id}, {trade.symbol}, "
                    f"{trade.signal_id}); deleted {del_cur.rowcount} row(s)."
                )
            self._insert_trade_row(conn, trade, closed_iso)

    def insert_trade(self, trade: PaperTradeRecord) -> None:
        """Directly insert a closed trade row (useful for imports and isolation tests)."""
        closed_iso = format_utc_iso(trade.closed_at_utc or _utc_now())
        with self.transaction() as conn:
            self._insert_trade_row(conn, trade, closed_iso)

    def list_trades(
        self,
        strategy_id: str,
        *,
        limit: int | None = None,
        descending: bool = False,
    ) -> list[PaperTradeRecord]:
        order = "DESC" if descending else "ASC"
        sql = f"""
            SELECT * FROM paper_trades
            WHERE strategy_id = ?
            ORDER BY exit_time_utc {order}, id {order}
        """
        params: list[Any] = [strategy_id]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self.connection.execute(sql, params).fetchall()
        return [_row_to_trade(r) for r in rows]

    # ------------------------------------------------------------------
    # Equity snapshots (isolated per strategy_id)
    # ------------------------------------------------------------------

    def insert_equity_snapshot(self, record: EquitySnapshotRecord) -> None:
        created_iso = format_utc_iso(record.created_at_utc or _utc_now())
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO equity_snapshots (
                    strategy_id, timestamp_utc, event_type,
                    realized_equity_usd, unrealized_pnl_usd, total_equity_usd,
                    peak_realized_equity_usd, drawdown_pct, cumulative_r,
                    open_positions_count, open_risk_usd, open_risk_pct,
                    symbol, signal_id, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.strategy_id,
                    format_utc_iso(record.timestamp_utc),
                    record.event_type,
                    float(record.realized_equity_usd),
                    float(record.unrealized_pnl_usd),
                    float(record.total_equity_usd),
                    float(record.peak_realized_equity_usd),
                    float(record.drawdown_pct),
                    float(record.cumulative_r),
                    int(record.open_positions_count),
                    float(record.open_risk_usd),
                    float(record.open_risk_pct),
                    record.symbol,
                    record.signal_id,
                    created_iso,
                ),
            )

    def list_equity_snapshots(
        self,
        strategy_id: str,
        *,
        limit: int | None = None,
    ) -> list[EquitySnapshotRecord]:
        sql = """
            SELECT * FROM equity_snapshots
            WHERE strategy_id = ?
            ORDER BY timestamp_utc ASC, id ASC
        """
        params: list[Any] = [strategy_id]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self.connection.execute(sql, params).fetchall()
        return [_row_to_equity_snapshot(r) for r in rows]

    # ------------------------------------------------------------------
    # Key-value state & Phase 5B human review tagging (TAKEN / SKIPPED)
    # ------------------------------------------------------------------

    def get_kv(self, key: str) -> str | None:
        row = self.connection.execute(
            "SELECT value FROM kv_state WHERE key = ?",
            (key,),
        ).fetchone()
        return str(row["value"]) if row is not None else None

    def set_kv(
        self,
        key: str,
        value: str,
        *,
        updated_at_utc: datetime | None = None,
    ) -> None:
        ts_iso = format_utc_iso(updated_at_utc or _utc_now())
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO kv_state (key, value, updated_at_utc)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (key, str(value), ts_iso),
            )

    def get_telegram_update_offset(self) -> int | None:
        raw = self.get_kv(TELEGRAM_UPDATE_OFFSET_KEY)
        if raw is None:
            return None
        return int(raw)

    def set_telegram_update_offset(
        self,
        offset: int,
        *,
        updated_at_utc: datetime | None = None,
    ) -> None:
        self.set_kv(TELEGRAM_UPDATE_OFFSET_KEY, str(int(offset)), updated_at_utc=updated_at_utc)

    def set_signal_telegram_message_id(
        self,
        strategy_id: str,
        signal_id: str,
        message_id: int,
    ) -> int:
        """Persist ``telegram_message_id`` on matching signal/position/trade rows."""
        msg_id = int(message_id)
        with self.transaction() as conn:
            total = 0
            for table in ("signals", "paper_positions", "paper_trades"):
                cur = conn.execute(
                    f"""
                    UPDATE {table}
                    SET telegram_message_id = ?
                    WHERE strategy_id = ? AND signal_id = ?
                    """,
                    (msg_id, strategy_id, signal_id),
                )
                total += cur.rowcount
            return total

    def set_signal_user_decision(
        self,
        strategy_id: str,
        signal_id: str,
        decision: str,
        *,
        decided_at_utc: datetime | None = None,
    ) -> bool:
        """Atomically update optional ``user_decision`` across signals, positions, and trades."""
        norm = _validate_user_decision(decision)
        ts_iso = format_utc_iso(decided_at_utc or _utc_now())
        with self.transaction() as conn:
            total = 0
            for table in ("signals", "paper_positions", "paper_trades"):
                cur = conn.execute(
                    f"""
                    UPDATE {table}
                    SET user_decision = ?, user_decision_at_utc = ?
                    WHERE strategy_id = ? AND signal_id = ?
                    """,
                    (norm, ts_iso, strategy_id, signal_id),
                )
                total += cur.rowcount
            return total > 0

    def get_review_breakdown(self, strategy_id: str) -> dict[str, dict[str, Any]]:
        """Return independent performance metrics for ALL vs TAKEN vs SKIPPED vs UNREVIEWED."""
        all_signals = self.list_signals(strategy_id)
        open_positions = self.list_open_positions(strategy_id)
        all_trades = self.list_trades(strategy_id)

        def _summarize(
            sigs: list[SignalRecord],
            opens: list[PaperPositionRecord],
            trades: list[PaperTradeRecord],
        ) -> dict[str, Any]:
            wins = [t.net_pnl_usd for t in trades if t.net_pnl_usd > 0.0]
            losses = [t.net_pnl_usd for t in trades if t.net_pnl_usd < 0.0]
            gross_wins = sum(wins)
            gross_losses = abs(sum(losses))
            pf: float | None = (
                (gross_wins / gross_losses)
                if gross_losses > 0.0
                else (None if gross_wins > 0.0 else 0.0)
            )
            net_pnl = sum(t.net_pnl_usd for t in trades)
            total_r = sum(t.r_multiple for t in trades)
            avg_r = (total_r / len(trades)) if trades else 0.0
            win_rate = (len(wins) / len(trades)) if trades else 0.0
            return {
                "signals_count": len(sigs),
                "open_count": len(opens),
                "closed_count": len(trades),
                "wins": len(wins),
                "losses": len(losses),
                "win_rate": win_rate,
                "profit_factor": pf,
                "net_pnl_usd": net_pnl,
                "total_r": total_r,
                "avg_r": avg_r,
            }

        filled_signals = [s for s in all_signals if s.outcome == "FILLED"]
        result: dict[str, dict[str, Any]] = {
            "ALL": _summarize(filled_signals, open_positions, all_trades)
        }
        for bucket in VALID_USER_DECISIONS:
            result[bucket] = _summarize(
                [s for s in filled_signals if s.user_decision == bucket],
                [p for p in open_positions if p.user_decision == bucket],
                [t for t in all_trades if t.user_decision == bucket],
            )
        return result

    # ------------------------------------------------------------------
    # Read-only portfolio summary for CLI --status
    # ------------------------------------------------------------------

    def get_portfolio_summary(
        self,
        strategy_id: str,
        timeframe: str,
        *,
        initial_equity_fallback: float = 10_000.0,
        recent_trades_limit: int = 10,
    ) -> dict[str, Any]:
        """Return a strictly ``strategy_id``-scoped portfolio overview dictionary."""
        tf_norm = timeframe.strip().lower()
        state = self.get_runner_state(strategy_id, PORTFOLIO_SCOPE_SYMBOL, tf_norm)
        open_positions = self.list_open_positions(strategy_id)
        all_trades = self.list_trades(strategy_id)
        recent_trades = self.list_trades(strategy_id, limit=recent_trades_limit, descending=True)

        realized_eq = (
            float(state.realized_equity_usd)
            if state is not None and state.realized_equity_usd is not None
            else float(initial_equity_fallback)
        )
        peak_eq = (
            float(state.peak_realized_equity_usd)
            if state is not None and state.peak_realized_equity_usd is not None
            else realized_eq
        )
        cum_r = (
            float(state.cumulative_r)
            if state is not None and state.cumulative_r is not None
            else 0.0
        )
        dd_pct = ((peak_eq - realized_eq) / peak_eq * 100.0) if peak_eq > 0.0 else 0.0
        open_risk_usd = sum(p.initial_risk_usd for p in open_positions)
        open_risk_pct = (open_risk_usd / realized_eq * 100.0) if realized_eq > 0.0 else 0.0
        total_notional_usd = sum(p.notional_usd for p in open_positions)

        wins = [t.net_pnl_usd for t in all_trades if t.net_pnl_usd > 0.0]
        losses = [t.net_pnl_usd for t in all_trades if t.net_pnl_usd < 0.0]
        gross_wins = sum(wins)
        gross_losses = abs(sum(losses))
        profit_factor: float | None = (
            (gross_wins / gross_losses)
            if gross_losses > 0.0
            else (None if gross_wins > 0.0 else 0.0)
        )
        win_rate = (len(wins) / len(all_trades)) if all_trades else 0.0
        net_pnl_usd = sum(t.net_pnl_usd for t in all_trades)
        total_fees_usd = sum(t.fees_usd for t in all_trades)
        total_slippage_usd = sum(t.slippage_usd for t in all_trades)
        total_funding_usd = sum(t.funding_pnl_usd for t in all_trades)

        sig_count_row = self.connection.execute(
            "SELECT COUNT(*) FROM signals WHERE strategy_id = ?",
            (strategy_id,),
        ).fetchone()
        signal_count = int(sig_count_row[0]) if sig_count_row is not None else 0

        return {
            "strategy_id": strategy_id,
            "timeframe": tf_norm,
            "initialized": state is not None,
            "last_processed_close_time_utc": (
                state.last_processed_close_time_utc if state is not None else None
            ),
            "last_run_at_utc": state.last_run_at_utc if state is not None else None,
            "realized_equity_usd": realized_eq,
            "peak_realized_equity_usd": peak_eq,
            "drawdown_pct": max(0.0, dd_pct),
            "cumulative_r": cum_r,
            "open_positions_count": len(open_positions),
            "open_positions": open_positions,
            "open_risk_usd": open_risk_usd,
            "open_risk_pct": open_risk_pct,
            "open_notional_usd": total_notional_usd,
            "closed_trades_count": len(all_trades),
            "win_rate": win_rate,
            "profit_factor": profit_factor,
            "net_pnl_usd": net_pnl_usd,
            "total_fees_usd": total_fees_usd,
            "total_slippage_usd": total_slippage_usd,
            "total_funding_usd": total_funding_usd,
            "signals_logged_count": signal_count,
            "recent_trades": recent_trades,
        }


def _row_to_signal(row: sqlite3.Row) -> SignalRecord:
    return SignalRecord(
        strategy_id=str(row["strategy_id"]),
        signal_id=str(row["signal_id"]),
        symbol=str(row["symbol"]),
        timeframe=str(row["timeframe"]),
        signal_bar_close_time_utc=parse_utc_iso(str(row["signal_bar_close_time_utc"])),
        direction=str(row["direction"]),
        close_price=float(row["close_price"]),
        donchian_level=(
            float(row["donchian_level"]) if row["donchian_level"] is not None else None
        ),
        atr_14=float(row["atr_14"]) if row["atr_14"] is not None else None,
        initial_sl=float(row["initial_sl"]),
        macro_regime=int(row["macro_regime"]) if row["macro_regime"] is not None else None,
        outcome=str(row["outcome"]),
        fill_source=str(row["fill_source"]) if row["fill_source"] is not None else None,
        metadata_json=str(row["metadata_json"]) if row["metadata_json"] is not None else None,
        created_at_utc=parse_utc_iso(str(row["created_at_utc"])),
        setup_type=str(row["setup_type"]) if row["setup_type"] is not None else None,
        priority_rank=int(row["priority_rank"]) if row["priority_rank"] is not None else None,
        user_decision=str(row["user_decision"] or USER_DECISION_UNREVIEWED),
        user_decision_at_utc=(
            parse_utc_iso(str(row["user_decision_at_utc"]))
            if row["user_decision_at_utc"] is not None
            else None
        ),
        telegram_message_id=(
            int(row["telegram_message_id"]) if row["telegram_message_id"] is not None else None
        ),
    )


def _row_to_position(row: sqlite3.Row) -> PaperPositionRecord:
    return PaperPositionRecord(
        strategy_id=str(row["strategy_id"]),
        signal_id=str(row["signal_id"]),
        symbol=str(row["symbol"]),
        timeframe=str(row["timeframe"]),
        direction=str(row["direction"]),
        exit_mode=str(row["exit_mode"]),
        entry_lookback=int(row["entry_lookback"]),
        atr_sl_mult=float(row["atr_sl_mult"]),
        macro_ema_period=int(row["macro_ema_period"]),
        signal_bar_close_time_utc=parse_utc_iso(str(row["signal_bar_close_time_utc"])),
        entry_time_utc=parse_utc_iso(str(row["entry_time_utc"])),
        signal_close_price=float(row["signal_close_price"]),
        entry_price=float(row["entry_price"]),
        fill_price=float(row["fill_price"]),
        fill_source=str(row["fill_source"]),
        initial_sl=float(row["initial_sl"]),
        active_stop=float(row["active_stop"]),
        trailing_activated=bool(int(row["trailing_activated"])),
        highest_high=float(row["highest_high"]) if row["highest_high"] is not None else None,
        lowest_low=float(row["lowest_low"]) if row["lowest_low"] is not None else None,
        equity_at_entry_usd=float(row["equity_at_entry_usd"]),
        effective_risk_pct=float(row["effective_risk_pct"]),
        initial_risk_usd=float(row["initial_risk_usd"]),
        notional_usd=float(row["notional_usd"]),
        qty=float(row["qty"]),
        effective_leverage=float(row["effective_leverage"]),
        leverage_capped=bool(int(row["leverage_capped"])),
        entry_fee_usd=float(row["entry_fee_usd"]),
        entry_slippage_usd=float(row["entry_slippage_usd"]),
        accrued_funding_usd=float(row["accrued_funding_usd"]),
        funding_events_expected=int(row["funding_events_expected"]),
        funding_events_matched=int(row["funding_events_matched"]),
        funding_events_missing=int(row["funding_events_missing"]),
        last_managed_bar_close_utc=parse_utc_iso(str(row["last_managed_bar_close_utc"])),
        opened_at_utc=parse_utc_iso(str(row["opened_at_utc"])),
        updated_at_utc=parse_utc_iso(str(row["updated_at_utc"])),
        setup_type=str(row["setup_type"]) if row["setup_type"] is not None else None,
        priority_rank=int(row["priority_rank"]) if row["priority_rank"] is not None else None,
        tp1_price=float(row["tp1_price"]) if row["tp1_price"] is not None else None,
        tp2_price=float(row["tp2_price"]) if row["tp2_price"] is not None else None,
        tp1_hit=bool(int(row["tp1_hit"])),
        tp1_time_utc=(
            parse_utc_iso(str(row["tp1_time_utc"])) if row["tp1_time_utc"] is not None else None
        ),
        tp1_qty=float(row["tp1_qty"]),
        tp1_fee_usd=float(row["tp1_fee_usd"]),
        tp1_realized_equity_delta=float(row["tp1_realized_equity_delta"]),
        be_stop_price=float(row["be_stop_price"]) if row["be_stop_price"] is not None else None,
        user_decision=str(row["user_decision"] or USER_DECISION_UNREVIEWED),
        user_decision_at_utc=(
            parse_utc_iso(str(row["user_decision_at_utc"]))
            if row["user_decision_at_utc"] is not None
            else None
        ),
        telegram_message_id=(
            int(row["telegram_message_id"]) if row["telegram_message_id"] is not None else None
        ),
    )


def _row_to_trade(row: sqlite3.Row) -> PaperTradeRecord:
    return PaperTradeRecord(
        strategy_id=str(row["strategy_id"]),
        signal_id=str(row["signal_id"]),
        symbol=str(row["symbol"]),
        timeframe=str(row["timeframe"]),
        direction=str(row["direction"]),
        exit_mode=str(row["exit_mode"]),
        entry_lookback=int(row["entry_lookback"]),
        atr_sl_mult=float(row["atr_sl_mult"]),
        macro_ema_period=int(row["macro_ema_period"]),
        signal_bar_close_time_utc=parse_utc_iso(str(row["signal_bar_close_time_utc"])),
        entry_time_utc=parse_utc_iso(str(row["entry_time_utc"])),
        exit_time_utc=parse_utc_iso(str(row["exit_time_utc"])),
        hold_hours=float(row["hold_hours"]),
        signal_close_price=float(row["signal_close_price"]),
        entry_price=float(row["entry_price"]),
        fill_price=float(row["fill_price"]),
        fill_source=str(row["fill_source"]),
        initial_sl=float(row["initial_sl"]),
        final_stop=float(row["final_stop"]),
        raw_exit_price=float(row["raw_exit_price"]),
        exit_fill_price=float(row["exit_fill_price"]),
        equity_at_entry_usd=float(row["equity_at_entry_usd"]),
        effective_risk_pct=float(row["effective_risk_pct"]),
        initial_risk_usd=float(row["initial_risk_usd"]),
        notional_usd=float(row["notional_usd"]),
        qty=float(row["qty"]),
        effective_leverage=float(row["effective_leverage"]),
        leverage_capped=bool(int(row["leverage_capped"])),
        exit_reason=str(row["exit_reason"]),
        gross_pnl_usd=float(row["gross_pnl_usd"]),
        slippage_usd=float(row["slippage_usd"]),
        fees_usd=float(row["fees_usd"]),
        funding_pnl_usd=float(row["funding_pnl_usd"]),
        net_pnl_usd=float(row["net_pnl_usd"]),
        r_multiple=float(row["r_multiple"]),
        equity_after_exit_usd=float(row["equity_after_exit_usd"]),
        funding_events_expected=int(row["funding_events_expected"]),
        funding_events_matched=int(row["funding_events_matched"]),
        funding_events_missing=int(row["funding_events_missing"]),
        closed_at_utc=parse_utc_iso(str(row["closed_at_utc"])),
        setup_type=str(row["setup_type"]) if row["setup_type"] is not None else None,
        priority_rank=int(row["priority_rank"]) if row["priority_rank"] is not None else None,
        tp1_price=float(row["tp1_price"]) if row["tp1_price"] is not None else None,
        tp2_price=float(row["tp2_price"]) if row["tp2_price"] is not None else None,
        tp1_hit=bool(int(row["tp1_hit"])),
        tp1_time_utc=(
            parse_utc_iso(str(row["tp1_time_utc"])) if row["tp1_time_utc"] is not None else None
        ),
        user_decision=str(row["user_decision"] or USER_DECISION_UNREVIEWED),
        user_decision_at_utc=(
            parse_utc_iso(str(row["user_decision_at_utc"]))
            if row["user_decision_at_utc"] is not None
            else None
        ),
        telegram_message_id=(
            int(row["telegram_message_id"]) if row["telegram_message_id"] is not None else None
        ),
    )


def _row_to_equity_snapshot(row: sqlite3.Row) -> EquitySnapshotRecord:
    return EquitySnapshotRecord(
        strategy_id=str(row["strategy_id"]),
        timestamp_utc=parse_utc_iso(str(row["timestamp_utc"])),
        event_type=str(row["event_type"]),
        realized_equity_usd=float(row["realized_equity_usd"]),
        unrealized_pnl_usd=float(row["unrealized_pnl_usd"]),
        total_equity_usd=float(row["total_equity_usd"]),
        peak_realized_equity_usd=float(row["peak_realized_equity_usd"]),
        drawdown_pct=float(row["drawdown_pct"]),
        cumulative_r=float(row["cumulative_r"]),
        open_positions_count=int(row["open_positions_count"]),
        open_risk_usd=float(row["open_risk_usd"]),
        open_risk_pct=float(row["open_risk_pct"]),
        symbol=str(row["symbol"]) if row["symbol"] is not None else None,
        signal_id=str(row["signal_id"]) if row["signal_id"] is not None else None,
        created_at_utc=parse_utc_iso(str(row["created_at_utc"])),
    )


def _row_to_runner_state(row: sqlite3.Row) -> RunnerStateRecord:
    last_close = row["last_processed_close_time_utc"]
    return RunnerStateRecord(
        strategy_id=str(row["strategy_id"]),
        symbol=str(row["symbol"]),
        timeframe=str(row["timeframe"]),
        last_processed_close_time_utc=(
            parse_utc_iso(str(last_close)) if last_close is not None else None
        ),
        realized_equity_usd=(
            float(row["realized_equity_usd"])
            if row["realized_equity_usd"] is not None
            else None
        ),
        peak_realized_equity_usd=(
            float(row["peak_realized_equity_usd"])
            if row["peak_realized_equity_usd"] is not None
            else None
        ),
        cumulative_r=float(row["cumulative_r"]) if row["cumulative_r"] is not None else None,
        last_run_at_utc=parse_utc_iso(str(row["last_run_at_utc"])),
    )

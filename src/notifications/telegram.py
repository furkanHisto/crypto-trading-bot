"""Lightweight, fail-safe Telegram Bot API notifier shared across Dual-Track strategies.

Design guarantees:
  - Uses Python stdlib ``urllib.request`` only (zero extra runtime dependencies).
  - Reads ``TELEGRAM_BOT_TOKEN`` and ``TELEGRAM_CHAT_ID`` strictly from environment variables
    (never stored in YAML or committed to git; existing OS env vars always win over ``.env``).
  - Redacts the bot token from every logged or returned error message.
  - Never raises on network/HTTP/timeout failures so a Telegram outage can never corrupt
    or abort committed SQLite paper-trading state.
"""

from __future__ import annotations

import html
import json
import logging
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, TextIO

from pydantic import BaseModel, Field

from src.config import TelegramConfig

logger = logging.getLogger(__name__)

_TELEGRAM_API_BASE = "https://api.telegram.org"

TelegramTransport = Callable[[str, dict[str, Any], float], tuple[int, str]]


class AlertEventType(StrEnum):
    """Canonical lifecycle alert types for Dual-Track paper trading."""

    ENTRY_CONFIRMED = "ENTRY_CONFIRMED"
    STOP_TRAILED = "STOP_TRAILED"
    POSITION_CLOSED = "POSITION_CLOSED"
    DAILY_HEARTBEAT = "DAILY_HEARTBEAT"


class AlertEvent(BaseModel):
    """Structured paper-trading alert event emitted after atomic SQLite commit."""

    strategy_id: str = Field(..., min_length=1)
    event_type: AlertEventType
    timestamp_utc: datetime
    timeframe: str = Field(..., min_length=1)
    symbol: str | None = None
    signal_id: str | None = None
    direction: str | None = None

    entry_price: float | None = None
    fill_price: float | None = None
    fill_source: str | None = None
    initial_sl: float | None = None
    prev_stop: float | None = None
    active_stop: float | None = None
    exit_mode: str | None = None
    exit_lookback: int | None = None
    exit_price: float | None = None
    exit_fill_price: float | None = None
    exit_reason: str | None = None
    hold_hours: float | None = None

    risk_usd: float | None = None
    risk_pct: float | None = None
    notional_usd: float | None = None
    qty: float | None = None
    effective_leverage: float | None = None
    leverage_capped: bool = False

    gross_pnl_usd: float | None = None
    slippage_usd: float | None = None
    fees_usd: float | None = None
    funding_pnl_usd: float | None = None
    net_pnl_usd: float | None = None
    r_multiple: float | None = None
    locked_r: float | None = None

    realized_equity_usd: float | None = None
    unrealized_pnl_usd: float | None = None
    drawdown_pct: float | None = None
    cumulative_r: float | None = None
    open_positions_count: int = 0
    open_risk_usd: float = 0.0
    open_risk_pct: float = 0.0

    cycle_closed_count: int = 0
    cycle_trailed_count: int = 0
    cycle_opened_count: int = 0
    cycle_skipped_count: int = 0
    warnings: list[str] = Field(default_factory=list)


class DispatchResult(BaseModel):
    """Non-throwing outcome record for one alert dispatch attempt."""

    event_type: AlertEventType
    symbol: str | None = None
    sent: bool = False
    dry_run: bool = False
    skipped: bool = False
    error: str | None = None
    message: str = ""


def redact_secret(text: str, secret: str | None) -> str:
    """Scrub any occurrence of ``secret`` from ``text`` before logging or returning."""
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def format_price(value: float | None) -> str:
    """Format a crypto price with adaptive decimals for compact alerts."""
    if value is None:
        return "n/a"
    abs_v = abs(value)
    if abs_v >= 1_000.0:
        return f"{value:,.2f}"
    if abs_v >= 10.0:
        return f"{value:,.3f}"
    if abs_v >= 1.0:
        return f"{value:,.4f}"
    return f"{value:,.5f}"


def _short_symbol(symbol: str | None) -> str:
    if not symbol:
        return "PORTFOLIO"
    return symbol.split(":")[0]


def _fmt_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _bold(text: str, html_mode: bool) -> str:
    return f"<b>{html.escape(text)}</b>" if html_mode else text


def _code(text: str, html_mode: bool) -> str:
    return f"<code>{html.escape(text)}</code>" if html_mode else text


def _esc(text: str, html_mode: bool) -> str:
    return html.escape(text) if html_mode else text


def format_alert_message(event: AlertEvent, *, html_mode: bool = True) -> str:
    """Render a compact, safe Telegram (HTML) or plain-text console alert message."""
    tag = f"[PAPER | {event.strategy_id}]"
    coin = _short_symbol(event.symbol)
    ts_str = _fmt_utc(event.timestamp_utc)

    if event.event_type is AlertEventType.ENTRY_CONFIRMED:
        side = event.direction or "?"
        sl_dist_str = ""
        if event.entry_price and event.initial_sl and event.entry_price > 0.0:
            dist_pct = abs(event.entry_price - event.initial_sl) / event.entry_price * 100.0
            sl_dist_str = f" ({dist_pct:.2f}%)"
        fill_note = (
            f" [{event.fill_source}]"
            if event.fill_source and event.fill_source != "NEXT_BAR_OPEN"
            else ""
        )
        lev_val = event.effective_leverage or 0.0
        lev_cap = " (CAP)" if event.leverage_capped else ""
        risk_usd = event.risk_usd or 0.0
        risk_pct = (event.risk_pct or 0.0) * 100.0
        notional = event.notional_usd or 0.0
        lines = [
            f"{_bold(f'ENTRY {side} {coin}', html_mode)} ({_esc(event.timeframe, html_mode)})",
            _esc(f"{tag} | {ts_str}", html_mode),
            (
                f"Entry: {_code(format_price(event.entry_price), html_mode)} "
                f"(fill {_code(format_price(event.fill_price), html_mode)}){_esc(fill_note, html_mode)}"
            ),
            f"Initial SL: {_code(format_price(event.initial_sl), html_mode)}{_esc(sl_dist_str, html_mode)}",
            (
                f"Risk: {_code(f'${risk_usd:,.2f}', html_mode)} ({risk_pct:.2f}%) | "
                f"Lev: {_code(f'{lev_val:.2f}x{lev_cap}', html_mode)} | "
                f"Notional: {_code(f'${notional:,.2f}', html_mode)}"
            ),
            (
                f"Portfolio Heat: {_code(f'{event.open_risk_pct:.2f}%', html_mode)} "
                f"({event.open_positions_count} open, ${event.open_risk_usd:,.2f})"
            ),
        ]
        return "\n".join(lines)

    if event.event_type is AlertEventType.STOP_TRAILED:
        side = event.direction or "?"
        mode_lbl = event.exit_mode or "trail"
        if event.exit_lookback is not None and mode_lbl == "donchian_half":
            mode_lbl = f"donchian_half M={event.exit_lookback}"
        locked_part = f" | Locked: {event.locked_r:+.2f}R" if event.locked_r is not None else ""
        lines = [
            f"{_bold(f'STOP TRAILED {side} {coin}', html_mode)} ({_esc(event.timeframe, html_mode)})",
            _esc(f"{tag} | {ts_str}", html_mode),
            (
                f"Stop: {_code(format_price(event.prev_stop), html_mode)} -> "
                f"{_code(format_price(event.active_stop), html_mode)} "
                f"({_esc(mode_lbl, html_mode)}{_esc(locked_part, html_mode)})"
            ),
            (
                f"Portfolio Heat: {_code(f'{event.open_risk_pct:.2f}%', html_mode)} "
                f"({event.open_positions_count} open)"
            ),
        ]
        return "\n".join(lines)

    if event.event_type is AlertEventType.POSITION_CLOSED:
        side = event.direction or "?"
        reason = event.exit_reason or "CLOSED"
        net = event.net_pnl_usd or 0.0
        rmult = event.r_multiple or 0.0
        gross = event.gross_pnl_usd or 0.0
        slip = event.slippage_usd or 0.0
        fees = event.fees_usd or 0.0
        fund = event.funding_pnl_usd or 0.0
        hold_h = event.hold_hours or 0.0
        eq = event.realized_equity_usd or 0.0
        dd = event.drawdown_pct or 0.0
        lines = [
            (
                f"{_bold(f'CLOSED {side} {coin}', html_mode)} — "
                f"{_esc(reason, html_mode)} ({_code(f'{net:+,.2f} USD / {rmult:+.2f}R', html_mode)})"
            ),
            _esc(f"{tag} | {ts_str} | Hold: {hold_h:.1f}h", html_mode),
            (
                f"Fill: {_code(format_price(event.fill_price), html_mode)} -> "
                f"{_code(format_price(event.exit_fill_price), html_mode)} "
                f"(stop {_code(format_price(event.active_stop), html_mode)})"
            ),
            _esc(
                f"Gross: {gross:+,.2f} | Slip: -{slip:,.2f} | Fees: -{fees:,.2f} | Fund: {fund:+,.2f}",
                html_mode,
            ),
            (
                f"Equity: {_code(f'${eq:,.2f}', html_mode)} | DD: {dd:.2f}% | "
                f"Heat: {event.open_risk_pct:.2f}% ({event.open_positions_count} open)"
            ),
        ]
        return "\n".join(lines)

    # DAILY_HEARTBEAT
    eq = event.realized_equity_usd or 0.0
    unreal = event.unrealized_pnl_usd or 0.0
    total_eq = eq + unreal
    dd = event.drawdown_pct or 0.0
    cum_r = event.cumulative_r or 0.0
    lines = [
        f"{_bold('DAILY HEARTBEAT', html_mode)} — {_esc(event.strategy_id, html_mode)} ({_esc(event.timeframe, html_mode)})",
        _esc(f"Bar Close: {ts_str}", html_mode),
        (
            f"Realized: {_code(f'${eq:,.2f}', html_mode)} | "
            f"Unrealized: {_code(f'{unreal:+,.2f}', html_mode)} | "
            f"Total: {_code(f'${total_eq:,.2f}', html_mode)}"
        ),
        (
            f"DD: {dd:.2f}% | CumR: {cum_r:+.2f}R | "
            f"Open: {event.open_positions_count} (Heat {event.open_risk_pct:.2f}%)"
        ),
        _esc(
            f"Cycle: opened={event.cycle_opened_count}, trailed={event.cycle_trailed_count}, "
            f"closed={event.cycle_closed_count}, skipped={event.cycle_skipped_count}",
            html_mode,
        ),
    ]
    if event.warnings:
        warn_preview = "; ".join(event.warnings[:3])
        extra = f" (+{len(event.warnings) - 3} more)" if len(event.warnings) > 3 else ""
        lines.append(_esc(f"Warnings: {warn_preview}{extra}", html_mode))
    return "\n".join(lines)


def _default_urllib_transport(
    url: str,
    payload: dict[str, Any],
    timeout_seconds: float,
) -> tuple[int, str]:
    if not url.startswith(f"{_TELEGRAM_API_BASE}/"):
        raise ValueError("Refusing to dispatch Telegram request to unexpected host.")
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
        status = int(getattr(resp, "status", 200))
        text = resp.read().decode("utf-8", errors="replace")
        return status, text


class TelegramNotifier:
    """Fail-safe Telegram Bot API client supporting dry-run console output and mocks."""

    def __init__(
        self,
        config: TelegramConfig | None = None,
        *,
        token: str | None = None,
        chat_id: str | None = None,
        transport: TelegramTransport | None = None,
        output_stream: TextIO | None = None,
    ) -> None:
        self.config = config or TelegramConfig()
        self._token = (
            token.strip()
            if token is not None
            else os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        )
        self._chat_id = (
            chat_id.strip()
            if chat_id is not None
            else os.getenv("TELEGRAM_CHAT_ID", "").strip()
        )
        self._transport: TelegramTransport = transport or _default_urllib_transport
        self._output_stream: TextIO = output_stream or sys.stdout

    def send_event(self, event: AlertEvent, *, dry_run: bool = False) -> DispatchResult:
        """Deliver a single ``AlertEvent`` without ever raising on network errors."""
        if event.event_type is AlertEventType.STOP_TRAILED and not self.config.send_stop_trailed:
            return DispatchResult(
                event_type=event.event_type,
                symbol=event.symbol,
                skipped=True,
                dry_run=dry_run,
            )
        if event.event_type is AlertEventType.DAILY_HEARTBEAT and not self.config.send_heartbeat:
            return DispatchResult(
                event_type=event.event_type,
                symbol=event.symbol,
                skipped=True,
                dry_run=dry_run,
            )

        if dry_run:
            plain = format_alert_message(event, html_mode=False)
            self._output_stream.write(f"--- ALERT ({event.event_type.value}) ---\n{plain}\n\n")
            self._output_stream.flush()
            return DispatchResult(
                event_type=event.event_type,
                symbol=event.symbol,
                sent=False,
                dry_run=True,
                message=plain,
            )

        use_html = self.config.parse_mode == "HTML"
        formatted = format_alert_message(event, html_mode=use_html)

        if not self.config.enabled:
            logger.debug(
                "Telegram disabled; skipped %s alert for %s.",
                event.event_type.value,
                event.symbol or "PORTFOLIO",
            )
            return DispatchResult(
                event_type=event.event_type,
                symbol=event.symbol,
                sent=False,
                dry_run=False,
                skipped=True,
                message=formatted,
            )

        if not self._token or not self._chat_id:
            err = "Telegram enabled, but TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set."
            logger.warning("%s", err)
            return DispatchResult(
                event_type=event.event_type,
                symbol=event.symbol,
                sent=False,
                dry_run=False,
                error=err,
                message=formatted,
            )

        url = f"{_TELEGRAM_API_BASE}/bot{self._token}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": self._chat_id,
            "text": formatted,
            "disable_web_page_preview": True,
        }
        if use_html:
            payload["parse_mode"] = "HTML"

        try:
            status, body_text = self._transport(url, payload, float(self.config.timeout_seconds))
            if status < 200 or status >= 300:
                safe_body = redact_secret(body_text[:300], self._token)
                err = f"Telegram HTTP {status}: {safe_body}"
                logger.error("%s", err)
                return DispatchResult(
                    event_type=event.event_type,
                    symbol=event.symbol,
                    sent=False,
                    error=err,
                    message=formatted,
                )
            parsed = json.loads(body_text)
            if not isinstance(parsed, dict) or not parsed.get("ok", False):
                desc = redact_secret(str(parsed)[:300], self._token)
                err = f"Telegram API returned ok=false: {desc}"
                logger.error("%s", err)
                return DispatchResult(
                    event_type=event.event_type,
                    symbol=event.symbol,
                    sent=False,
                    error=err,
                    message=formatted,
                )
            return DispatchResult(
                event_type=event.event_type,
                symbol=event.symbol,
                sent=True,
                message=formatted,
            )
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except (OSError, ValueError):
                detail = str(exc)
            err = redact_secret(f"Telegram HTTPError {exc.code}: {detail}", self._token)
            logger.error("%s", err)
            return DispatchResult(
                event_type=event.event_type,
                symbol=event.symbol,
                sent=False,
                error=err,
                message=formatted,
            )
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
            ValueError,
            RuntimeError,
        ) as exc:
            err = redact_secret(f"Telegram dispatch failed: {exc}", self._token)
            logger.error("%s", err)
            return DispatchResult(
                event_type=event.event_type,
                symbol=event.symbol,
                sent=False,
                error=err,
                message=formatted,
            )

    def send_events(
        self,
        events: Sequence[AlertEvent],
        *,
        dry_run: bool = False,
    ) -> list[DispatchResult]:
        """Deliver a batch of ``AlertEvent`` records sequentially without raising."""
        return [self.send_event(ev, dry_run=dry_run) for ev in events]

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
    WARNING = "WARNING"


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

    initial_equity_usd: float | None = None
    realized_equity_usd: float | None = None
    unrealized_pnl_usd: float | None = None
    drawdown_pct: float | None = None
    cumulative_r: float | None = None
    open_positions_count: int = 0
    open_positions_summary: list[tuple[str, str]] = Field(default_factory=list)
    open_risk_usd: float = 0.0
    open_risk_pct: float = 0.0

    cycle_closed_count: int = 0
    cycle_trailed_count: int = 0
    cycle_opened_count: int = 0
    cycle_skipped_count: int = 0
    warnings: list[str] = Field(default_factory=list)

    # Optional Phase 5B (Track 2) display & Telegram delivery fields (all defaulted for compat).
    setup_type: str | None = None
    priority_rank: int | None = None
    tp1_price: float | None = None
    tp2_price: float | None = None
    net_rr_tp1: float | None = None
    net_rr_tp2: float | None = None
    htf_confluence_score: float | None = None
    macro_sr_summary: str | None = None
    disable_notification: bool = False
    reply_markup: dict[str, Any] | None = None


class DispatchResult(BaseModel):
    """Non-throwing outcome record for one alert dispatch attempt."""

    event_type: AlertEventType
    symbol: str | None = None
    sent: bool = False
    dry_run: bool = False
    skipped: bool = False
    error: str | None = None
    message: str = ""
    message_id: int | None = None


class CallbackDecision(BaseModel):
    """Validated inline-button ``TAKEN`` / ``SKIPPED`` callback from Telegram."""

    update_id: int
    callback_query_id: str
    signal_id: str
    decision: str  # 'TAKEN' | 'SKIPPED'
    received_at_utc: datetime
    message_id: int | None = None


class CallbackPollResult(BaseModel):
    """Non-throwing summary returned by ``TelegramNotifier.poll_callback_updates()``."""

    updates_fetched: int = 0
    decisions: list[CallbackDecision] = Field(default_factory=list)
    ignored_count: int = 0
    next_offset: int | None = None
    error: str | None = None


_MAX_CALLBACK_DATA_BYTES = 64


def build_review_reply_markup(signal_id: str) -> dict[str, Any]:
    """Build Telegram inline keyboard with optional ``TAKEN`` / ``SKIPPED`` review buttons.

    Enforces Telegram's hard 64-byte UTF-8 ``callback_data`` limit.
    """
    cleaned = signal_id.strip()
    if not cleaned:
        raise ValueError("signal_id must not be empty for inline review buttons.")
    taken_data = f"t2:TAKEN:{cleaned}"
    skipped_data = f"t2:SKIPPED:{cleaned}"
    if len(skipped_data.encode("utf-8")) > _MAX_CALLBACK_DATA_BYTES:
        taken_data = f"t2:T:{cleaned}"
        skipped_data = f"t2:S:{cleaned}"
    if (
        len(taken_data.encode("utf-8")) > _MAX_CALLBACK_DATA_BYTES
        or len(skipped_data.encode("utf-8")) > _MAX_CALLBACK_DATA_BYTES
    ):
        raise ValueError(
            f"signal_id '{cleaned}' exceeds Telegram 64-byte callback_data limit."
        )
    return {
        "inline_keyboard": [
            [
                {"text": "✅ TAKEN", "callback_data": taken_data},
                {"text": "⏭️ SKIPPED", "callback_data": skipped_data},
            ]
        ]
    }


def parse_review_callback_data(raw_data: str | None) -> tuple[str, str] | None:
    """Parse ``t2:TAKEN:<id>`` / ``t2:SKIPPED:<id>`` (or compact ``T``/``S``) callback payloads."""
    if not raw_data or not isinstance(raw_data, str):
        return None
    parts = raw_data.strip().split(":", maxsplit=2)
    if len(parts) != 3 or parts[0] != "t2":
        return None
    code = parts[1].strip().upper()
    sig_id = parts[2].strip()
    if not sig_id:
        return None
    if code in ("TAKEN", "T"):
        return "TAKEN", sig_id
    if code in ("SKIPPED", "S"):
        return "SKIPPED", sig_id
    return None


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


_TRACK_LABELS: dict[str, str] = {
    "trend_breakout_v1": "Track 1A",
    "mwhalekiller_scanner_v1": "Track 2",
}


def _track_label(strategy_id: str) -> str:
    return _TRACK_LABELS.get(strategy_id, strategy_id)


def _direction_emoji(direction: str | None) -> str:
    norm = (direction or "").strip().upper()
    if norm == "LONG":
        return "🟩"
    if norm == "SHORT":
        return "🟥"
    return "▫️"


def _short_symbol(symbol: str | None) -> str:
    if not symbol:
        return "PORTFOLIO"
    return symbol.split(":")[0]


def _base_coin(symbol: str) -> str:
    return symbol.split(":")[0].split("/")[0]


def _fmt_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _fmt_signed_usd(value: float) -> str:
    sign = "+" if value >= 0.0 else "-"
    return f"{sign}${abs(value):,.2f}"


def _fmt_hold(hold_hours: float | None) -> str:
    if hold_hours is None:
        return ""
    if hold_hours >= 48.0:
        days = hold_hours / 24.0
        if abs(days - round(days)) < 0.05:
            return f" ({round(days)}d)"
        return f" ({days:.1f}d)"
    if abs(hold_hours - round(hold_hours)) < 0.05:
        return f" ({round(hold_hours)}h)"
    return f" ({hold_hours:.1f}h)"


def _bold(text: str, html_mode: bool) -> str:
    return f"<b>{html.escape(text)}</b>" if html_mode else text


def _code(text: str, html_mode: bool) -> str:
    return f"<code>{html.escape(text)}</code>" if html_mode else text


def _esc(text: str, html_mode: bool) -> str:
    return html.escape(text) if html_mode else text


def _safe_write_stream(stream: TextIO, text: str) -> None:
    """Write UTF-8 emoji text safely even to legacy Windows ``cp1252`` streams."""
    try:
        stream.write(text)
    except UnicodeEncodeError:
        enc = getattr(stream, "encoding", None) or "ascii"
        safe = text.encode(enc, errors="replace").decode(enc, errors="replace")
        stream.write(safe)
    stream.flush()


def format_alert_message(event: AlertEvent, *, html_mode: bool = True) -> str:
    """Render a compact, mobile-scannable Telegram (HTML) or plain-text alert message."""
    track = _track_label(event.strategy_id)
    coin = _short_symbol(event.symbol)
    ts_str = _fmt_utc(event.timestamp_utc)
    prio_tag = f" | LOW PRIO · {event.timeframe}" if event.disable_notification else ""
    badge = f"[PAPER | {track}{prio_tag}] · {ts_str}"

    if event.event_type is AlertEventType.ENTRY_CONFIRMED:
        side = (event.direction or "?").upper()
        d_emoji = _direction_emoji(side)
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
        lev_cap = " CAP" if event.leverage_capped else ""
        risk_usd = event.risk_usd or 0.0
        risk_pct = (event.risk_pct or 0.0) * 100.0
        notional = event.notional_usd or 0.0

        sl_line = (
            f"SL: {_code(format_price(event.initial_sl), html_mode)}{_esc(sl_dist_str, html_mode)}"
        )
        if event.tp1_price is not None:
            rr1 = f" ({event.net_rr_tp1:.1f}R)" if event.net_rr_tp1 is not None else ""
            sl_line += f" · TP1: {_code(format_price(event.tp1_price), html_mode)}{_esc(rr1, html_mode)}"
        if event.tp2_price is not None:
            rr2 = f" ({event.net_rr_tp2:.1f}R)" if event.net_rr_tp2 is not None else ""
            sl_line += f" · TP2: {_code(format_price(event.tp2_price), html_mode)}{_esc(rr2, html_mode)}"

        lines = [
            _bold(f"{d_emoji} {side} · {coin} ({event.timeframe})", html_mode),
            _esc(badge, html_mode),
        ]
        if event.setup_type:
            htf_part = (
                f" · HTF {event.htf_confluence_score:.0f}/100"
                if event.htf_confluence_score is not None
                else ""
            )
            lines.append(_esc(f"Setup: {event.setup_type}{htf_part}", html_mode))
        lines.extend(
            [
                (
                    f"Entry: {_code(format_price(event.entry_price), html_mode)} "
                    f"(fill {_code(format_price(event.fill_price), html_mode)})"
                    f"{_esc(fill_note, html_mode)}"
                ),
                sl_line,
                (
                    f"Size: {_code(f'${notional:,.2f}', html_mode)} · "
                    f"{_code(f'{lev_val:.2f}x{lev_cap}', html_mode)} · "
                    f"Risk {_code(f'${risk_usd:,.2f}', html_mode)} ({risk_pct:.2f}%)"
                ),
            ]
        )
        if event.macro_sr_summary:
            lines.append(_esc(f"Macro: {event.macro_sr_summary}", html_mode))
        lines.append(
            f"Heat: {_code(f'{event.open_risk_pct:.2f}%', html_mode)} "
            f"({event.open_positions_count} open)"
        )
        return "\n".join(lines)

    if event.event_type is AlertEventType.STOP_TRAILED:
        side = (event.direction or "?").upper()
        d_emoji = _direction_emoji(side)
        meta_parts: list[str] = []
        if event.exit_mode == "donchian_half" and event.exit_lookback is not None:
            meta_parts.append(f"M={event.exit_lookback}")
        elif event.exit_mode:
            meta_parts.append(event.exit_mode)
        if event.locked_r is not None:
            meta_parts.append(f"{event.locked_r:+.2f}R")
        meta_str = f" ({' · '.join(meta_parts)})" if meta_parts else ""
        lines = [
            _bold(f"🔄 SL UPDATE · {coin} ({event.timeframe})", html_mode),
            _esc(badge, html_mode),
            (
                f"{d_emoji} {_esc(side, html_mode)} · "
                f"Entry: {_code(format_price(event.entry_price), html_mode)}"
            ),
            (
                f"SL: {_code(format_price(event.prev_stop), html_mode)} → "
                f"{_code(format_price(event.active_stop), html_mode)}"
                f"{_esc(meta_str, html_mode)}"
            ),
        ]
        return "\n".join(lines)

    if event.event_type is AlertEventType.POSITION_CLOSED:
        side = (event.direction or "?").upper()
        d_emoji = _direction_emoji(side)
        reason = event.exit_reason or "CLOSED"
        net = event.net_pnl_usd or 0.0
        status_emoji = "✅" if net >= 0.0 else "❌"
        rmult = event.r_multiple or 0.0
        entry_ref = event.fill_price if event.fill_price is not None else event.entry_price
        exit_ref = event.exit_fill_price if event.exit_fill_price is not None else event.exit_price
        hold_part = _fmt_hold(event.hold_hours)
        eq = event.realized_equity_usd
        eq_part = f" · Eq {_code(f'${eq:,.2f}', html_mode)}" if eq is not None else ""
        lines = [
            _bold(f"{status_emoji} CLOSED · {coin} ({event.timeframe})", html_mode),
            _esc(badge, html_mode),
            (
                f"{d_emoji} {_esc(side, html_mode)} · "
                f"{_code(format_price(entry_ref), html_mode)} → "
                f"{_code(format_price(exit_ref), html_mode)}{_esc(hold_part, html_mode)}"
            ),
            f"Net PnL: {_code(_fmt_signed_usd(net), html_mode)} ({rmult:+.2f}R)",
            f"Reason: {_esc(reason, html_mode)}{eq_part}",
        ]
        return "\n".join(lines)

    if event.event_type is AlertEventType.WARNING:
        lines = [
            _bold(f"⚠️ WARNING · {track}", html_mode),
            _esc(badge, html_mode),
        ]
        if event.warnings:
            for item in event.warnings[:3]:
                prefix = f"{coin}: " if event.symbol and not item.startswith(coin) else ""
                lines.append(_esc(f"{prefix}{item}", html_mode))
            if len(event.warnings) > 3:
                lines.append(_esc(f"(+{len(event.warnings) - 3} more)", html_mode))
        else:
            fallback_msg = f"{coin}: warning" if event.symbol else "Unspecified warning"
            lines.append(_esc(fallback_msg, html_mode))
        return "\n".join(lines)

    # DAILY_HEARTBEAT
    eq = event.realized_equity_usd or 0.0
    unreal = event.unrealized_pnl_usd or 0.0
    dd = event.drawdown_pct or 0.0
    ret_part = ""
    if event.initial_equity_usd is not None and event.initial_equity_usd > 0.0:
        ret_pct = (eq - event.initial_equity_usd) / event.initial_equity_usd * 100.0
        ret_part = f" ({ret_pct:+.2f}%)"

    if event.open_positions_summary:
        chips = ", ".join(
            f"{_direction_emoji(side)} {_base_coin(sym)}"
            for sym, side in event.open_positions_summary
        )
        open_count = event.open_positions_count or len(event.open_positions_summary)
        open_part = f"Open ({open_count}): {_esc(chips, html_mode)}"
    elif event.open_positions_count == 0:
        open_part = "Open: 0 (flat)"
    else:
        open_part = f"Open: {event.open_positions_count} (Heat {event.open_risk_pct:.2f}%)"

    skip_part = f" · {event.cycle_skipped_count} skip" if event.cycle_skipped_count > 0 else ""
    lines = [
        _bold(f"📊 HEARTBEAT · {track}", html_mode),
        _esc(f"[PAPER | {track}] · {ts_str} ({event.timeframe})", html_mode),
        (
            f"Equity: {_code(f'${eq:,.2f}', html_mode)}{_esc(ret_part, html_mode)} · "
            f"uPnL {_code(_fmt_signed_usd(unreal), html_mode)}"
        ),
        f"DD: {dd:.2f}% · {open_part}",
        _esc(
            f"Cycle: +{event.cycle_opened_count} open · "
            f"{event.cycle_trailed_count} trail · "
            f"{event.cycle_closed_count} close{skip_part}",
            html_mode,
        ),
    ]
    if event.warnings:
        warn_preview = "; ".join(event.warnings[:3])
        extra = f" (+{len(event.warnings) - 3} more)" if len(event.warnings) > 3 else ""
        lines.append(_esc(f"⚠️ {warn_preview}{extra}", html_mode))
    return "\n".join(lines)


def _default_urllib_transport(
    url: str,
    payload: dict[str, Any],
    timeout_seconds: float,
) -> tuple[int, str]:
    if not url.startswith(f"{_TELEGRAM_API_BASE}/"):
        raise ValueError("Refusing to dispatch Telegram request to unexpected host.")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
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

    def send_event(
        self,
        event: AlertEvent,
        *,
        dry_run: bool = False,
        disable_notification: bool | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> DispatchResult:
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

        eff_silent = (
            bool(event.disable_notification)
            if disable_notification is None
            else bool(disable_notification)
        )
        eff_markup = event.reply_markup if reply_markup is None else reply_markup

        if dry_run:
            plain = format_alert_message(event, html_mode=False)
            silent_hdr = " [SILENT]" if eff_silent else ""
            btn_footer = ""
            if eff_markup and isinstance(eff_markup.get("inline_keyboard"), list):
                btn_labels = [
                    str(btn.get("text", ""))
                    for row in eff_markup["inline_keyboard"]
                    if isinstance(row, list)
                    for btn in row
                    if isinstance(btn, dict) and btn.get("text")
                ]
                if btn_labels:
                    btn_footer = f"\n[Buttons: {' | '.join(btn_labels)}]"
            _safe_write_stream(
                self._output_stream,
                f"--- ALERT ({event.event_type.value}){silent_hdr} ---\n{plain}{btn_footer}\n\n",
            )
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
        if eff_silent:
            payload["disable_notification"] = True
        if eff_markup is not None:
            payload["reply_markup"] = eff_markup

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
            msg_id: int | None = None
            result_obj = parsed.get("result")
            if isinstance(result_obj, dict) and result_obj.get("message_id") is not None:
                msg_id = int(result_obj["message_id"])
            return DispatchResult(
                event_type=event.event_type,
                symbol=event.symbol,
                sent=True,
                message=formatted,
                message_id=msg_id,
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

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> bool:
        """Acknowledge a Telegram inline button tap without ever raising."""
        if not self.config.enabled or not self._token or not callback_query_id:
            return False
        url = f"{_TELEGRAM_API_BASE}/bot{self._token}/answerCallbackQuery"
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:180]
        try:
            status, body_text = self._transport(url, payload, float(self.config.timeout_seconds))
            if status < 200 or status >= 300:
                return False
            parsed = json.loads(body_text)
            return isinstance(parsed, dict) and bool(parsed.get("ok", False))
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
            ValueError,
            RuntimeError,
        ) as exc:
            logger.debug(
                "%s",
                redact_secret(f"Telegram answerCallbackQuery failed: {exc}", self._token),
            )
            return False

    def poll_callback_updates(
        self,
        *,
        offset: int | None = None,
        limit: int = 50,
        answer_callbacks: bool = True,
    ) -> CallbackPollResult:
        """Non-blocking read of pending ``TAKEN`` / ``SKIPPED`` callback button updates.

        Strictly validates ``chat_id`` against ``TELEGRAM_CHAT_ID``, uses ``timeout=0``
        (never blocks execution), redacts bot tokens on every error path, and never raises.
        """
        if not self.config.enabled:
            return CallbackPollResult(next_offset=offset)
        if not self._token or not self._chat_id:
            return CallbackPollResult(
                next_offset=offset,
                error="Telegram enabled, but TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set.",
            )

        url = f"{_TELEGRAM_API_BASE}/bot{self._token}/getUpdates"
        payload: dict[str, Any] = {
            "limit": max(1, min(int(limit), 100)),
            "timeout": 0,
            "allowed_updates": ["callback_query"],
        }
        if offset is not None:
            payload["offset"] = int(offset)

        try:
            status, body_text = self._transport(url, payload, float(self.config.timeout_seconds))
            if status < 200 or status >= 300:
                safe_body = redact_secret(body_text[:300], self._token)
                err = f"Telegram getUpdates HTTP {status}: {safe_body}"
                logger.error("%s", err)
                return CallbackPollResult(next_offset=offset, error=err)
            parsed = json.loads(body_text)
            if not isinstance(parsed, dict) or not parsed.get("ok", False):
                desc = redact_secret(str(parsed)[:300], self._token)
                err = f"Telegram getUpdates returned ok=false: {desc}"
                logger.error("%s", err)
                return CallbackPollResult(next_offset=offset, error=err)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except (OSError, ValueError):
                detail = str(exc)
            err = redact_secret(f"Telegram getUpdates HTTPError {exc.code}: {detail}", self._token)
            logger.error("%s", err)
            return CallbackPollResult(next_offset=offset, error=err)
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
            ValueError,
            RuntimeError,
        ) as exc:
            err = redact_secret(f"Telegram getUpdates failed: {exc}", self._token)
            logger.error("%s", err)
            return CallbackPollResult(next_offset=offset, error=err)

        updates = parsed.get("result")
        if not isinstance(updates, list):
            return CallbackPollResult(next_offset=offset)

        decisions: list[CallbackDecision] = []
        ignored = 0
        max_update_id: int | None = None
        now_utc = datetime.now(UTC)

        for item in updates:
            if not isinstance(item, dict) or item.get("update_id") is None:
                ignored += 1
                continue
            upd_id = int(item["update_id"])
            max_update_id = upd_id if max_update_id is None else max(max_update_id, upd_id)

            cb = item.get("callback_query")
            if not isinstance(cb, dict):
                ignored += 1
                continue
            msg = cb.get("message")
            chat = msg.get("chat") if isinstance(msg, dict) else None
            chat_id_raw = chat.get("id") if isinstance(chat, dict) else None
            if chat_id_raw is None or str(chat_id_raw).strip() != self._chat_id:
                ignored += 1
                continue

            parsed_cb = parse_review_callback_data(cb.get("data"))
            if parsed_cb is None:
                ignored += 1
                continue

            decision, sig_id = parsed_cb
            cb_id = str(cb.get("id", "")).strip()
            msg_id = (
                int(msg["message_id"])
                if isinstance(msg, dict) and msg.get("message_id") is not None
                else None
            )
            decisions.append(
                CallbackDecision(
                    update_id=upd_id,
                    callback_query_id=cb_id,
                    signal_id=sig_id,
                    decision=decision,
                    received_at_utc=now_utc,
                    message_id=msg_id,
                )
            )
            if answer_callbacks and cb_id:
                badge = "TAKEN ✅" if decision == "TAKEN" else "SKIPPED ⏭️"
                self.answer_callback_query(cb_id, text=f"Tagged: {badge}")

        next_off = (max_update_id + 1) if max_update_id is not None else offset
        return CallbackPollResult(
            updates_fetched=len(updates),
            decisions=decisions,
            ignored_count=ignored,
            next_offset=next_off,
        )

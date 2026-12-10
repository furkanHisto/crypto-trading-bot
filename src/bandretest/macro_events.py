"""Planned US macro events (FOMC decisions, CPI releases) and the position-size rule for them.

``config/macro_events.json`` holds the calendar. It ships empty on purpose: only events taken
from an official calendar belong in it, each with its source. Nothing here is used by a
backtest; it is the parser a live or paper runner will call.

Rule: on the UTC day of an event the coins listed under ``rule.symbols`` trade with
``rule.risk_multiplier`` times the normal risk. All other coins and days: factor 1.

File format::

    {
      "version": 1,
      "rule": {"risk_multiplier": 0.5, "symbols": ["SOLUSDT", "ZECUSDT"]},
      "events": [
        {"type": "FOMC", "time_utc": "<YYYY-MM-DDTHH:MM:SSZ>", "source": "https://..."}
      ]
    }
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pandas as pd

EVENT_TYPES = ("FOMC", "CPI")
DEFAULT_PATH = Path("config/macro_events.json")


@dataclass(frozen=True)
class MacroEvent:
    kind: str
    time: pd.Timestamp  # UTC
    source: str


@dataclass(frozen=True)
class MacroCalendar:
    events: tuple[MacroEvent, ...]
    risk_multiplier: float
    symbols: frozenset[str]

    def event_days(self) -> frozenset[date]:
        return frozenset(e.time.date() for e in self.events)

    def events_on(self, when: pd.Timestamp) -> tuple[MacroEvent, ...]:
        day = _utc(when).date()
        return tuple(e for e in self.events if e.time.date() == day)

    def risk_factor(self, symbol: str, when: pd.Timestamp) -> float:
        """Position-size factor for an entry in ``symbol`` at ``when``."""
        if symbol in self.symbols and self.events_on(when):
            return self.risk_multiplier
        return 1.0


def _utc(t: pd.Timestamp) -> pd.Timestamp:
    t = pd.Timestamp(t)
    if t.tzinfo is None:
        raise ValueError(f"time without a time zone: {t}")
    return t.tz_convert("UTC")


def parse_macro_events(raw: dict) -> MacroCalendar:
    if raw.get("version") != 1:
        raise ValueError("macro events: unknown version (expected 1)")
    rule = raw.get("rule") or {}
    mult = rule.get("risk_multiplier")
    if not isinstance(mult, int | float) or isinstance(mult, bool) or not 0.0 < mult <= 1.0:
        raise ValueError("macro events: rule.risk_multiplier must be a number in (0, 1]")
    symbols = rule.get("symbols")
    if not isinstance(symbols, list) or not all(isinstance(s, str) and s for s in symbols):
        raise ValueError("macro events: rule.symbols must be a list of symbols")
    events_raw = raw.get("events")
    if not isinstance(events_raw, list) or not all(isinstance(item, dict) for item in events_raw):
        raise ValueError("macro events: 'events' must be a list of objects")
    events, seen = [], set()
    for i, item in enumerate(events_raw):
        where = f"macro events: event {i}"
        kind = item.get("type")
        if kind not in EVENT_TYPES:
            raise ValueError(f"{where}: type must be one of {EVENT_TYPES}")
        text = item.get("time_utc")
        if not isinstance(text, str) or not text.endswith("Z"):
            raise ValueError(f"{where}: time_utc must be an ISO 8601 time in UTC ending in Z")
        try:
            time = _utc(pd.Timestamp(text))
        except ValueError as err:
            raise ValueError(f"{where}: cannot read time_utc {text!r}") from err
        source = item.get("source")
        if not isinstance(source, str) or not source.startswith(("https://", "http://")):
            raise ValueError(f"{where}: a source (web address of the official calendar) is required")
        if (kind, time) in seen:
            raise ValueError(f"{where}: listed twice")
        seen.add((kind, time))
        events.append(MacroEvent(kind, time, source))
    events.sort(key=lambda e: e.time)
    return MacroCalendar(tuple(events), float(mult), frozenset(symbols))


def load_macro_events(path: str | Path = DEFAULT_PATH) -> MacroCalendar:
    return parse_macro_events(json.loads(Path(path).read_text(encoding="utf-8")))

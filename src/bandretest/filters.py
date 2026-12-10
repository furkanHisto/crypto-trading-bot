"""Entry filters for the daily band retest (research round "v3").

Every function returns one value per entry candle that is known at that candle's OPEN: it is
computed from candles (and funding payments) up to and including the last CLOSED candle and
then shifted one candle forward. Candle 0 and every candle whose inputs are still in warm-up
get the neutral value (no veto, no regime), so a filter never acts on data it does not have.

The masks use ``LONG_BIT`` / ``SHORT_BIT`` and plug into ``run_stream(veto=..., counter=...)``.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.bandretest.engine import LONG_BIT, SHORT_BIT, SymbolData, TFData
from src.indicators.mwhalekiller import compute_mwhalekiller

BOTH = LONG_BIT | SHORT_BIT
HOUR_NS = 3_600_000_000_000
UNKNOWN = -128  # ratio_side: no value


def at_open(closed: np.ndarray, neutral: int = 0) -> np.ndarray:
    """Shift values known at each candle's close to the next candle's open."""
    out = np.full(len(closed), neutral, dtype=np.int8)
    out[1:] = closed[:-1]
    return out


def band_width_veto(e: TFData, window: int = 90, quantile: float = 0.75) -> np.ndarray:
    """Module B: no trade while the band is wider than usual (post-move chop).

    ``width = (upper - lower) / close`` of the last closed candle; veto both directions when it
    is above the ``quantile`` of the last ``window`` closed candles (that candle included).
    """
    width = pd.Series((e.upper - e.lower) / e.c)
    limit = width.rolling(window, min_periods=window).quantile(quantile)
    wide = (width > limit).to_numpy()  # NaN compares False: inactive during warm-up
    return at_open(np.where(wide, BOTH, 0))


def funding_mean_8h(sd: SymbolData, e: TFData, hours: int = 72) -> np.ndarray:
    """Average funding rate per 8 hours over the ``hours`` before each candle's close.

    Uses the payments with a timestamp in ``(close - hours, close]``. NaN when the funding
    history does not cover that window or ends more than 8 hours before the close.
    """
    out = np.full(len(e.c), np.nan)
    f = sd.fund_ns
    if f.size == 0:
        return out
    t1 = e.close_ns
    t0 = t1 - hours * HOUR_NS
    a = np.searchsorted(f, t0, side="right")
    b = np.searchsorted(f, t1, side="right")
    total = sd.fund_cum[b] - sd.fund_cum[a]
    last = f[np.maximum(b - 1, 0)]
    ok = (b > a) & (f[0] <= t0 + 8 * HOUR_NS) & (t1 - last <= 8 * HOUR_NS + 60_000_000_000)
    out[ok] = total[ok] / (hours / 8.0)
    return out


def funding_veto(sd: SymbolData, e: TFData, limit: float = 0.0005, hours: int = 72) -> np.ndarray:
    """Module C: no long while the crowd pays to be long, no short while it pays to be short.

    Veto long when the 3-day average funding is above ``+limit`` per 8h, veto short when it
    is below ``-limit``.
    """
    avg = funding_mean_8h(sd, e, hours)
    mask = np.where(avg > limit, LONG_BIT, np.where(avg < -limit, SHORT_BIT, 0))  # NaN -> 0
    return at_open(mask)


def ratio_side(alt: TFData, btc: TFData) -> np.ndarray:
    """Side of the ALT/BTC ratio against its own EMA-34 / SMA-21 band at each alt close.

    +1 above the band, -1 below, 0 inside, and ``UNKNOWN`` where the ratio or its band is missing.
    """
    ratio = pd.Series(alt.c, index=alt.open_ns) / pd.Series(btc.c, index=btc.open_ns)
    ratio = ratio.dropna()  # only days both coins have; the band runs over those
    out = np.full(len(alt.c), UNKNOWN, dtype=np.int64)
    if len(ratio):
        band = compute_mwhalekiller(pd.DataFrame({"close": ratio.to_numpy()}))
        up, lo = band["band_upper"].to_numpy(), band["band_lower"].to_numpy()
        r = ratio.to_numpy()
        side = np.where(r > up, 1, np.where(r < lo, -1, 0))
        side = np.where(np.isnan(up) | np.isnan(lo), UNKNOWN, side)
        out[np.searchsorted(alt.open_ns, ratio.index.to_numpy())] = side
    return out


def ratio_veto(alt: TFData, btc: TFData) -> np.ndarray:
    """Module D: long only while ALT/BTC closed above its band, short only while below."""
    side = ratio_side(alt, btc)
    mask = np.where(side == UNKNOWN, 0, np.where(side == 1, SHORT_BIT, np.where(side == -1, LONG_BIT, BOTH)))
    return at_open(mask)


def ema_regime(e: TFData, span: int = 200) -> np.ndarray:
    """Module E: +1 while the last closed candle is above its EMA ``span``, -1 below, 0 unknown.

    The EMA counts from the first candle; the regime is unknown until ``span`` candles exist.
    """
    c = pd.Series(e.c)
    ema = c.ewm(span=span, adjust=False).mean().to_numpy()
    reg = np.where(e.c > ema, 1, np.where(e.c < ema, -1, 0))
    reg[: span - 1] = 0
    return at_open(reg)


def regime_mask(regime: np.ndarray) -> np.ndarray:
    """The direction that goes AGAINST the regime: shorts in a bull regime, longs in a bear one.

    Used as ``veto`` for E1 (strict) and as ``counter`` for E2 (asymmetric).
    """
    return np.where(regime == 1, SHORT_BIT, np.where(regime == -1, LONG_BIT, 0)).astype(np.int8)

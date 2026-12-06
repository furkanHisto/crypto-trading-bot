# Project Specification: AI-Powered Crypto Futures Signal & Analysis Bot

**Version:** 0.3 (Phases 1–2 Complete — Phase 3 Backtesting Finalized)

**Status:** Active Development — **Current Phase: Phase 3 (Backtesting & Statistical Validation)**

**Execution Mode:** Analysis, Backtesting & Paper Trading Only (**NO LIVE EXECUTION IN V1**)

## 1. Mission & Non-Negotiable Engineering Invariants

Build a modular, institutional-grade Python system that scans perpetual crypto futures across multiple timeframes, identifies deterministic trade setups around the **MWhalekiller Support/Resistance Band V2**, optionally filters candidate setups with an AI reasoning layer, logs every event, and dispatches deduplicated alerts via Telegram.

Every module and agent working on this repository must obey these invariants:

1. **No Live Trading in v1:** Live order routing is strictly disabled until Phase 7 and requires explicit written user authorization.

2. **Closed-Candle Integrity:** Never treat open/incomplete candles as closed signals. All indicator updates, market structure breaks, confirmed signals, and backtests run strictly on closed candles (`is_closed == True`). Intrabar streams may only emit `EARLY_WARNING` alerts.

3. **Code Parity:** The Backtesting Engine, Paper Trader, and Live Scanner must execute the exact same Indicator, Structure, Strategy, and Risk code paths—differing only in the data feed and broker adapter.

4. **Zero Look-Ahead Bias (Strict Causality):**

   * Higher-timeframe (HTF) data is joined onto lower-timeframe (LTF) data strictly on `htf_close_time <= ltf_close_time`.

   * Swing highs/lows with lookback $(L, R)$ are recorded strictly at their confirmation bar $t + R$.

5. **Deterministic Risk Overrides AI:** Deterministic Python code calculates all indicators, prices, stop-losses, take-profits, position sizes, and risk limits. The AI layer provides qualitative evaluation and structured filtering (`APPROVE / REJECT / NO_TRADE`) and can never override hard risk controls.

6. **Honesty & Reproducibility:** Never fabricate market data, indicator formulas, or backtest results. Keep all configuration externalized in `config/*.yaml` and secrets strictly in `.env`.

## 2. Markets, Exchange Abstraction & Data Requirements

### Target Markets

* **Instrument Type:** USDT Perpetual Futures.

* **Initial Watchlist:** `BTC/USDT:USDT`, `ETH/USDT:USDT`, `SOL/USDT:USDT`.

* **Extensibility:** Adding pairs must require only updating `config/settings.yaml`, with zero code changes.

### Exchange-Agnostic Design (EU / MiCA Compliance)

* Access to Binance USDT perpetual futures is restricted for EEA retail users under MiCA.

* All market data must flow through an abstract `ExchangeClient` interface (backed by `ccxt` async) so the active venue can be swapped via configuration (e.g., OKX, Kraken Futures, Bybit EU, Hyperliquid, or Binance USDM public historical data where accessible).

* **Parity Rule:** TradingView/chart verification CSVs must always be exported from the **exact same exchange and perpetual contract** configured in `config/settings.yaml` (never mix Spot vs. Perpetual feeds).

### Market Data Inputs

* Historical and live OHLCV candles (`5m`, `15m`, `1h`, `4h`, `1d`, `1w`).

* Trading volume and relative volume (`RVOL`).

* Historical and live funding rates.

* Open interest (where available from the configured exchange).

* Bid/ask spread, volatility (`ATR`), and venue-accurate maker/taker fee schedules.

## 3. System Architecture & Technology Stack

### Architecture: Modular Monolith (Phases 1-5)

Skip heavyweight distributed services (PostgreSQL, Redis, FastAPI) during initial validation. Keep clean interfaces so persistence and APIs can be upgraded cleanly in Phase 6.

```
[Exchange Adapter (CCXT + WS)]
       |
       +--> Historical Loader --> Local Parquet Store (OHLCV + Funding + OI)
       |                                 |
       +--> Live WS Collector --> Candle Finalizer (strict is_closed == True)
                                         |
                                         v
                      +-----------------------------------+
                      |        SHARED CORE PIPELINE       |
                      | 1. Indicator Engine (Pine Parity) |
                      | 2. Causal Market Structure Engine |
                      | 3. MTF Alignment & Scoring Engine |
                      | 4. Deterministic Strategy Engine  |
                      +-----------------+-----------------+
                                        | (Candidate setups only)
                                        v
                      +-----------------------------------+
                      |  5. AI Validation Gate (Phase 4)  |
                      |  Structured JSON + Pydantic Guard |
                      +-----------------+-----------------+
                                        |
                                        v
                      +-----------------------------------+
                      |  6. Risk & Sizing Engine (Hard)   |
                      +-----------------+-----------------+
                                        |
            +---------------------------+---------------------------+
            v                           v                           v
   [Signal State Machine]      [Backtester / Paper Broker]   [SQLite (WAL) DB]
            |                                                       |
            v                                                       v
   [Telegram Notifier]                                     [Streamlit Dashboard]

```

### Recommended Tech Stack

* **Language & Tooling:** Python 3.12+, `uv`, `pytest`.

* **Math & Indicators:** Pure NumPy/Pandas for Pine-parity core indicators (`MWhalekiller V2`, `ATR`, `RVOL`); optional `TA-Lib` for standard supplemental metrics.

* **Market Data:** `ccxt` (async) + `httpx` / `websockets`.

* **Storage:** Local Parquet files for time-series (`data/parquet/{exchange}/{symbol}/{timeframe}.parquet`) and SQLite in WAL mode via SQLAlchemy 2.0 for signals, journal, and paper trades (1-line migration path to PostgreSQL in Phase 6).

* **Config & Validation:** Pydantic v2, YAML (`config/settings.yaml`), `.env`.

* **AI Layer (Phase 4):** `google-genai` SDK (structured JSON schema output) behind a provider-agnostic interface.

* **Notifications & UI:** Telegram Bot API + Streamlit + Plotly.

### Planned Repository Layout

```
crypto-trading-bot/
├── SPEC.md
├── pinemwhalekiller_v2.pine
├── pyproject.toml
├── .env.example
├── .gitignore
├── config/
│   └── settings.yaml
├── data/                       # Ignored by git (Parquet + SQLite)
├── src/
│   ├── config.py
│   ├── data/
│   │   ├── exchange_client.py
│   │   └── storage.py
│   ├── indicators/
│   │   └── mwhalekiller.py
│   ├── structure/              # Phase 2
│   ├── strategy/               # Phase 2
│   ├── backtest/               # Phase 3
│   ├── ai/                     # Phase 4
│   ├── risk/                   # Phase 3-5
│   ├── notifications/          # Phase 4
│   └── paper/                  # Phase 5
├── scripts/
│   ├── fetch_history.py
│   └── verify_tv_parity.py
└── tests/

```

## 4. Primary Indicator: MWhalekiller Support/Resistance Band V2

**Source Reference:** `pinemwhalekiller_v2.pine`

**Input Series:** Closed candle `close` price (`is_closed == True`).

### Exact Mathematical Definition (Pine Script v5 Parity)

1. **Base Moving Averages:**

   * `ema_34`: Pine `ta.ema(close, 34)` with smoothing factor $\alpha = \frac{2}{34 + 1}$

   * `sma_21`: Pine `ta.sma(close, 21)` (rolling arithmetic mean of last 21 closed candles)

   * `ema_200`: Pine `ta.ema(close, 200)` with smoothing factor $\alpha = \frac{2}{200 + 1}$

2. **Mandatory Pine-Parity EMA Seeding Rule:**

   * Do **not** use raw `pandas.Series.ewm(span=L, adjust=False)` without SMA initialization.

   * Index $0$ through $L - 2$: `NaN`.

   * Index $L - 1$: arithmetic mean (`SMA`) of `close[0 : L]`.

   * Index $t \ge L$:
     

     $$
     \text{EMA}_L(t) = \alpha \cdot \text{close}(t) + (1 - \alpha) \cdot \text{EMA}_L(t - 1), \quad \alpha = \frac{2}{L + 1}
     $$

3. **Derived Band Fields:**

   * `band_upper` $= \max(\text{ema\_34}, \text{sma\_21})$

   * `band_lower` $= \min(\text{ema\_34}, \text{sma\_21})$

   * `band_mid` $= \frac{\text{ema\_34} + \text{sma\_21}}{2}$

   * `band_width` $= \text{band\_upper} - \text{band\_lower}$

   * `band_width_pct` $= \frac{\text{band\_upper} - \text{band\_lower}}{\text{close}}$

   * `band_state` (matching Pine `diFill`):

     * `+1` (`BULLISH`) if `sma_21 > ema_34`

     * `-1` (`BEARISH`) if `ema_34 > sma_21`

     * `0` (`NEUTRAL`) if equal or `NaN`

4. **Warmup & Edge-Case Rules:**

   * Fetch at least `1000` closed candles per timeframe whenever exchange history permits so `ema_200` converges cleanly.

   * If history has fewer than `200` bars (e.g., `1w` on newer perpetual listings), `ema_200` must remain `NaN` cleanly without crashing, while `band_upper`/`band_lower` still compute once at least `34` bars exist.

## 5. Phase 2 Specification: Strategy Engine, Causal Structure & MTF Alignment

### 5.1 Strict Causality & Anti-Look-Ahead Invariants

1. **Closed-Candle Confirmation:** `POTENTIAL`, `CONFIRMED`, and `INVALIDATED` transitions evaluate strictly on closed bars (`is_closed == True`). Intrabar evaluations may only emit `EARLY_WARNING`.
2. **MTF Alignment Rule:** Every higher-timeframe (HTF) indicator or structure value joined onto a lower-timeframe (LTF) bar MUST satisfy:
   `htf_bar_close_time <= ltf_bar_close_time`
   (using `pd.merge_asof(..., direction="backward")` on candle close timestamps, NEVER open timestamps without adding timeframe duration).
3. **Causal Swing Detection & S/R Zone Hygiene (Local Tops / Bottoms):**
   * A pivot high/low at index `i` (window `left=L, right=R`, default `L=3, R=3`) is ONLY known and visible to the strategy at index `i + R` (after the `R`-th confirmation bar closes).
   * Horizontal S/R zones are formed by clustering causal pivots within a tolerance of `0.35 * ATR_14` on `1h`, `4h`, and `1d`.
   * **Causal Recency Limit (`sr_max_age_bars`):** Zones expire causally relative to `as_of_time_utc` based on `last_touch_time_utc` (`confirmed_time_utc` for 1-touch zones): max `200` bars on `1h` (~8.3d), `180` bars on `4h` (~30d), and `180` bars on `1d` (~6m).
   * **Causal Breach Decay (`sr_max_zone_breaches = 3`):** Counting strictly on closed bars `<= as_of_time_utc`, each clean close transition across `[price_low, price_high]` (from `< price_low` to `> price_high` or vice versa) increments `breach_count`. Once `breach_count >= 3`, the zone becomes inactive.

### 5.2 Per-Timeframe Volatility, Chop & Band-Width Diagnostics

Computed causally on every evaluated timeframe (`5m`, `15m`, `1h`, `4h`, `1d`):

* `atr_14`: Wilder/RMA ATR(14) on closed OHLC (`ta.tr(true)`, i.e. `high - low` on bar 0).
* `rvol_20`: `volume / SMA(volume, 20)`.
* `band_width_atr = (band_upper - band_lower) / atr_14`.
* **`min_band_width_atr_setup_a = 0.15` (Band Pinch Filter):** Blocks Setup A (`A_SINGLE` and `A_DOUBLE`) when `band_width_atr < 0.15` (band compressed ahead of a cross; wait for Setup B).
* **`wide_band_caution`** (`bool`): `True` if `band_width_atr > 1.35` (configurable). Signals are tagged with a caution warning, apply a `0.5x` risk multiplier, and require strict `net_rr_tp1 >= 1.5` and `net_rr_tp2 >= 2.5`.
* **Chop / Cleanliness Filter (`is_choppy`):** Evaluated over rolling window `W = 20` closed bars:
  * `in_band_ratio`: fraction of bars whose close lies inside `[band_lower, band_upper]`.
  * `band_flip_count`: number of close transitions between `> band_upper` and `< band_lower` (ignoring in-band bars until a close exits on the opposite side).
  * `band_slope_atr`: `abs(band_mid[t] - band_mid[t - 5]) / atr_14`.
  * **`is_choppy = True`** if `in_band_ratio >= 0.45` OR `band_flip_count >= 4` OR (`band_slope_atr < 0.25` and `in_band_ratio >= 0.30`).
  * **Rule:** Never generate entries on a timeframe where `is_choppy == True`; dynamically evaluate cleaner timeframes (`15m`, `1h`, `4h`).

### 5.3 Fractal Entry Setups (Evaluated on `15m`, `1h`, `4h`; plus conditional `5m`)

Let `direction` be `LONG` (`band_state == +1` or bullish break) or `SHORT` (`band_state == -1` or bearish break).

* **Universal Confirmation Candle Quality (`counter_color_wick_ratio_min = 0.45`):** Across all setups (`A_SINGLE`, `A_DOUBLE`, `B_BREAK_RETEST`, `C_5M_FALLBACK`), the confirmation candle MUST satisfy:
  * `LONG`: bullish body (`close > open`) OR strong lower rejection wick (`lower_wick / candle_range >= 0.45` with `candle_range > 0`).
  * `SHORT`: bearish body (`close < open`) OR strong upper rejection wick (`upper_wick / candle_range >= 0.45` with `candle_range > 0`).
* **Signal Cooldown (`signal_cooldown_bars = 3`):** After a `CONFIRMED` signal at bar `i` for `(symbol, entry_tf, direction)`, suppress new `CONFIRMED` signals for that same `(symbol, entry_tf, direction)` for the next `3` bars (next eligible bar is `i + 4`).

1. **Setup A — Trend Pullback & Double Retest (`15m`, `1h`, `4h`):**
   * **Precondition:** Not choppy; `band_width_atr >= 0.15` (not pinched); trend aligned with `band_state`; no V-shape whipsaw (prior 3 bars did not close through opposite band edge).
   * **Single Retest (`tier = STANDARD`):** Closed bar touches/wicks into `[band_lower, band_upper]` and closes back outside in trend direction (`close > band_upper` for Long; `close < band_lower` for Short) with rejection wick ratio `>= 0.35` (or bullish/bearish engulfing body close away from band) and valid confirmation candle quality.
   * **Double Retest (`tier = A_PLUS`):** Touch #1 -> bounce away by `>= 0.40 * atr_14` -> Touch #2 into band within `2..12` bars without closing through opposite band edge -> confirmation close in trend direction with valid confirmation candle quality.

2. **Setup B — Break & Retest with Fakeout Filter (`15m`, `1h`, `4h`):**
   * **Step 1 (Break):** Closed bar breaks fully across band (`close > band_upper` from below for Long; `close < band_lower` from above for Short). **NO ENTRY on Step 1.**
   * **Step 2 (Retest):** Within `1..10` bars, price pulls back to touch the broken band from the new side without closing back through the opposite band edge.
   * **Step 3 (Confirmation):** Closed bar rejects away from the band in breakout direction (closes beyond Step 2 extreme or prints rejection close with `rvol_20 >= 1.1`) and satisfies confirmation candle quality.

3. **Setup C — Impulsive Move `5m` Fallback (`tier = SEMI_RISKY`, `risk_multiplier = 0.5`):**
   * **Strict Activation Gate:** ONLY active when the latest closed `15m` bar broke decisively away from the `15m` band (`distance_to_15m_band > 1.2 * atr_14_15m`) with no `15m` retest available.
   * **Trigger:** On `5m` (`is_choppy == False`), price MUST physically pull back and touch `[band_lower_5m, band_upper_5m]` and close back in impulse direction without breaching opposite `5m` band edge, satisfying confirmation candle quality. Bounces that do not touch the `5m` band are ignored (fakeout filter).

### 5.4 Hard Veto Rules (Deterministic Rejection -> `NO TRADE`)

A candidate setup is immediately rejected if ANY condition holds:

1. **HTF Band Ceiling / Floor Trap:** For a Long on LTF (`5m`/`15m`), if `1h` or `4h` `band_lower` sits overhead within `< 1.5 * sl_distance` (i.e. insufficient room before hitting opposing HTF band resistance). Symmetrical for Shorts against HTF `band_upper` support.
2. **Local Top / Bottom & Target Obstruction (`OBSTRUCTION_RR`):** After round-trip taker fees + slippage (`default: 0.12%` round-trip estimate, `net_rr = (tp_distance_pct - c) / (sl_distance_pct + c)`):
   * Distance to nearest active `TP1` obstacle leaves `net_rr_tp1 < 1.5` (never clamp `TP1` past a nearer obstacle), **OR**
   * Distance to `TP2` leaves `net_rr_tp2 < 2.0` (tightened to `net_rr_tp2 < 2.5` when `wide_band_caution == True`).
3. **Anti-Chasing / Overextension:** Entry close distance from entry-TF band edge exceeds `1.0 * atr_14`.
4. **Countertrend Lock Ladder (v1 Default):** When `allow_countertrend = False`:
   * Reject `5m` (`Setup C`) entries opposing a clean (`1h_is_choppy == False`) `1h` band trend.
   * Reject `15m` entries opposing a clean (`4h_is_choppy == False`) `4h` band trend.
   * Reject `1h` and `4h` entries opposing a clean (`1d_is_choppy == False`) `1d` band trend.
5. **Minimum SL Floor:** Reject if `sl_distance_pct < 0.35%` (`5m`/`15m`) or `< 0.50%` (`1h`/`4h`) to prevent fee-drag distortion.

### 5.5 Deterministic Risk, SL, TP & Trade Management

* **Stop-Loss (`sl_price`):**
  * Long: `min(band_lower - 0.30 * atr_14, retest_swing_low - 0.15 * atr_14)`
  * Short: `max(band_upper + 0.30 * atr_14, retest_swing_high + 0.15 * atr_14)`
* **Position Sizing (Fixed Fractional Risk):**
  * Base `risk_per_trade_pct = 0.01` (`1.0%` of equity); multiplied by `0.5` for Setup C (`SEMI_RISKY`) and multiplied by `0.5` for `wide_band_caution == True` (**stacked**: `0.25%` when both apply simultaneously).
  * `notional_usd = (equity * effective_risk_pct) / (sl_distance_pct + est_round_trip_cost_pct)`
  * Hard max notional leverage cap (`max_leverage = 10.0` in v1 config, deterministic).
* **Take-Profit & Exit Structure (by `entry_tf`):**
  * For `5m` / `15m`:
    * `TP1` obstacles: unbroken `entry_tf` swings + opposing `1h` band + active `1h_sr_zone` + active `4h_sr_zone` (fallback `1.5R` net ONLY if clear; requires `net_rr_tp1 >= 1.5`).
    * `TP2` targets (strictly beyond `TP1`): opposing `4h` band + active `4h_sr_zone` + active `1d_sr_zone`, or fallback `3.0R` net (requires `net_rr_tp2 >= 2.0`, or `>= 2.5` when `wide_band_caution == True`).
  * For `1h` / `4h`:
    * `TP1` obstacles: unbroken `entry_tf` swings + next opposing HTF band (`4h` for `1h`, `1d` for `4h`) + active `1h_sr_zone` (for `1h` only) + active `4h_sr_zone` + active `1d_sr_zone` (fallback `1.5R` net ONLY if clear; requires `net_rr_tp1 >= 1.5`).
    * `TP2` targets (strictly beyond `TP1`): next opposing HTF band + active `4h_sr_zone` + active `1d_sr_zone`, or fallback `3.0R` net (requires `net_rr_tp2 >= 2.0`, or `>= 2.5` when `wide_band_caution == True`).
  * **Band-Trailing / Early Invalidation:** If a closed candle on the entry timeframe closes strictly through the opposite side of the entry band, emit `INVALIDATED` / early exit.

### 5.6 Signal Output Schema & State Machine

Every evaluated setup emits a strictly typed Pydantic `TradeSignal`:

* **States:** `EARLY_WARNING` (intrabar touch only), `POTENTIAL` (Touch #1 or Break detected), `CONFIRMED` (closed-candle entry passed all vetos), `INVALIDATED` (band breach or setup timeout).
* **Fields:** `signal_id`, `timestamp_utc`, `symbol`, `entry_tf`, `setup_type` (`A_SINGLE`, `A_DOUBLE`, `B_BREAK_RETEST`, `C_5M_FALLBACK`), `direction` (`LONG`/`SHORT`), `tier` (`A_PLUS`, `STANDARD`, `SEMI_RISKY`), `state`, `entry_price`, `sl_price`, `tp1_price`, `tp2_price`, `net_rr_tp1`, `net_rr_tp2`, `effective_risk_pct`, `wide_band_caution`, `htf_confluence_score` (`0..100`), `veto_reasons` (`list[str]`), `metadata` (band widths, chop flags, nearby S/R levels).

## 6. AI Validation Engine (Phase 4)

* **Trigger:** Invoked **only** when the deterministic Strategy Engine flags a valid candidate setup (keeps API cost near zero and prevents spam).

* **Inputs:** Compact JSON snapshot containing normalized MTF states, band distances in `ATR`, `RVOL`, nearby causal S/R levels, calculated entry/SL/TP/R:R, and optional rendered chart image.

* **Structured Output Schema (Pydantic-enforced):**

  * `decision`: `LONG` | `SHORT` | `NO_TRADE`

  * `confidence_score`: `1-10` (qualitative rank only — never treated as calibrated probability)

  * `setup_grade`: `A+` | `A` | `B` | `REJECT`

  * `supporting_evidence`: list of concise factual points

  * `rejection_reasons`: list of risks or veto flags

  * `invalidation_conditions`: explicit objective invalidation criteria

* **Explicit Bias:** System prompt enforces `NO_TRADE` as the default verdict.

* **Validation Constraint:** LLMs must **not** be backtested on historical pretraining periods (look-ahead contamination). AI value-add is measured strictly via prospective A/B logging in Phase 5 (**Deterministic-Only vs. AI-Filtered** paper equity curves).

## 7. Risk Management & Paper Execution

All sizing and limits are deterministic and cannot be bypassed by AI output:

* **Stop-Loss Placement:** Per Section 5.5 — beyond the opposite edge of the entry-timeframe band (`0.30 * ATR_14` buffer) or retest swing extreme (`0.15 * ATR_14` buffer) to reduce wick stop-outs.

* **Minimum Viability Filter:** Reject any setup where after round-trip taker fees and slippage (`default: 0.12%`) `net_rr_tp1 < 1.5` (to nearest opposing local top/bottom or opposing `1h` band) OR `net_rr_tp2 < 2.0` (`< 2.5` when `wide_band_caution == True`), or where an opposing HTF band/S&R zone blocks clear room to target.

* **Position Sizing Formula:**
  

  $$
  \text{NotionalUSD} = \frac{\text{Equity} \times \text{EffectiveRiskPct}}{\text{SLDistancePct} + \text{EstRoundTripCostPct}}
  $$

* **Hard Guardrails (Configurable in YAML):**

  * Base risk per trade: `1.0%` (`0.01` of equity); `0.5x` for `SEMI_RISKY` (Setup C) and `0.5x` for `wide_band_caution == True` (stacked to `0.25%` when both apply simultaneously)

  * Max daily loss circuit breaker: `3.0%` (configurable in YAML)

  * Max concurrent positions & max per-asset exposure

  * Hard max notional leverage cap: `10.0x` in v1 config (deterministic, configurable in YAML)

  * Cooldown period after consecutive losses + manual emergency shutdown flag

## 8. Signal Lifecycle & Telegram Notifications

Every candidate setup receives a deterministic `signal_id` (e.g., `BTCUSDT_15M_LONG_20261126T1200`) governed by a finite state machine to eliminate duplicate alert spam:

`EARLY_WARNING` -> `POTENTIAL` -> `CONFIRMED` -> (`INVALIDATED` | `CLOSED`)

Telegram dispatches only on state transitions and scheduled performance summaries, including asset, direction, current price, entry zone, SL, TP levels, net R:R, MTF alignment summary, AI verdict, and objective invalidation level.

## 9. Backtesting & Validation Standards (Phase 3)

* **Cost Realism:** Include venue maker/taker fees, configurable slippage, and 8-hour perpetual funding payments.

* **Intrabar Fill Ordering:** Use pessimistic ordering (assume SL fills before TP if both lie within a single candle's high-low range) or drill down to lower-timeframe bars where available.

* **Validation Protocol:** Chronological train / validation / out-of-sample splits and walk-forward evaluation across trending vs. ranging regimes.

* **Mandatory Metrics:** Total Return, Win Rate, Profit Factor, Expectancy, Max Drawdown, Average Win/Loss, Sharpe Ratio, Sortino Ratio, Trade Count, and breakdown by asset, timeframe, and setup type.

### 9.1 Phase 3 Deterministic Backtest Invariants

1. **Zero Look-Ahead Entry (A/B Variants):**
   * **Variant A (`closed_candle` baseline):** A `CONFIRMED` signal on closed bar `i` enters strictly at `open[i + 1]` with `taker_fee_pct` (`0.05%`) and adverse `slippage_pct` (`0.02%`). Never fill on signal bar `i`. Skip cleanly if `open[i + 1]` already gapped past `sl_price` (`SKIPPED_GAP_PAST_SL`) or `tp1_price` (`SKIPPED_GAP_PAST_TP1`).
   * **Variant B (`causal_limit` A/B test):** After a `CONFIRMED` signal on bar `i`, place a passive Post-Only limit order from bar `i + 1` up to `limit_order_ttl_bars` (`2` bars) at the exact already-known band edge of bar `i` (`band_upper[i]` for `LONG`, `band_lower[i]` for `SHORT`), with `maker_fee_pct` (`0.02%`) and `0.0` slippage. If `open[i + 1]` gaps past `limit_price` (`open < limit` for `LONG`, `open > limit` for `SHORT`), reject as `EXPIRED_POST_ONLY`. Unfilled orders after TTL expire (`EXPIRED_TTL`). On fill, causally recalculate position size from current equity and `limit_price` while enforcing `max_leverage`.
2. **Pessimistic Intrabar Fill Ordering:**
   * Before `TP1`: only hard `SL` is active (no premature band-invalidation exit before `TP1`). If both `SL` and `TP1` fall inside `[low, high]` of the same bar, **`SL` always fills first**.
   * On a Variant B fill bar `j`: if both `limit_price` and `SL` lie inside `[low[j], high[j]]`, **`SL` triggers immediately** on bar `j`. Without tick data, `TP1` and `TP2` are **never** filled on the same bar `j` as the limit entry (evaluated starting from `j + 1`).
3. **Exact Cost & PnL Accounting Identity (Zero Slippage Double-Counting):**
   * `gross_pnl_usd` is computed strictly from un-slipped `raw_entry_price` and `raw_exit_price`.
   * `slippage_usd >= 0` is total entry + exit adverse slippage in USD; `fees_usd >= 0` is total entry + exit venue fees in USD; `funding_pnl_usd` is signed (`+` received, `-` paid).
   * Every closed trade must satisfy to float precision (`1e-9`):
     $$\text{net\_pnl\_usd} = \text{gross\_pnl\_usd} - \text{slippage\_usd} - \text{fees\_usd} + \text{funding\_pnl\_usd}$$
4. **TP1 Partial Scale-Out, Breakeven Stop & Runner Exit:**
   * When `TP1` triggers on bar `k` (without `SL`), close `tp1_partial_pct` (`50%`) at `tp1_price` (`maker_fee_pct`, `0.0` slippage).
   * Strictly starting on bar **`k + 1`** (preventing same-bar chaining or phantom BE stop-outs without tick data), evaluate the remaining `50%` runner in strict order:
     1. **`BE_STOP` (checked first, pessimistic):** `entry_fill * (1 + breakeven_fee_buffer_pct)` for `LONG` / `entry_fill * (1 - breakeven_fee_buffer_pct)` for `SHORT` (stop-market: `taker_fee_pct` + adverse `slippage_pct`, gap-aware `min(open, be)` / `max(open, be)`).
     2. **`TP2`:** passive limit at `tp2_price` (`maker_fee_pct`, `0.0` slippage).
     3. **`BAND_INVALIDATION` (when `runner_band_invalidation_exit == True`):** closed bar `m >= k + 1` with `close[m] < band_lower[m]` (`LONG`) or `close[m] > band_upper[m]` (`SHORT`), exited at `close[m]` (`taker_fee_pct` + adverse `slippage_pct`).
5. **8-Hour Perpetual Funding Accrual & Honesty Rule:**
   * Apply every 8h funding record with timestamp strictly in `(entry_time_utc, exit_time_utc]`, using `100%` entry notional while `t_f <= tp1_time_utc` (or if `TP1` was never hit) and `50%` notional for `t_f > tp1_time_utc`. `LONG` pays positive rates (`-notional * rate`); `SHORT` receives positive rates (`+notional * rate`).
   * **Never fabricate or extrapolate** funding rates outside the exchange's public retention window; charge `0.0` for unavailable 8h timestamps and report `funding_coverage_pct`, `matched_funding_events`, and `missing_funding_events` explicitly.
6. **Strict Chronological IS/OOS Split & Portfolio Reporting:**
   * Chronological `70%` In-Sample / `30%` Out-of-Sample splits (`oos_split_ratio = 0.30`, **NEVER** shuffled) are computed and evaluated **strictly per timeframe** (each rebased from `initial_equity_usd = $10,000`), because `5m`/`15m`/`1h`/`4h` span different historical windows.
   * **Never mix per-TF IS/OOS labels from different calendar cutoffs** into one combined portfolio IS/OOS table. The combined multi-stream portfolio reports full compounding equity, `max_concurrent_open_positions`, and `max_open_risk_pct` (peak simultaneously open `initial_risk_usd / equity`).
   * Annualized `sharpe_ratio` (and `sortino_ratio`) are computed over **all calendar days** in the backtest window, padding flat days with `0.0` daily return before scaling by $\sqrt{365}$.

## Dual-Track System Architecture (v0.4+)

The codebase maintains a single shared infrastructure (`src/data`, `src/indicators`, `src/risk`, `src/backtest`, Telegram/SQLite alerts) serving two strictly isolated tracks tagged by `strategy_id`:

1. **Track 1A — `trend_breakout_v1` (Autonomous Mechanical Track):**
   - Goal: Statistically validated positive net expectancy across a multi-asset liquid perp basket (`BTC`, `ETH`, `SOL`, `BNB`, `XRP`, `LINK`, `AVAX`) on `4h` / `1d`.
   - Gate: Must pass chronological Rolling Walk-Forward validation (`NetPF >= 1.25`, `MaxDD <= 20%`, majority of assets profitable) before paper-trading deployment.

2. **Track 2 — `mwhalekiller_scanner_v1` (Discretionary Scanner & Risk Assistant):**
   - Goal: Surface `1h`/`4h` `B_BREAK_RETEST` setups alongside causal `1W` macro S/R zones and deterministic position sizing/SL levels via Telegram.
   - Gate: Explicit human-in-the-loop approval required; never treated as an autonomous positive-expectancy strategy unless the user's logged `TAKEN` vs. `SKIPPED` paper journal proves positive discretionary edge.

### Track 1A Frozen Specification (`trend_breakout_v1` — Phase 3 PASSED)

- **Scope:** 7 liquid OKX USDT perpetual futures (`BTC`, `ETH`, `SOL`, `BNB`, `XRP`, `LINK`, `AVAX`) on **`1d` closed candles only** (`00:00 UTC` evaluation, fill on next bar `open`).
- **Frozen Parameters (Zero Adaptive Re-Optimization):**
  - `entry_lookback (N) = 40` (`close[i] > max(high[i-40..i-1])` for LONG; `< min(low[i-40..i-1])` for SHORT)
  - `macro_ema_period = 200` (causal `1d EMA 200`: LONG only if `close[i] > ema_200[i]`, SHORT only if `close[i] < ema_200[i]`)
  - `atr_sl_mult (k) = 3.0` (`initial_sl = close[i] ± 3.0 * ATR_14[i]`, `min_sl_pct = 0.005`)
  - `exit_mode = "donchian_half"` (`M = 20` causal monotonic trailing stop: `min(low[b-19..b])` for LONG / `max(high[b-19..b])` for SHORT; no fixed TP cap)
- **Risk & Concurrency:** `risk_per_trade_pct = 0.01` (optional live/paper conservative cap `0.0075`), `max_leverage = 10.0`, `max_concurrent_positions_per_symbol = 1`.
- **AI Filter Policy:** **Disabled by design** on Track 1A to preserve fat-tail breakout expectancy.
- **Phase 3 Validation Result (3-Year OOS, 2023-12 to 2026-12, `Median Fixed N=40, k=3`):**
  - **All trades (`incl. EOD`):** `115` trades, `Win% 49.6%`, `NetExpR +0.589R`, `NetPF 2.83` (`2.66` under `-0.01%/8h` Long funding stress), `Net +$8,088.71 (+80.89%)` (`+$7,396.73` stress), `MaxDD 14.88%` (`15.15%` stress), `Sharpe 1.15` (`1.09` stress), `7/7` coins profitable, all 4 calendar years positive, both LONG (`PF 2.50`) and SHORT (`PF 3.00`) profitable.
  - **Closed-only (`ex-EOD`, `exit_reason != END_OF_DATA`):**
    - `Median Fixed (N=40, k=3)`: `108` trades, `Win% 46.3%`, `NetExpR +0.455R`, `NetPF 2.19` (`2.05` stress), `Net +$5,261.42 (+52.61%)` (`+$4,677.60` stress), `MaxDD 14.88%` (`15.15%` stress), `Sharpe 1.01` (`0.93` stress), `7/7` coins profitable — **PASS** on all 3 gates.
    - `Adaptive WF` reference (`ex-EOD`): `158` trades, `Win% 41.1%`, `NetExpR +0.284R`, `NetPF 1.81` (`1.72` stress), `Net +$4,776.18 (+47.76%)` (`+$4,253.83` stress), `MaxDD 11.02%` (`11.50%` stress), `Sharpe 0.96` (`0.89` stress), `7/7` coins profitable — **PASS** on all 3 gates.
  - **Honesty Footnotes:**
    1. Calendar year `2023` is partial: covers December 2023 only (`6` trades, `+$109.65`).
    2. `7` of `115` trades were still open `END_OF_DATA` positions marked-to-market on `2026-12-05` (contributing `+$2,827.29` of `+$8,088.71`), and `funding_coverage_pct = 11.8%` (`6.7%` ex-EOD) due to OKX's ~3-month public REST funding retention window (missing 8h events are booked at `0.0`, never fabricated; conservative `-0.01%/8h` Long stress test reported alongside).
  - **Status:** Eligible for Phase 5 paper trading & Telegram alerts (which provides true forward blind validation).

## Phase 5 — Dual-Track Paper Trading & Telegram Alert Engine (v0.5)

Phase 5 transitions validated infrastructure into forward blind paper trading and structured Telegram alerting (**zero live order execution**; `src/data/exchange_client.py` remains 100% read-only). Both tracks share a single stdlib SQLite ledger (`src/state/db.py`, default path `data/state/bot_state.db` under git-ignored `/data/`) and Telegram notifier (`src/notifications/telegram.py`), strictly isolated by `strategy_id`:

- **Phase 5A — Track 1A Autonomous Paper Runner (`strategy_id = "trend_breakout_v1"`):**
  - Daily `00:00 UTC` closed-candle runner (`src/paper/track1a_runner.py`, CLI `scripts/run_track1a_paper.py`) executing the frozen `1d` `donchian_half` parameters (`N=40`, `k=3.0`, `macro_ema_period=200`, `M=20`, `risk_per_trade_pct=0.01`, `max_leverage=10.0`, `initial_equity_usd=10000.0`, `ai_enabled=false`) across the 7 liquid OKX USDT-perps (`BTC`, `ETH`, `SOL`, `BNB`, `XRP`, `LINK`, `AVAX`).
  - Reuses canonical indicator, sizing, slippage, funding accrual, stop-exit, and trailing-ratchet helpers directly from `src/strategy/trend_breakout.py` (exact `<= 1e-9` paper-vs-backtest parity).
  - Hard DB-level guards: `UNIQUE(strategy_id, symbol, timeframe, signal_bar_close_time_utc)` on `signals` (idempotency), `UNIQUE(strategy_id, symbol)` on `paper_positions` (`max_concurrent_positions_per_symbol = 1` across all timeframes), `UNIQUE(strategy_id, signal_id)` on `paper_trades`.
  - Read-only `open[i + 1]` lookup on the newly opened running bar via `fetch_open_candle_open_price()` (unclosed candles are **never** written to Parquet), with explicit `SIGNAL_CLOSE_FALLBACK` logging if unavailable.
  - Emits `ENTRY_CONFIRMED`, `STOP_TRAILED`, `POSITION_CLOSED`, and `DAILY_HEARTBEAT` alerts **after** atomic SQLite commit (`BEGIN IMMEDIATE`) so a Telegram outage can never corrupt paper state. Secrets (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`) are read strictly from environment variables / `.env` (existing OS env vars always take precedence; never stored in YAML or git).

- **Phase 5B — Track 2 Auto-Paper Engine & Discretionary Review Journal (`strategy_id = "mwhalekiller_scanner_v1"`):**
  - Built directly on top of the Phase 5A shared SQLite ledger (`PRAGMA user_version = 2`, lossless migration from v1) and Telegram notifier stack — strictly isolated from Track 1A via `strategy_id` with its own virtual `initial_equity_usd=10000.0` (read-only exchange access; **zero live order execution**).
  - **Watchlist:** `BTC/USDT:USDT`, `ETH/USDT:USDT`, `SOL/USDT:USDT`, `ZEC/USDT:USDT`. Supports variable OKX perpetual funding intervals (`1h`, `2h`, `4h`, `8h` — positive integer hours dividing 24, strictly ascending, 0 duplicates, 0 NaN/inf) so `ZEC/USDT:USDT` (`4h` / dynamic `1h`) validates and accrues cleanly without breaking Track 1A `8h` compatibility.
  - **Execution Timeframes & Strict Priority Ladder (`4h > 1h > 15m`):**
    - `4h` (priority `1`): `risk_per_trade_pct=0.01` (`1.0%`), `min_sl_pct=0.0050`, normal Telegram notification (`silent=false`).
    - `1h` (priority `2`): `risk_per_trade_pct=0.0075` (`0.75%`), `min_sl_pct=0.0050`, normal Telegram notification (`silent=false`).
    - `15m` (priority `3`): `risk_per_trade_pct=0.005` (`0.5%`), `min_sl_pct=0.0035`, silent Telegram notification (`silent=true` / `disable_notification=True`, `[LOW PRIO · 15m]`), **mandatory causal HTF alignment** (`htf_1h_band_state == direction` and `htf_4h_band_state == direction` on closed bars `<= signal_bar_close_time_utc`).
    - Reuses canonical `src/indicators/mwhalekiller.py` and `src/strategy/engine.py` (with `require_ema200_warmup=true` enabled on Track 2 to block `< 200`-bar `NaN` warmup signals). Logs all valid setups by default (`allowed_setup_types=["B_BREAK_RETEST", "A_DOUBLE", "A_SINGLE"]`, configurable) tagged by `setup_type` for segmented forward analysis.
    - Enforces `UNIQUE(strategy_id, symbol)` (`max_concurrent_positions_per_symbol = 1` across all timeframes): when `4h` or `1h` is already open or opens in the same cycle, lower-priority candidate signals on the same symbol are recorded as `SKIPPED_CONCURRENT` without Telegram alert spam.
  - **Causal `1D` / `1W` Macro S/R Context (`src/structure/macro_sr.py`):**
    - Deterministic `left=4, right=4` swing pivots on closed `1d` and `1w` candles (visible strictly after closing bar `pivot + 4`), joined causally with `htf_close_time_utc <= ltf_close_time_utc` (`0%` look-ahead bias).
    - Records nearest macro support/resistance distances in alert context and `signals.metadata_json`; gracefully handles shorter OKX listings (e.g. `ZEC` `1w`) without crashing via an explicit `limited_1w_history` flag.
  - **24/7 Auto-Paper Execution & Full `simulator.py` Exit Parity:**
    - Every valid setup automatically opens a paper position in SQLite without ever blocking on user input, managing open positions chronologically on the smallest available closed bars (`15m`, pessimistic `SL`-before-`TP1` and `BE_STOP`-before-`TP2`): `50%` maker partial at `TP1` (`0` slippage), move stop to `BE + breakeven_fee_buffer_pct`, runner exit at `TP2` maker or closed-bar `entry_tf` band invalidation (evaluated strictly on the position's own `entry_tf` close), verified by the `<= 1e-9` net-PnL accounting identity.
  - **Optional Human Review Tagging (`UNREVIEWED` / `TAKEN` / `SKIPPED`):**
    - Inline Telegram `TAKEN` / `SKIPPED` buttons attached to entry alerts; non-blocking callback polling (`--poll-tags`, idempotent via `telegram_update_offset`) updates `user_decision` atomically across `signals`, `paper_positions`, and `paper_trades` for independent performance reporting (`All Auto-Paper` vs `TAKEN-only` vs `SKIPPED-only` vs `UNREVIEWED`).
    - *Honesty Rule:* The Phase 3 blind 30% OOS slice for MWhalekiller remains spent and is never reused for tuning; Track 2 collects fresh forward blind paper data.

## 10. Phased Development Roadmap & Verification Gates

Work strictly one phase at a time. Never advance until the current phase's exit gate is verified.

### PHASE 1 — Foundation, Market Data & TV Parity *(COMPLETED — commit 559a0dc)*

* **Scope:**

  * Modular Python 3.12+ repo skeleton (`pyproject.toml`, `config/settings.yaml`, `.env.example`, `.gitignore`).

  * `src/config.py`: Pydantic v2 YAML config loader.

  * `src/data/exchange_client.py`: Async `ccxt` adapter for USDT perpetual futures with pagination, rate-limit protection, historical OHLCV + funding downloads, and strict stripping of incomplete (open) candles using UTC timestamps.

  * `src/data/storage.py`: Parquet read/write/incremental update + integrity validator (no duplicates, monotonic UTC ordering, gap detection).

  * `src/indicators/mwhalekiller.py`: Exact Pine-parity implementation of `MWhalekiller Support/Resistance Band V2` (`ema_34`, `sma_21`, `ema_200`, `band_upper`, `band_lower`, `band_mid`, `band_width`, `band_width_pct`, `band_state`).

  * `scripts/fetch_history.py` & `scripts/verify_tv_parity.py`.

  * Unit tests (`pytest`) covering Pine EMA SMA-seeding, band state logic, `< 200` bar `NaN` safety, gap detection, open-candle stripping, and CSV parity check.

* **Mandatory Exit Gate:**

  * `>= 1000` closed candles downloaded and validated (zero gaps/duplicates) for `BTC/USDT:USDT`, `ETH/USDT:USDT`, `SOL/USDT:USDT` across `5m, 15m, 1h, 4h, 1d, 1w`.

  * All `pytest` tests pass.

  * Numeric parity against an exported TradingView CSV (same exchange & perp contract) shows relative error `< 0.01%` (`< 1e-4`) on `ema_34`, `sma_21`, and `ema_200` after warmup.

### PHASE 2 — Strategy, Causal Structure & MTF Engine *(COMPLETED — commit 4816d99)*

* Implement causal swings, S/R zones, volatility/chop diagnostics, close-time MTF alignment & confluence scoring, deterministic risk calculator, and Setups A/B/C state machine with all 5 hard vetos.

* **Exit Gate:** Zero look-ahead unit tests pass; visual spot-check on 20+ Plotly charts matches manual chart analysis.

### PHASE 3 — Backtesting & Statistical Validation *(COMPLETED — Track 1A PASSED, commit afbc5f9)*

* Build causal backtester with fees, slippage, funding, pessimistic intrabar resolution, and walk-forward reports.

* **Exit Gate:** Verified metrics report across all assets/regimes. If deterministic edge is negative after fees, refine rules before Phase 4.

### PHASE 4 — AI Validation Gate & Telegram Alerts

* Implement Gemini structured-output validation layer, hard Pydantic guards, and lifecycle-deduplicated Telegram bot.

* **Exit Gate:** Tests verify AI cannot override risk rules or invent prices; replay on 30 unseen setups produces clean, non-spammy alerts.

### PHASE 5 — Real-Time Paper Trading & Streamlit Dashboard

* Live WebSocket runner with auto-reconnect/backfill, paper broker, SQLite journal, and Streamlit dashboard comparing Deterministic-Only vs. AI-Filtered equity curves.

* **Exit Gate:** 2-4 weeks (or 50+ setups) of stable paper trading with statistical verdict on AI filter value-add.

### PHASE 6 — Cloud Deployment & Monitoring

* Containerized 24/7 deployment, Telegram health heartbeats, daily summaries, automatic crash recovery, optional PostgreSQL upgrade.

### PHASE 7 — Optional Live Trading *(LOCKED)*

* Unlocked only after Phase 5-6 validation, explicit user authorization, micro-size canary testing, and verified emergency kill-switch.
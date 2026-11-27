# Project Specification: AI-Powered Crypto Futures Signal & Analysis Bot

**Version:** 0.1 (Phase 1 Ready — Strategy Draft from Walkthrough Part 1)

**Status:** Active Development — **Current Phase: Phase 1 (Foundation & Data Parity)**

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

## 5. Trading Strategy Specification (Draft v0.1 — Extracted from Part 1)

*Note: Strategy rules will be finalized after Walkthrough Part 2 (veto rules, skipped setups, and exact exit rules) before Phase 2 coding begins. Start with orthogonal core inputs (`MWhalekiller V2`, `ATR_14`, `RVOL`, causal swings/S&R) to avoid indicator bloat and overfitting.*

### Entry Setups (Deterministic Candidates)

All setups prohibit chasing extended impulse candles far from the band.

1. **Setup A — Trend Pullback & Double Retest (`15m` Primary)**

   * **Precondition:** Price trend aligned with band slope and `ema_200` (`close > band_upper` for Long; `close < band_lower` for Short).

   * **Single Retest:** Closed candle penetrates/touches `[band_lower, band_upper]` and closes back outside in trend direction with rejection wick (`wick_ratio >= [TBD, default 0.40]`).

   * **Double Retest (A+ Priority):** Touch 1 -> bounce away by at least `[TBD, default 0.5] * ATR_14` -> Touch 2 into band without closing through the opposite band edge -> confirmation close in trend direction.

2. **Setup B — Break & Retest with Fakeout Filter (`15m` Primary)**

   * **Step 1 (Break):** Candle closes decisively across the full band (`close < band_lower` for Short / `close > band_upper` for Long). **Do not enter on Step 1.**

   * **Step 2 (Retest):** Price pulls back to touch the broken band from the new side without reclaiming the opposite band edge.

   * **Step 3 (Confirmation):** Closed candle breaks past the Step 1 extreme (or prints a strong rejection close away from the band with `RVOL >= [TBD, default 1.2]`).

3. **Setup C — Impulsive Move `5m` Fallback (Momentum Continuation)**

   * **Trigger Condition:** `15m` breaks decisively through the `15m` band with distance from band exceeding `[TBD, default 1.0] * ATR_14` (moving too fast for a `15m` retest).

   * **Execution:** Drop to `5m`; wait for one or more touches/rejections against the `5m` band without closing back across the opposite edge of the `5m` band.

   * **1m Chart Exclusion:** Do not stream `1m` candles for momentum judgment; quantify impulse strength objectively on `5m`/`15m` via `RVOL` and candle body-to-range ratio.

### Multi-Timeframe (MTF) Hierarchy & Scoring

Each timeframe outputs a directional state $S_{\text{tf}} \in \{-1, 0, +1\}$ combined into a weighted score in $[-100, +100]$:

| Timeframe | Role | Initial Weight | Function | 
| ----- | ----- | ----- | ----- | 
| `1w` | Macro Bias | 10% | Macro S/R flip zones & liquidity clusters | 
| `1d` | Primary Trend | 20% | Dominant trend, local tops/bottoms S/R zones, macro band overlap | 
| `4h` | Intermediate Confirmation | 30% | Active trend alignment & secondary dynamic TP magnet (`TP2`) | 
| `1h` | Setup Anchor & Confluence | 25% | High-conviction break/retest confluence & primary dynamic TP (`TP1`) | 
| `15m` | Execution Trigger | 15% | Primary band retest / break-and-retest execution | 
| `5m` | Fast-Move Fallback | Gate Only | Used strictly for Setup C when `15m` moves too fast | 

* **Macro Confluence Bonus:** Overlap between a causal `1d`/`1w` horizontal S/R flip zone and the `1d` or `4h` MWhalekiller band marks a high-priority reaction zone.

* **Countertrend Policy:** Countertrend setups are not automatically rejected, but require stricter gates: location at a confirmed `4h`/`1d` S/R extreme or liquidity sweep, lower-TF Change of Character (`CHoCH`), higher minimum R:R ($\ge 3.0$), and halved risk size ($0.5\times$).

### Open Items / TBD (Pending Part 2 Video)

* Explicit **veto rules** from skipped/bad setups (chop filters, news/volatility spikes, band compression limits).

* Exact **take-profit scaling** (`TP1` partial percentage and breakeven SL trigger).

* Exact **time-stop / early-close rule** when price drifts back into the band without hitting hard SL.

* Cross-market macro overlays (SPX / Gold) are deferred until after Phase 3 proves standalone crypto edge.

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

* **Stop-Loss Placement:** Beyond the opposite edge of the entry-timeframe band (or retest swing extreme) plus a volatility buffer ($0.25$ to $0.35 \times \text{ATR}_{14}$) to reduce wick stop-outs.

* **Minimum Viability Filter:** Reject any setup where net Risk/Reward after round-trip taker fees and slippage is $< 2.0$, or where an opposing `1h` band or `1d` S/R zone blocks clear room to target.

* **Position Sizing Formula:**
  

  $$
  \text{RiskAmount} = \text{Equity} \times \text{RiskPct}, \quad \text{Qty} = \frac{\text{RiskAmount}}{\vert{}\text{Entry} - \text{SL}\vert{} + \text{EstFeesAndSlippage}}
  $$

* **Hard Guardrails (Configurable in YAML):**

  * Risk per trade: `[TBD, default 0.5%-1.0%]`

  * Max daily loss circuit breaker: `[TBD, default 3.0%]`

  * Max concurrent positions & max per-asset exposure

  * Hard effective leverage cap (e.g., $\le 3\times$ to $5\times$)

  * Cooldown period after consecutive losses + manual emergency shutdown flag

## 8. Signal Lifecycle & Telegram Notifications

Every candidate setup receives a deterministic `setup_id` (e.g., `BTCUSDT_15M_LONG_20261126T1200`) governed by a finite state machine to eliminate duplicate alert spam:

`EARLY_WARNING` -> `POTENTIAL_SETUP` -> `CONFIRMED` -> (`INVALIDATED` | `CLOSED`)

Telegram dispatches only on state transitions and scheduled performance summaries, including asset, direction, current price, entry zone, SL, TP levels, net R:R, MTF alignment summary, AI verdict, and objective invalidation level.

## 9. Backtesting & Validation Standards (Phase 3)

* **Cost Realism:** Include venue maker/taker fees, configurable slippage, and 8-hour perpetual funding payments.

* **Intrabar Fill Ordering:** Use pessimistic ordering (assume SL fills before TP if both lie within a single candle's high-low range) or drill down to lower-timeframe bars where available.

* **Validation Protocol:** Chronological train / validation / out-of-sample splits and walk-forward evaluation across trending vs. ranging regimes.

* **Mandatory Metrics:** Total Return, Win Rate, Profit Factor, Expectancy, Max Drawdown, Average Win/Loss, Sharpe Ratio, Sortino Ratio, Trade Count, and breakdown by asset, timeframe, and setup type.

## 10. Phased Development Roadmap & Verification Gates

Work strictly one phase at a time. Never advance until the current phase's exit gate is verified.

### PHASE 1 — Foundation, Market Data & TV Parity *(CURRENT PHASE)*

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

### PHASE 2 — Strategy, Causal Structure & MTF Engine

* Finalize veto & exit rules from Part 2; implement causal swings, BOS/CHoCH, S/R zones, MTF scoring, and Setups A/B/C state machine.

* **Exit Gate:** Zero look-ahead unit tests pass; visual spot-check on 20+ Plotly charts matches manual chart analysis.

### PHASE 3 — Backtesting & Statistical Validation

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
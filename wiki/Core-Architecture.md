# Core Architecture

This page explains how `dandelion-trade-core` is designed, why its safety guardrails exist, and where every module lives inside `src/`.

## Design Rules (Architecture V2)

| Rule | What it means in practice |
| :--- | :--- |
| **Zero Generative AI in Execution** | No LLM calls anywhere in market scanning, scoring, risk sizing, or order placement. Identical inputs always produce identical outputs (aside from explicit RNG jitter in wave scheduling, which accepts a seeded `random.Random`). |
| **Non-Discretionary Tooling** | You supply the strategy rules, weights, activation thresholds, and risk budgets. The engine evaluates them strictly as written. |
| **Strict Market Isolation** | Execution is restricted to centralized **linear perpetual futures** (`BASE/QUOTE:SETTLE`, e.g., `BTC/USDT:USDT`). Spot, options, and inverse contracts are rejected by `CCXTFuturesAdapter`. Non-CEX venues (like `hyperliquid`) cannot be selected for execution. |
| **Approved Quantitative Libraries** | Technical indicators come exclusively from `TA-Lib` (with strict warm-up `None` guards and NaN filtering). Exchange access uses `ccxt`. Unofficial scrapers and `pandas-ta` are disallowed. |
| **Contradictory Rule Prevention** | A single `StrategyProfile` enforces one `StrategyRegime` and one `direction` (`LONG` or `SHORT`), and rejects contradictory RSI triggers (for example, `MOMENTUM_BREAKOUT` + `LONG` cannot require oversold RSI `<= 35`). |
| **Liquidity & Self-Front-Running Protection** | Aggregate multi-account notional per wave is hard-capped at **5%** of available L2 orderbook liquidity within a **±0.5%** spread band. Batches are interleaved round-robin with **50–300 ms** jitter and requoted before each subsequent dispatch. |
| **Zero-Trust Security** | API keys require `Read` + `Futures Trade`, forbid `Withdraw` and `Internal Transfer`, and require IP whitelisting. Stored payloads use AES-256-GCM Envelope Encryption with Additional Authenticated Data (AAD). |
| **Immutable Audit Trail** | Decisions, wave allocations, execution telemetry, and security audit events are designed as append-only records (enforced by duplicate-ID rejection in memory and by PostgreSQL triggers in `schema.sql`). |

---

## Repository & Module Map

```text
src/
├── pipeline.py                  # Single-account paper-trading orchestrator
├── models/
│   └── schemas.py               # Core Pydantic v2 schemas (Candle, OrderbookSnapshot, SignalDecision, PaperOrder)
├── indicators/
│   └── talib_wrapper.py         # TA-Lib EMA/RSI/ADX/ATR + L2 orderbook imbalance (±0.5% band)
├── engine/
│   └── scoring_engine.py        # StrategyProfile validation + WeightedScoringEngine (0–100)
├── regime/
│   └── mtf_regime.py            # Causal multi-timeframe regime classifier with hysteresis & funding crowding
├── risk/
│   └── position_sizer.py        # Liquidity-aware ATR position sizer (single-account)
├── fees/
│   └── fee_registry.py          # Venue fee profiles, funding caution windows, and cost gate
├── backtest/
│   └── models.py                # Pydantic schemas for backtesting & Walk-Forward Optimization (runner pending)
├── adapters/
│   └── ccxt_futures.py          # Async CCXT REST adapter with isolation, freshness, and retry guards
├── execution/
│   ├── paper_executor.py        # Event-driven paper simulator (SL-before-TP worst-case priority)
│   ├── allocation_models.py     # Multi-account profiles, allocator config, wave/batch models
│   ├── multi_account_allocator.py # Pro-rata multi-account sizing + cost-gate & sleeve filtering
│   ├── wave_scheduler.py        # Batch splitting, dust merging, round-robin jitter, pre-batch requote
│   ├── live_models.py           # Live execution configs, telemetry, reconciliation models
│   ├── live_executor.py         # Post-only limit entry, cancel-fill race guard, SL retries, emergency close
│   ├── circuit_breaker.py       # Per-account & global error/drawdown breakers
│   ├── reconciliation.py        # Exchange position vs stop-order verification & orphan cleanup
│   └── exit_manager.py          # Adaptive partial TP, breakeven lock, funding bleed, time-stop, ATR trail
├── security/
│   └── vault.py                 # API policy enforcement, Envelope Encryption, scoped decrypt, log redaction
├── storage/
│   ├── schema.sql               # TimescaleDB hypertables + append-only mutation-blocking triggers
│   └── repositories.py          # AuditStorageProtocol + InMemoryAuditStorage + audit sink adapter
├── api/
│   └── control_plane.py         # FastAPI control plane (RBAC, rate limiting, kill switches, audit endpoints)
└── observability/
    ├── logging.py               # Structured JSON formatter & correlation ID ContextVar
    └── metrics.py               # Thread-safe Prometheus text-format MetricsRegistry
```

---

## Data Flow: Single-Account vs Live Multi-Account

```mermaid
flowchart TD
    subgraph S["Single-Account Paper Flow"]
        C1["Candles + OrderbookSnapshot"] --> P1["compute_indicator_payload()"]
        P1 --> E1["WeightedScoringEngine.evaluate()"]
        E1 --> R1["LiquidityAwarePositionSizer"]
        R1 --> X1["PaperTradingExecutor"]
    end

    subgraph M["Multi-Account Live Flow"]
        C2["CCXTFuturesAdapter (REST)"] --> P2["Indicators + MTFRegimeClassifier"]
        P2 --> E2["WeightedScoringEngine.evaluate()"]
        E2 --> A2["MultiAccountLiquidityAllocator + Fee Cost Gate"]
        A2 --> W2["wave_scheduler (50-300 ms jitter + requote)"]
        W2 --> L2["LiveOrderExecutor + CircuitBreaker"]
        L2 --> EX2["AdaptiveExitManager + reconcile_account_state()"]
    end
```

---

## Precision & Validation Conventions

Understanding these two conventions will save you debugging time:

1. **`Decimal` for money and rounding, `float` for TA-Lib arrays.**
   * Core Phase 1 schemas (`Candle`, `IndicatorPayload`, `ScoringRule`, `PaperOrder`) use `float` with explicit `math.isfinite()` checks.
   * Orderbook liquidity math, live execution, fee registries, allocation, vault policies, and backtest models use `Decimal` to avoid binary floating-point rounding bugs.
2. **UTC-only timestamps everywhere.**
   * Every schema with a `datetime` field rejects naive timestamps (`tzinfo is None`). Always use `datetime(..., tzinfo=UTC)`.
3. **Immutable (`frozen=True`) Pydantic models.**
   * Configuration objects and outputs cannot be mutated in place. This prevents accidental side effects when sharing a `StrategyProfile` or `InstrumentMetadata` across accounts.

---

## What Is Implemented vs Not Yet Built

To avoid surprises when integrating `dandelion-trade-core`:

* **Built and tested:** All indicator, scoring, regime, fee, sizing, paper execution, REST CCXT adapter, multi-account allocator, wave scheduler, live executor, circuit breaker, reconciliation, exit manager, credential vault, control plane API, structured logging, and Prometheus metrics modules.
* **Not yet built (you must supply or wait for future releases):**
  * Live **WebSocket** market-data streamer (`CCXTFuturesAdapter` currently uses REST polling).
  * **PostgreSQL / TimescaleDB** driver implementation of `AuditStorageProtocol` (only `InMemoryAuditStorage` exists in code; `src/storage/schema.sql` provides the DDL ready for deployment).
  * **External KMS / HashiCorp Vault** implementation of `KeyEncryptionProvider` (only `LocalEnvKeyProvider` for dev/test exists).
  * **Backtest / Walk-Forward runner engine** (only data models exist in `src/backtest/models.py`).
  * **Web UI dashboard**.

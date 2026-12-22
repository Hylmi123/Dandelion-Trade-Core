# Welcome to the `dandelion-trade-core` Wiki

`dandelion-trade-core` is a **deterministic, rule-based, non-discretionary algorithmic trading engine** for **CEX Perpetual Futures** (USDT-margined linear swaps via `ccxt`). Every signal, position size, order split, exit check, and circuit-breaker decision is driven purely by explicit mathematics and user-configured rules—with **zero LLMs or generative AI** anywhere in the trading path.

> [!IMPORTANT]
> **Before you connect any exchange account**, read the [Security and Vault](Security-and-Vault.md) page and the repository's [DISCLAIMER.md](../DISCLAIMER.md). This software is a rule-execution tool, not financial advice. Always start with paper trading and exchange sandbox mode.

---

## Where Should I Start?

| If you want to… | Read this page |
| :--- | :--- |
| Install locally, run tests, and execute your first paper trade | [Getting Started](Getting-Started.md) |
| Understand the architecture, safety rules, and module layout | [Core Architecture](Core-Architecture.md) |
| Learn how indicators, confluence scores, and regimes produce `BUY`/`SELL`/`HOLD` | [Strategy and Scoring](Strategy-and-Scoring.md) |
| Configure ATR sizing, 5% liquidity caps, fee gates, and adaptive exits | [Risk, Fees, and Exits](Risk-Fees-and-Exits.md) |
| Move from paper simulation to CCXT live multi-account execution | [Paper and Live Execution](Paper-and-Live-Execution.md) |
| Protect API keys with IP whitelisting and Envelope Encryption | [Security and Vault](Security-and-Vault.md) |
| Run the FastAPI control plane, kill switches, logs, and metrics | [Control Plane API and Observability](Control-Plane-API-and-Observability.md) |
| Check backtest/WFO schemas and what is implemented vs planned | [Backtesting Models and Roadmap](Backtesting-Models-and-Roadmap.md) |
| Debug common surprises (`HOLD`, `ema_200=None`, errors, glossary) | [FAQ and Troubleshooting](FAQ-and-Troubleshooting.md) |

---

## How the Engine Works (Big Picture)

```mermaid
flowchart LR
    M["CEX Futures Data (OHLCV, L2 Book, Funding)"] --> A["CCXT Futures Adapter"]
    A --> I["TA-Lib Indicators and L2 Imbalance"]
    A --> R["MTF Regime Classifier"]
    I --> S["Weighted Scoring Engine (0-100)"]
    R --> AL["Multi-Account Liquidity Allocator"]
    S --> AL
    F["Venue Fee Registry and Cost Gate"] --> AL
    AL --> P["Paper Executor (Simulation)"]
    AL --> W["Wave Scheduler (Jitter and Requote)"]
    W --> L["Live Order Executor and Circuit Breaker"]
    L --> E["Adaptive Exit Manager"]
    V["Credential Vault (Envelope Encryption)"] --> L
    L --> API["FastAPI Control Plane, Audit Logs, Metrics"]
```

For the single-account simulation shortcut, `DeterministicTradingPipeline` wraps indicators → scoring → risk sizing → paper execution in one `process_step()` call.

---

## Five Non-Negotiable Safety Principles

1. **Zero Generative AI in Execution** — Market scanning, scoring, sizing, and order placement use deterministic math only.
2. **Non-Discretionary Tooling** — You choose every rule, threshold, weight, and risk cap. The engine never gives investment advice.
3. **Strict Market Isolation** — Only linear perpetual swaps on centralized exchanges (`cex_perpetual_futures`) are enabled for execution. Non-CEX venues (e.g., `hyperliquid`) are registered for fee comparison only and blocked from execution.
4. **Liquidity & Self-Front-Running Caps** — Aggregate order notional per signal wave cannot exceed **5%** of available L2 orderbook depth within a **0.5%** spread band. Multi-account batches use **50–300 ms** random jitter and pre-batch requote checks.
5. **Zero-Trust Credential Security** — Exchange API keys with `Withdraw` or `Internal Transfer` permissions—or without IP whitelisting—are rejected immediately. Stored credentials use AES-256-GCM Envelope Encryption and are never logged in plaintext.

---

## Current Status Snapshot (`v0.3.0`)

| Area | Status | Notes |
| :--- | :--- | :--- |
| Phase 1 — Core Engine & Paper Trading | Implemented | Indicators, scoring engine, ATR position sizer, paper executor, MTF regime, fee registry, pipeline |
| Phase 2 — Live CEX & Multi-Account Execution | Partially implemented | REST `CCXTFuturesAdapter`, allocator, wave scheduler, live executor, exit manager, circuit breaker, reconciliation exist; **WebSocket streaming is not yet implemented** |
| Phase 3 — Vault, Control Plane & Observability | Partially implemented | `CredentialVault`, FastAPI control plane, Prometheus metrics, JSON logging, and TimescaleDB `schema.sql` exist; **external KMS provider, PostgreSQL/TimescaleDB repository driver, and UI dashboard are not yet implemented** |
| Phase 4 — Backtest & Walk-Forward Engine | Models only | Pydantic schemas exist in `src/backtest/models.py`; **execution simulator & WFO runner engine are not yet implemented** |

> [!NOTE]
> The package version in `pyproject.toml` is `0.3.0`, while the FastAPI app metadata in `src/api/control_plane.py` reports `0.3.1`.

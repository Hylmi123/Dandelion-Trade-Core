# dandelion-trade-core

`dandelion-trade-core` is a deterministic, rule-based, non-discretionary multi-account algorithmic trading engine built for **CEX Perpetual Futures**. Market scanning, technical indicators, weighted confluence scoring, regime classification, fee cost gating, ATR-based position sizing, and execution run purely on explicit math and rules—no LLMs or generative AI anywhere in the execution path.

> **New here?** Start with the user wiki at [`wiki/Home.md`](wiki/Home.md) for plain-English guides, architecture diagrams, API references, and troubleshooting.

---

## Documentation Wiki

| Guide | What you will learn |
| :--- | :--- |
| [Home](wiki/Home.md) | Big-picture overview, safety rules, and `v0.3.0` status |
| [Getting Started](wiki/Getting-Started.md) | Install (`uv` / `pip` / Docker), verify tests, and run your first paper trade |
| [Core Architecture](wiki/Core-Architecture.md) | V2 design principles, module map, and precision/UTC conventions |
| [Strategy and Scoring](wiki/Strategy-and-Scoring.md) | TA-Lib warm-up guards, scoring engine, default profile, and MTF regime classifier |
| [Risk, Fees, and Exits](wiki/Risk-Fees-and-Exits.md) | ATR sizing, 5% liquidity cap, venue fee registry, cost gate, and adaptive exits |
| [Paper and Live Execution](wiki/Paper-and-Live-Execution.md) | Paper simulator, CCXT adapter, multi-account wave jitter, live executor, circuit breaker |
| [Security and Vault](wiki/Security-and-Vault.md) | Exchange API key rules, Envelope Encryption, scoped decrypt, secret scrubbing |
| [Control Plane API & Observability](wiki/Control-Plane-API-and-Observability.md) | FastAPI endpoints, RBAC, kill switches, JSON logs, Prometheus metrics, TimescaleDB schema |
| [Backtesting Models & Roadmap](wiki/Backtesting-Models-and-Roadmap.md) | WFO/backtest schemas and implemented vs planned modules |
| [FAQ and Troubleshooting](wiki/FAQ-and-Troubleshooting.md) | Common errors, glossary, and how to publish `wiki/` to the GitHub Wiki tab |

---

## Core Architecture V2 Rules

* **Zero Generative AI in Execution:** No LLM or generative AI in market scanning, signal scoring, or order execution.
* **Non-Discretionary Tooling:** Acts as a deterministic execution and rule-evaluation engine configured by the user—not an investment advisor.
* **Strict Market Isolation:** Focused strictly on **CEX linear Perpetual Futures** (via `ccxt`), including hard guards like returning `None` for EMA 200 when candle history has fewer than `200` bars and blocking non-CEX venues (e.g., `hyperliquid`) from execution.
* **Multi-Account Liquidity Guardrails:** Aggregate order volume across accounts in a signal wave is capped at **5%** of available orderbook liquidity within a **0.5%** spread band, using batch splitting with **50–300 ms** random jitter, pre-batch requoting, and timeout limit orders to avoid self-front-running.
* **Zero-Trust Credential Security:** Exchange credentials use **Envelope Encryption** (AES-256-GCM + AAD), disallow withdrawal/internal-transfer permissions, and require **IP Whitelisting** on the exchange.

---

## Repository Structure (`v0.3.0`)

```text
Dandelion-Trade-Core/
├── .github/
│   ├── agents/
│   │   └── my-agent.agent.md
│   ├── dependabot.yml
│   └── workflows/
│       └── ci.yml
├── src/
│   ├── pipeline.py              # Single-account paper-trading orchestrator
│   ├── models/                  # Core Pydantic v2 schemas
│   ├── indicators/              # TA-Lib indicators & L2 orderbook imbalance (±0.5% band)
│   ├── engine/                  # StrategyProfile & WeightedScoringEngine (0–100)
│   ├── regime/                  # Causal MTFRegimeClassifier with hysteresis & funding crowding
│   ├── risk/                    # Liquidity-aware ATR position sizer
│   ├── fees/                    # VenueFeeRegistry & cost gate
│   ├── backtest/                # Backtest & Walk-Forward Optimization schemas (runner pending)
│   ├── adapters/                # Async CCXT REST perpetual-futures adapter
│   ├── execution/               # Paper executor, multi-account allocator, wave scheduler,
│   │                            # live executor, circuit breaker, reconciliation, exit manager
│   ├── security/                # API policy validation, Envelope Encryption vault, log scrubber
│   ├── storage/                 # TimescaleDB schema.sql & InMemoryAuditStorage repository
│   ├── api/                     # FastAPI control plane (RBAC, rate limit, kill switches)
│   └── observability/           # Structured JSON logging & Prometheus MetricsRegistry
├── tests/                       # 18 pytest unit & integration test modules
├── wiki/                        # User-friendly wiki documentation (Home.md, _Sidebar.md, guides)
├── .dockerignore
├── .env.example
├── .gitignore
├── Dockerfile
├── pyproject.toml
├── uv.lock
├── DISCLAIMER.md
├── LICENSE
├── README.md
└── SECURITY.md
```

---

## Roadmap Status

* **Phase 1 — Core Engine & Paper Trading (Completed):** Pydantic v2 schemas, TA-Lib & orderbook imbalance pipeline, weighted confluence scoring engine, liquidity-aware ATR position sizer, deterministic paper trading simulator, end-to-end pipeline orchestrator, MTF regime classifier, venue fee registry & cost gate, and `pytest` suite.
* **Phase 2 — Live CEX Connectivity & Execution (Partially Completed):** REST `CCXTFuturesAdapter`, multi-account allocator, `50–300 ms` batch jitter scheduler with requoting, live executor, circuit breaker, reconciliation, and adaptive exit manager are implemented. **Pending:** Live WebSocket streamer.
* **Phase 3 — Multi-Account Vault, Control Plane & Observability (Partially Completed):** `CredentialVault` (Envelope Encryption), FastAPI control plane (RBAC, rate limiting, kill switches), structured JSON logs, Prometheus `/metrics`, and TimescaleDB `schema.sql` are implemented. **Pending:** External KMS/HashiCorp Vault provider, PostgreSQL/TimescaleDB repository driver, and UI dashboard.
* **Phase 4 — Walk-Forward Evaluator (Models Only):** Pydantic schemas exist in `src/backtest/models.py`. **Pending:** Replay execution engine, Walk-Forward optimizer runner, Deflated Sharpe Ratio, and cost-stress runner.

---

## Setup & Running

### 1. Clone the Repo

```bash
git clone https://github.com/Hylmi123/Dandelion-Trade-Core.git
cd Dandelion-Trade-Core
```

### 2. Local Setup (Python 3.11+)

#### Recommended (Reproducible via `uv.lock`)

```bash
uv sync --locked --extra dev
uv run ruff check src tests
uv run mypy src
uv run pytest -v --cov=src --cov-fail-under=80
```

#### Alternative (`pip`)

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -e ".[dev]"
ruff check src tests
mypy src
pytest -v
```

### 3. Run with Docker

Build the image and run the test suite using the root `Dockerfile`:

```bash
docker build -t dandelion-trade-core:latest .
docker run --rm --env-file .env.example dandelion-trade-core:latest
```

For full setup notes and a runnable paper-trading walkthrough, see [Getting Started](wiki/Getting-Started.md).

---

## License & Disclaimers

* **License:** Released under the **Apache License 2.0** ([`LICENSE`](LICENSE)).
* **Risk Disclaimer:** Built for education, quantitative research, and deterministic simulation/execution under user configuration; see [`DISCLAIMER.md`](DISCLAIMER.md) for full terms.
* **Security Policy:** Vulnerability reporting and credential security guidelines are documented in [`SECURITY.md`](SECURITY.md).

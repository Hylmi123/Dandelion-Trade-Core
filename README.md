# dandelion-trade-core

**Deterministic, Rule-Based Multi-Account Algorithmic Trading Engine & Non-Discretionary Execution Platform.**

`dandelion-trade-core` is an open-core quantitative trading infrastructure designed to automate user-defined trading rules, evaluate multi-indicator confluence via weighted scoring, and execute orders safely across multiple user accounts without relying on generative AI or LLMs in the execution path.

---

## Core Architectural Principles (V2)

1. **Zero Generative AI in the Trading Path**
   All market scanning, signal scoring, position sizing, and order execution logic are 100% deterministic and mathematical. Large Language Models (LLMs) are strictly prohibited from making or influencing live trading decisions.
2. **Non-Discretionary Execution Tool**
   Users configure their own strategy weights, indicator thresholds, and risk boundaries. The engine acts strictly as an automated rule executor rather than an investment advisor.
3. **Strict Market Isolation**
   Market adapters are strictly isolated. Phase 1 targets **CEX Perpetual Futures** via `ccxt`. Variables unique to centralized orderbooks (e.g., Orderbook Imbalance, Funding Rates) are never mixed with AMM/DEX assumptions, and indicators like EMA 200 are blocked when historical candle depth is below 200 bars.
4. **Liquidity-Aware Multi-Account Safety**
   To prevent *self-front-running* and extreme slippage across multi-user batches, aggregated order volume per signal wave is strictly capped at **5% of available orderbook depth within a 0.5% spread**. Live orders are dispatched in jittered batches (`50–300ms`) using limit orders with auto-cancel timeouts.
5. **Zero-Trust Credential Security**
   User exchange API keys are protected via **Envelope Encryption**, require **exchange-side IP whitelisting** prior to activation, and strictly forbid withdrawal permissions.

---

## Repository Structure

```text
dandelion-trade-core/
├── .github/
│   └── agents/
│       └── quant-architect.agent.md   # Engineering & safety rules for coding agents
├── src/
│   ├── models/
│   │   └── schemas.py                 # Strict Pydantic v2 data schemas
│   ├── indicators/
│   │   └── talib_wrapper.py           # NaN-safe TA-Lib indicators & Orderbook Imbalance
│   ├── engine/
│   │   └── scoring_engine.py          # Weighted Confluence Scoring Engine (0–100)
│   ├── risk/
│   │   └── position_sizer.py          # ATR position sizing & 5% liquidity depth cap
│   ├── execution/
│   │   └── paper_executor.py          # Event-driven paper trading simulator
│   ├── adapters/                      # CEX Perpetual Futures adapters (Phase 2)
│   └── security/                      # Envelope encryption & IP whitelist checks (Phase 3)
├── tests/                             # Deterministic pytest unit test suites
├── .gitignore
├── DISCLAIMER.md
├── LICENSE
├── README.md
└── SECURITY.md
```

---

## 4-Phase Development Roadmap

| Phase | Milestone | Key Deliverables |
| :--- | :--- | :--- |
| **Phase 1 (Current)** | **Core Engine & Paper Trading** | Pydantic v2 schemas, `TA-Lib` wrapper, Weighted Scoring Engine, ATR + 5% Liquidity Risk Sizer, and Paper Trading Simulator. |
| **Phase 2** | **Live CEX Stream & Execution** | `ccxt` WebSocket market data streamer, limit/OCO order manager, and multi-account batch executor with random jitter (`50–300ms`). |
| **Phase 3** | **Multi-Account Vault & UI** | FastAPI backend, TimescaleDB time-series storage, Envelope Encryption vault, IP whitelist verifier, and Next.js rule-builder dashboard. |
| **Phase 4** | **Walk-Forward Evaluator** | Out-of-Sample Walk-Forward Optimization engine, fee/slippage stress testing, and quantitative performance analytics (Sharpe, Max Drawdown). |

---

## Local Development Setup

### Prerequisites
- Python **3.11+**
- System-level **TA-Lib** C library installed prior to installing Python dependencies.

### Installation
```bash
git clone https://github.com<your-username>/dandelion-trade-core.git
cd dandelion-trade-core
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
cp .env.example .env
pip install -e ".[dev]"
pytest -v
```

---

## License
Licensed under the **Apache License 2.0**. See `LICENSE` and `DISCLAIMER.md` for full terms.

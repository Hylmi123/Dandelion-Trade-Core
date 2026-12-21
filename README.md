# dandelion-trade-core

`dandelion-trade-core` is a deterministic, rule-based, non-discretionary multi-account algorithmic trading engine built for **CEX Perpetual Futures**. Market scanning, technical indicators, weighted confluence scoring, ATR-based position sizing, and execution simulation run purely on explicit math and rules—no LLMs or generative AI anywhere in the execution path.

---

## Core Architecture V2 Rules

* **Zero Generative AI in Execution:** No LLM or generative AI in market scanning, signal scoring, or order execution.
* **Non-Discretionary Tooling:** Acts as a deterministic execution and rule-evaluation engine configured by the user—not an investment advisor.
* **Strict Market Isolation:** Focused strictly on **CEX Perpetual Futures** (via `ccxt`), including hard guards like returning `None` for EMA 200 when candle history has fewer than `200` bars.
* **Multi-Account Liquidity Guardrails:** Aggregate order volume across accounts in a signal wave is capped at **5%** of available orderbook liquidity within a **0.5%** spread band, using batch splitting with **50–300 ms** random jitter and timeout limit orders to avoid self-front-running.
* **Zero-Trust Credential Security:** Exchange credentials use **Envelope Encryption**, disallow withdrawal permissions, and require **IP Whitelisting** on the exchange.

---

## Repository Structure

```text
dandelion-trade-core/
├── .github/
│   ├── agents/
│   │   └── quant-architect.agent.md
│   └── workflows/
│       └── ci.yml
├── src/
│   ├── __init__.py
│   ├── pipeline.py
│   ├── models/
│   │   └── schemas.py
│   ├── indicators/
│   │   ├── __init__.py
│   │   └── talib_wrapper.py
│   ├── engine/
│   │   ├── __init__.py
│   │   └── scoring_engine.py
│   ├── risk/
│   │   ├── __init__.py
│   │   └── position_sizer.py
│   ├── execution/
│   │   ├── __init__.py
│   │   └── paper_executor.py
│   ├── adapters/                 # CEX Futures connectivity (Phase 2)
│   └── security/                 # Envelope encryption & IP whitelist (Phase 3)
├── tests/
│   ├── test_indicators.py
│   ├── test_scoring_engine.py
│   ├── test_position_sizer.py
│   ├── test_paper_executor.py
│   └── test_e2e_pipeline.py
├── .dockerignore
├── .env.example
├── .gitignore
├── Dockerfile
├── pyproject.toml
├── DISCLAIMER.md
├── LICENSE
├── README.md
└── SECURITY.md

```



---

## Roadmap

* **Phase 1 — Core Engine & Paper Trading (Completed):** Pydantic v2 schemas, TA-Lib & orderbook imbalance pipeline, weighted confluence scoring engine, liquidity-aware ATR position sizer, deterministic paper trading simulator, end-to-end pipeline orchestrator, and `pytest` suite.


* **Phase 2 — Live CEX Stream & Execution:** Live CEX WebSocket streamer and `ccxt`-based batch jitter executor.


* **Phase 3 — Multi-Account Vault & UI:** FastAPI backend, TimescaleDB, multi-account credential vault, and UI dashboard.


* **Phase 4 — Walk-Forward Evaluator:** Walk-forward evaluator (in-sample vs. out-of-sample) and quantitative reporting with realistic fees and slippage.



---

## Setup & Running

### 1. Clone the Repo

```bash
git clone https://github.com/Hylmi123/Dandelion-Trade-Core.git
cd Dandelion-Trade-Core
```

### 2. Local Setup (Python 3.11+ & C TA-Lib)

Make sure the C `ta-lib` library is installed on your system before installing the Python packages:
- **macOS (Homebrew):** `brew install ta-lib`
- **Ubuntu/Debian:** compile `ta-lib-0.4.0-src.tar.gz` (see `Dockerfile` for exact build steps)

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -e ".[dev]"
```

### 3. Run with Docker

Build the image and run the container using the root `Dockerfile`:

```bash
docker build -t dandelion-trade-core:latest .
docker run --rm --env-file .env.example dandelion-trade-core:latest
```

> **Note:** `.env.example` is strictly for local demos and tests—never put real exchange API keys into `.env.example` or commit `.env` files to Git.

### 4. Lint, Type Check & Tests

```bash
ruff check src tests
mypy src
pytest -v

```

---

## License & Disclaimers

* **License:** Released under the **Apache License 2.0** (`LICENSE`).


* **Risk Disclaimer:** Built for education, quantitative research, and deterministic simulation/execution under user configuration; see `DISCLAIMER.md` for full terms.


* **Security Policy:** Vulnerability reporting and credential security guidelines are documented in `SECURITY.md`.



```

```

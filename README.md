# dandelion-trade-core

[![CI](https://github.com/Hylmi123/Dandelion-Trade-Core/actions/workflows/ci.yml/badge.svg)](https://github.com/Hylmi123/Dandelion-Trade-Core/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-green.svg)](LICENSE)

`dandelion-trade-core` is a deterministic, rule-based, non-discretionary multi-account algorithmic trading engine built for **CEX Linear Perpetual Futures**. Market scanning, multi-timeframe regime detection, order-flow microstructure, capital-flow filtering, risk allocation, adaptive exits, and walk-forward validation run purely on explicit math and causal rules—**no LLMs or generative AI anywhere in the execution path**.

---

## Core Architecture Rules

* **Zero Generative AI in Execution:** Pure explicit math, causal statistics, and rule evaluation—reproducible and auditable.
* **Strict Market Isolation:** Restricted to **CEX Linear Perpetual Futures** (`USDT`-margined swaps via `ccxt`). Spot, options, inverse swaps, and DEX venues (e.g., Hyperliquid benchmark-only) are isolated from live execution.
* **Exact `Decimal` Boundaries:** Prices, quantities, tick/step rounding, fees, funding cashflows, slippage, and audit ledgers use exact `Decimal` precision (stored losslessly as `TEXT` in SQLite and `NUMERIC` in PostgreSQL/TimescaleDB).
* **Multi-Account Liquidity Guardrails:** Aggregate order volume across accounts in a signal wave is hard-capped at **5%** of in-band (`0.5%` spread) orderbook liquidity, with conservative exit-side depth checks, batch splitting, **50–300 ms** seeded jitter, and mid-wave orderbook re-quoting.
* **Zero-Trust Credential Security:** Exchange credentials use **AES-256-GCM Envelope Encryption** with AAD binding (`account_id`/`exchange_id`/`key_version`), Scrypt passphrase-derived local KEK support, zero-withdraw/no-transfer enforcement, and mandatory IP whitelisting.
* **Local-First (Model A):** Designed to run lightly on an ordinary laptop without Docker or external databases using **SQLite (`WAL`)** + cross-platform single-instance locking, while preserving full PostgreSQL/TimescaleDB compatibility for future 24/7 server deployments.

---

## Supported Perpetual Venues (2026 Capability Matrix)

| Venue (`ccxt` ID) | Auth Support | Key 2026 Operational Rules Handled |
|---|---|---|
| **Binance USDS-M** (`binanceusdm`) | Ed25519 / RSA / HMAC | Algo Order API (`trigger=True`), WS URL split (`/public`, `/market`, `/private`), `One-Way Mode`, `enable_demo_trading(True)`. |
| **Bybit** (`bybit`) | HMAC / RSA | Tokyo matching engine, duplicate WS `Filled` event guard, 90-day expiry warning without IP whitelist, MNT discount ineligible for API. |
| **OKX** (`okx`) | HMAC + `passphrase` | Port `:443` WS (port `:8443` retired), contract-size (`ctVal`) scaling, 14-day inactivity deletion warning without IP whitelist. |
| **Coinbase INTX** (`coinbaseinternational`) | CDP JWT / Ed25519 | Deribit-powered gateway routing (`params.route`), strict rate-limit awareness, cost-gate protection against retail fee tiers. |
| **Kraken Futures** (`krakenfutures`) | HMAC | Unified Futures WS endpoint, separate Futures key scope, native `cancelAllOrdersAfter` dead-man's switch support. |

---

## Repository Structure

```text
dandelion-trade-core/
├── .github/
│   ├── dependabot.yml
│   ├── agents/quant-architect.agent.md
│   └── workflows/ci.yml
├── src/
│   ├── web/                      # Lightweight Local Web UI (127.0.0.1, zero Node.js)
│   │   ├── session_security.py   # Host DNS-rebinding & CSRF session guards
│   │   ├── risk_presets.py       # USDT/IDR risk calculator & bilingual ID/EN labels
│   │   ├── templates.py          # XSS-safe HTML views
│   │   ├── local_app.py          # FastAPI Local Web UI routes
│   │   └── launcher.py           # Single-instance local launcher & KDF auto-unlock
│   ├── pipeline.py               # End-to-end deterministic paper pipeline
│   ├── models/schemas.py         # Strict UTC-aware Pydantic v2 contracts
│   ├── indicators/talib_wrapper.py
│   ├── engine/scoring_engine.py
│   ├── risk/position_sizer.py
│   ├── fees/fee_registry.py      # Multi-venue fee, discount & funding schedules
│   ├── adapters/
│   │   ├── ccxt_futures.py       # Async linear perpetual futures adapter
│   │   └── venue_drivers.py      # 5-exchange 2026 capability matrix & clock sync
│   ├── execution/
│   │   ├── paper_executor.py
│   │   ├── allocation_models.py
│   │   ├── wave_scheduler.py
│   │   ├── multi_account_allocator.py
│   │   ├── live_models.py
│   │   ├── circuit_breaker.py
│   │   ├── reconciliation.py
│   │   ├── live_executor.py
│   │   └── exit_manager.py       # Adaptive momentum, chandelier/climax & funding-bleed exits
│   ├── security/
│   │   ├── vault.py              # AES-256-GCM envelope encryption & audit trail
│   │   └── key_formats.py        # Scrypt passphrase KEK, Ed25519/RSA/CDP JWT & expiry alerts
│   ├── storage/
│   │   ├── schema.sql            # Append-only TimescaleDB/PostgreSQL DDL
│   │   ├── repositories.py       # AuditStorageProtocol & InMemoryAuditStorage
│   │   └── sqlite_store.py       # Zero-Docker WAL SQLite store & crash-restart recovery
│   ├── api/control_plane.py      # RBAC FastAPI control plane (/healthz, /readyz, /metrics)
│   ├── api/asgi.py               # Module-level FastAPI ASGI entrypoint
│   ├── notifications/            # Zero-dep Telegram alerts & 2-step kill-switch
│   ├── observability/            # Structured JSON logging & Prometheus metrics
│   ├── regime/mtf_regime.py      # Causal MTF regime classifier (KER/TSMOM/hysteresis)
│   ├── microstructure/footprint.py # O(1) incremental footprint, VPIN & dollar bars
│   │   └── cross_venue_flow.py   # Cross-venue CVD, quarter-hour 4-12h & liq burst monitor
│   ├── fundamentals/             # Point-in-time crypto flows, macro calendar & FGI matrix
│   ├── intelligence/             # ORCA correlation, GARCH-t BOCPD, Hedge & Ridge meta-labeler
│   ├── scanner/universe_scanner.py
│   ├── runtime/
│   │   └── laptop_guard.py       # Keep-Awake, battery <15% guard & safe-close check
│   │   ├── orchestrator.py       # 3-speed Hot/Warm/Cold orchestrator & WS watchdog
│   │   └── single_instance.py    # Cross-platform OS file lock & port check
│   └── backtest/                 # SimulatedPerpExchange, DSR/Cost-Stress/Placebo & WFO
├── tests/                        # Deterministic offline pytest suite (>=80% branch coverage)
├── Dockerfile
├── MANUAL.md
├── SECURITY.md
├── DISCLAIMER.md
├── LICENSE
├── pyproject.toml
└── uv.lock
```

---

## Roadmap to `v2.0.0` (Model A — Laptop-First)

* **`v1.0.0` (Released):** Core engine, live execution stack, zero-trust vault, control plane API, observability, MTF regime, footprint/VPIN, crypto flows/macro sentiment, ORCA/BOCPD/meta-labeler, scanner, Hot/Warm/Cold orchestrator, and scientific walk-forward lab.
* **`v1.1.0` — Period 1 (Completed):** Zero-Docker WAL SQLite audit & crash-recovery store, cross-platform single-instance OS lock, 5-exchange 2026 capability matrix, RTT clock-offset sync, human-friendly error translator, Scrypt passphrase-derived KEK provider, Ed25519/RSA/CDP JWT key validators, and OKX/Bybit expiry alerts.
* **`v1.3.0` — Period 2 (Completed):** Lightweight Local Web UI (`127.0.0.1`, zero Node.js, Host/CSRF/CSP hardened), no-API-key Explore mode, 3-step exchange onboarding wizard, Auto-IP detector, USDT/IDR risk calculator with high-leverage confirmation, fee comparison table, Safe-to-Close-Laptop indicator, bilingual `ID/EN` interface, and single-instance launcher.
* **`v1.6.0` — Period 3 (Completed):** Laptop Safety Shield (`Keep-Awake`, battery `<15%` guard, safe-close reconciliation), cross-venue order flow (`CVD`, Quarter-Hour `4–12h` imbalance, sanitized liquidation bursts), zero-dependency Telegram alerts & 2-step kill-switch, module-level ASGI entrypoint (`src/api/asgi.py`), formal `THREAT_MODEL.md`, `CHANGELOG.md`, `CONTRIBUTING.md`, `docker-compose.yml`, `.devcontainer`, and GitHub Wiki.
* **`v2.0.0` — Period 4:** Visual Backtest & Ablation UI, Smart Venue Hint, 14-day `SHADOW_DRY_RUN` validation, and one-click Windows/macOS launchers. *(Model B cloud micro-worker planned post-`v2.0`.)*

---

## Setup & Verification

### Recommended (Reproducible via `uv.lock`)
```bash
git clone https://github.com/Hylmi123/Dandelion-Trade-Core.git
cd Dandelion-Trade-Core

uv sync --locked --extra dev
uv run ruff check src tests
uv run mypy src
uv run pytest -v --cov=src --cov-report=term-missing --cov-fail-under=80
```

### Alternative (`pip`)
```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -e ".[dev]"
```

### Docker
```bash
docker build -t dandelion-trade-core:latest .
docker run --rm dandelion-trade-core:latest
```
### Launch Lightweight Local Web UI (Model A)
```bash
uv run python -m src.web.launcher
```
*(Opens `http://127.0.0.1:8765/?token=...` automatically in your default browser; set `DANDELION_MASTER_PASSPHRASE` optionally for persistent Scrypt-encrypted local credential storage.)*


## Documentation, Security & License

* **Operational Manual:** See [`MANUAL.md`](MANUAL.md) for deployment, API key setup, and emergency runbooks.
* **Security Policy:** See [`SECURITY.md`](SECURITY.md) for credential rules and vulnerability reporting.
* **Risk Disclaimer:** See [`DISCLAIMER.md`](DISCLAIMER.md) — non-discretionary software tool; not investment advice.
* **License:** Apache License 2.0 ([`LICENSE`](LICENSE)).

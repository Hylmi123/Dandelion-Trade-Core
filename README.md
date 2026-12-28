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
* **Local-First (Model A):** Designed to run lightly on an ordinary laptop without Docker or external databases using **SQLite (`WAL`)**, cross-platform single-instance locking, and one-click launchers, while preserving full PostgreSQL/TimescaleDB compatibility for future 24/7 server deployments.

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
├── .devcontainer/devcontainer.json
├── .github/
│   ├── dependabot.yml
│   ├── pull_request_template.md
│   ├── agents/quant-architect.agent.md
│   └── workflows/ci.yml
├── src/
│   ├── version.py                    # Single source of truth for package version
│   ├── pipeline.py                   # End-to-end deterministic paper pipeline
│   ├── models/schemas.py             # Strict UTC-aware Pydantic v2 contracts
│   ├── indicators/talib_wrapper.py
│   ├── engine/scoring_engine.py
│   ├── risk/position_sizer.py
│   ├── fees/fee_registry.py          # Multi-venue fee, discount & funding schedules
│   ├── adapters/
│   │   ├── futures_models.py         # Adapter configs, Decimal InstrumentMetadata & DTOs
│   │   ├── futures_parsers.py        # Market isolation, OHLCV & L2 validation helpers
│   │   ├── ccxt_futures.py           # Async linear perpetual futures adapter
│   │   └── venue_drivers.py          # 5-exchange 2026 capability matrix & clock sync
│   ├── execution/
│   │   ├── paper_executor.py
│   │   ├── allocation_models.py
│   │   ├── wave_scheduler.py
│   │   ├── multi_account_allocator.py
│   │   ├── live_models.py
│   │   ├── circuit_breaker.py
│   │   ├── reconciliation.py
│   │   ├── live_helpers.py
│   │   ├── live_executor.py
│   │   └── exit_manager.py           # Adaptive momentum, chandelier/climax & funding-bleed exits
│   ├── security/
│   │   ├── vault_models.py           # Envelope records, LocalEnvKeyProvider & secret scrubbing
│   │   ├── vault_policies.py         # Zero-withdraw, IP whitelist & staleness policies
│   │   ├── vault.py                  # AES-256-GCM CredentialVault
│   │   └── key_formats.py            # Scrypt passphrase KEK, Ed25519/RSA/CDP JWT & expiry alerts
│   ├── storage/
│   │   ├── schema.sql                # Append-only TimescaleDB/PostgreSQL DDL
│   │   ├── repositories.py           # AuditStorageProtocol & InMemoryAuditStorage
│   │   ├── sqlite_store.py           # Zero-Docker WAL SQLite store & crash-restart recovery
│   │   └── migrations.py             # Backup-first SQLite v1 -> v2 schema migrations
│   ├── api/
│   │   ├── control_plane.py          # RBAC FastAPI control plane (/healthz, /readyz, /metrics)
│   │   └── asgi.py                   # Fail-closed module-level ASGI entrypoint
│   ├── observability/                # Structured JSON logging & Prometheus metrics
│   ├── notifications/telegram_bot.py # Zero-dep Telegram alerts & 2-step kill-switch
│   ├── regime/mtf_regime.py          # Causal MTF regime classifier (KER/TSMOM/hysteresis)
│   ├── microstructure/
│   │   ├── footprint.py              # O(1) incremental footprint, VPIN & dollar bars
│   │   └── cross_venue_flow.py       # Cross-venue CVD, quarter-hour 4-12h & liq burst monitor
│   ├── fundamentals/                 # Point-in-time crypto flows, macro calendar & FGI matrix
│   ├── intelligence/                 # ORCA correlation, GARCH-t BOCPD, Hedge & Ridge meta-labeler
│   ├── scanner/universe_scanner.py
│   ├── runtime/
│   │   ├── orchestrator.py           # 3-speed Hot/Warm/Cold orchestrator & WS watchdog
│   │   ├── single_instance.py        # Cross-platform OS file lock & port check
│   │   └── laptop_guard.py           # Keep-Awake, battery <15% guard & safe-close check
│   ├── web/
│   │   ├── session_security.py       # Loopback Host DNS-rebinding & CSRF guards
│   │   ├── risk_presets.py           # USDT/IDR risk calculator & bilingual ID/EN labels
│   │   ├── templates.py              # XSS-safe HTML views
│   │   ├── backtest_views.py         # /backtest Lab view & Smart Venue Hint
│   │   ├── local_app.py              # Lightweight Local Web UI (zero Node.js)
│   │   └── launcher.py               # Single-instance launcher & Scrypt KDF auto-unlock
│   └── backtest/                     # BacktestBar, SimulatedPerpExchange, DSR/WFO, CSV/JSON & baseline runner
├── tests/                            # 100% offline mocked pytest suite (>=80% branch coverage)
├── Start-Dandelion.bat               # One-click Windows Local Web UI launcher
├── Start-Dandelion.command           # One-click macOS Local Web UI launcher
├── Dockerfile
├── docker-compose.yml                # Optional Model B TimescaleDB container stack
├── MANUAL.md
├── THREAT_MODEL.md
├── SECURITY.md
├── CHANGELOG.md
├── CONTRIBUTING.md
├── DISCLAIMER.md
├── LICENSE
├── NOTICE
├── pyproject.toml
└── uv.lock
```

---

## Roadmap to `v2.0.0` (Model A — Laptop-First)

* **`v1.0.0` (Released):** Core engine, live execution stack, zero-trust vault, control plane API, observability, MTF regime, footprint/VPIN, crypto flows/macro sentiment, ORCA/BOCPD/meta-labeler, scanner, Hot/Warm/Cold orchestrator, and scientific walk-forward lab.
* **`v1.1.0` — Period 1 (Completed):** Zero-Docker WAL SQLite store, cross-platform single-instance lock, 5-exchange 2026 capability matrix, clock-offset sync, Scrypt passphrase KEK, Ed25519/RSA/CDP JWT key validators, and expiry alerts.
* **`v1.3.0` — Period 2 (Completed):** Lightweight Local Web UI (`127.0.0.1`, zero Node.js), Explore Mode without API keys, 3-step exchange onboarding, Auto-IP detector, USDT/IDR risk calculator, fee comparison, and single-instance launcher.
* **`v1.6.0` — Period 3 (Completed):** Laptop Safety Shield (`Keep-Awake`, battery `<15%`, safe-close reconciliation), cross-venue order flow (`CVD`, Quarter-Hour `4–12h`, sanitized liquidation bursts), Telegram alerts & 2-step kill-switch, ASGI entrypoint, `THREAT_MODEL.md`, `CHANGELOG.md`, `CONTRIBUTING.md`, `docker-compose.yml`, `.devcontainer`, and GitHub Wiki.
* **`v2.0.0-rc.1` — Period 4 (Active Release Candidate):** Single version source, pinned Ruff ruleset, `<400 LOC` modular refactors (`ccxt_futures`, `vault`, `live_executor`), historical CSV/JSON loader, E2E baseline Walk-Forward runner, SQLite `v1 -> v2` safe migration, Web UI `/backtest` Lab + Smart Venue Hint, and one-click Windows/macOS launchers.
* **`v2.0.0` (GA Target):** Final graduation after 14–30 days of historical walk-forward & `SHADOW_DRY_RUN` stability verification. *(Model B 24/7 cloud micro-worker planned post-`v2.0`.)*

---

## Setup & Quick Start

### One-Click Local Web UI (Recommended for Laptop Users)
* **Windows:** Double-click `Start-Dandelion.bat`
* **macOS:** Double-click `Start-Dandelion.command` *(run `chmod +x Start-Dandelion.command` once if prompted)*
* **Terminal (`uv`):**
  ```bash
  uv sync --locked --extra dev
  uv run python -m src.web.launcher
  ```

### Verification (100% Offline & Deterministic)
```bash
uv run ruff check src tests
uv run mypy src
uv run pytest -v --cov=src --cov-report=term-missing --cov-fail-under=80
```

### Optional Container Stack (Model B / TimescaleDB)
```bash
docker build -t dandelion-trade-core:latest .
docker run --rm dandelion-trade-core:latest
```

---

## Documentation, Security & License

* **Operational Manual:** [`MANUAL.md`](MANUAL.md)
* **Threat Model & Security Policy:** [`THREAT_MODEL.md`](THREAT_MODEL.md) · [`SECURITY.md`](SECURITY.md)
* **Contributing & Changelog:** [`CONTRIBUTING.md`](CONTRIBUTING.md) · [`CHANGELOG.md`](CHANGELOG.md)
* **Risk Disclaimer:** [`DISCLAIMER.md`](DISCLAIMER.md) — non-discretionary software tool; not investment advice.
* **License:** Apache License 2.0 ([`LICENSE`](LICENSE) · [`NOTICE`](NOTICE)).
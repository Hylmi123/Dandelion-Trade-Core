# Changelog

All notable changes to **`dandelion-trade-core`** are documented in this file.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]
## [2.0.0-rc.1] — 2026-12-28
### Added
- **Single Version Source (`src/version.py`):** Unified version propagation from package metadata into `control_plane.py`, `local_app.py`, and `launcher.py`, paired with `tests/test_version.py`.
- **Historical Data Loader & E2E Baseline Runner (`src/backtest/data_loader.py`, `src/backtest/baseline_runner.py`):** CSV/JSON `BacktestBar` loader with UTC/Decimal validation, causal `MTFRegimeClassifier + AdaptiveExitManager + SimulatedPerpExchange` runner, `run_default_baseline_wfo()`, and JSON report export.
- **SQLite `v1 -> v2` Safe Migration (`src/storage/migrations.py`):** WAL-safe backup-first schema upgrade adding `historical_bars` and `order_flow_snapshots` tables (`TEXT` lossless decimals).
- **Web UI Backtest Lab & Smart Venue Hint (`src/web/backtest_views.py`):** Interactive `/backtest` Walk-Forward runner and lowest effective cost CEX recommendation card.
- **One-Click Laptop Launchers:** `Start-Dandelion.bat` (Windows) and `Start-Dandelion.command` (macOS).
- **Governance & CI Hygiene:** Pinned explicit `[tool.ruff.lint]` ruleset and `isort` config in `pyproject.toml`, enabled GitHub PR inline annotations (`--output-format=github`), added `.github/pull_request_template.md`, and documented `DANDELION_MASTER_PASSPHRASE` and `DTC_OPERATOR_TOKEN_SHA256` in `.env.example`.

### Changed
- **Modular Submodule Splits (`<400 LOC`):** Split `ccxt_futures.py` (`futures_models.py`, `futures_parsers.py`), `vault.py` (`vault_models.py`, `vault_policies.py`), and `live_executor.py` (`live_helpers.py`) with full backward-compatible re-exports and expanded offline edge-case tests (`test_ccxt_futures_edges.py`, `test_vault_live_edges.py`).

## [1.6.0] — 2026-12-26
### Added
- **Laptop Safety Shield (`src/runtime/laptop_guard.py`):** Cross-platform battery reader (`windows_api`, `linux_sysfs`, `macos_pmset`), `KeepAwakeController` (`SetThreadExecutionState` / `caffeinate`), critical-battery entry pausing (`<15%` discharging), and `prepare_safe_close()` canceling resting entry orders while verifying server-side `reduceOnly` SL protection.
- **Cross-Venue Order Flow (`src/microstructure/cross_venue_flow.py`):** `CrossVenueFlowAggregator` with `ctVal` scaling and stale-venue exclusion, causal `QuarterHourImbalanceTracker` (`4–12h` opening imbalance), and `SanitizedLiquidationMonitor` filtering delayed OKX/bankruptcy-price/sampled liquidation streams.
- **Telegram Alerts & Remote Kill-Switch (`src/notifications/telegram_bot.py`):** Zero-dependency `urllib` notifier with `SecretStr` scrubbing, dedup cooldowns, critical bypasses, strict `chat_id` allowlist, replay protection, and 2-step `/kill` confirmation (disallowing `/reset` over Telegram).
- **Module-Level ASGI Entrypoint (`src/api/asgi.py`):** Fail-closed FastAPI `app` exposing `/health`, `/healthz`, `/readyz`, and `/metrics` for `uvicorn` and container scanners.
- **Governance & Onboarding Docs:** Added `THREAT_MODEL.md`, `CHANGELOG.md`, `CONTRIBUTING.md`, `docker-compose.yml`, `.devcontainer/devcontainer.json`, and 6-page GitHub Wiki.
  
## [1.3.0] — 2026-12-24
### Added
- Lightweight, zero-Node.js **Local Web UI** (`src/web/templates.py`, `src/web/local_app.py`, `src/web/launcher.py`) locked to `127.0.0.1` with DNS-rebinding Host checks, session/CSRF tokens, CSP headers, and `html.escape()` XSS protection.
- 3-step exchange onboarding wizard (`/onboarding`) covering 5 target perpetual venues, Auto-IP indicator, Explore Mode without API keys, USDT/IDR risk calculator (`/risk`), fee comparison (`/fees`), Safe-to-Close-Laptop banner, and bilingual `ID/EN` support.
- Offline test suites: `tests/test_web_helpers.py`, `tests/test_local_web_ui.py`, `tests/test_web_launcher.py`.
- Updated `MANUAL.md` and `README.md` for Model A laptop workflows.

### Fixed
- Injected deterministic `clock` into `create_local_web_app()` and `build_local_runtime_bundle()` to eliminate time-dependent `PolicyStaleError` test failures.
- Filled 2026 Apache-2.0 copyright notice in `LICENSE`.

## [1.1.0] — 2026-12-24
### Added
- Zero-Docker WAL **SQLite audit & crash-recovery store** (`src/storage/sqlite_store.py`) with lossless `TEXT` `Decimal` encoding, append-only triggers, `seen_client_order_ids`, `runtime_kv_state`, `encrypted_credentials`, and online `backup_to()`.
- Cross-platform **Single-Instance OS Lock** (`src/runtime/single_instance.py`) using `msvcrt` (Windows) and `fcntl` (Linux/macOS) plus `is_localhost_port_free()`.
- **5-Exchange 2026 Capability Matrix** (`src/adapters/venue_drivers.py`) covering Binance USDS-M, Bybit, OKX, Coinbase INTX, and Kraken Futures, plus `ClockOffsetSynchronizer` and `diagnose_exchange_error()`.
- **Scrypt Passphrase-Derived KEK Provider**, `HMAC`/`Ed25519`/`RSA>=2048`/Coinbase `CDP_JWT` key format validator, and OKX/Bybit expiry alerts (`src/security/key_formats.py`).

## [1.0.0] — 2026-12-22
### Added
- **Track B V3.5 Intelligence & Runtime:** `src/regime/mtf_regime.py`, `src/execution/exit_manager.py`, `src/microstructure/footprint.py`, `src/fundamentals/crypto_flows.py`, `src/fundamentals/macro_sentiment.py`, `src/intelligence/risk_monitors.py`, `src/intelligence/ensemble_meta.py`, `src/scanner/universe_scanner.py`, and `src/runtime/orchestrator.py`.
- **Phase 4 Scientific Walk-Forward Lab:** `src/backtest/models.py`, `simulated_exchange.py`, `metrics.py` (DSR, Cost-Stress Ladder, Circular-Shift Placebo), and `walk_forward.py` (Expanding WFO + purge gap + sealed holdout).
- **Observability & Modularization:** `src/observability/` (structured JSON logging + Prometheus `/metrics`), `/healthz` and `/readyz` probes, and split `live_executor.py` and `multi_account_allocator.py` into focused submodules.
- **CI Hardening:** Committed universal `uv.lock`, `>= 80%` branch coverage gate, `pip-audit` job, and Dependabot configuration.

## [0.3.0] — 2026-12-21
### Added
- **Phase 1 Hardening:** UTC-aware Pydantic schemas, full orderbook sorting validation, Decimal spread-band math in `talib_wrapper.py`, SHORT contradiction rules & score clamping, Decimal step flooring + optional `max_leverage` / exit-side liquidity caps, and `paper_executor.py` fixes.
- **Phase 2:** `src/adapters/ccxt_futures.py`, `src/fees/fee_registry.py`, `src/execution/multi_account_allocator.py`, and `src/execution/live_executor.py`.
- **Phase 3:** `src/security/vault.py`, `src/storage/schema.sql`, `src/storage/repositories.py`, and `src/api/control_plane.py`.
- Switched CI to `TA-Lib>=0.6.5` binary wheels and SPDX license metadata.

## [0.1.0] — 2026-12-14
### Added
- Initial Phase 1 deterministic core engine and paper trading pipeline (`models`, `indicators`, `engine`, `risk`, `execution`, `pipeline`).

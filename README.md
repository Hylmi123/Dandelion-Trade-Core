# Dandelion Trade Core (`v2.0.0`)

[![Python Version](https://img.shields.io/badge/python-3.11%20%7C%203.12-blue)](https://www.python.org/)
[![Package Manager](https://img.shields.io/badge/uv-locked-purple)](https://docs.astral.sh/uv/)
[![License](https://img.shields.io/badge/license-Apache--2.0-green)](LICENSE)
[![Tests](https://img.shields.io/badge/tests-163%20passed-brightgreen)](tests/)
[![Coverage](https://img.shields.io/badge/coverage-85%25%20branch-emerald)](pyproject.toml)

Deterministic, rule-based multi-account algorithmic trading engine and non-discretionary execution platform built specifically for **CEX Linear Perpetual Futures (`USDT`-margined swaps)**. Designed around **Model A (Laptop-First)**: engineered to run lightweight, locally, and securely on personal hardware without Docker, Node.js, or external database servers.

---

## 1. Architectural Invariants (Locked)

1. **Zero-GenAI Execution Path**: Zero generative AI or LLMs in indicator computation, scoring heuristics, position sizing, risk filters, or order execution. All decisions follow explicit, auditable, mathematical rules.
2. **Exact Decimal Precision**: Strict `Decimal` arithmetic across all price, monetary, fee, and sizing logic (`ROUND_DOWN` for contracts). Floating-point math is strictly forbidden.
3. **Zero Plaintext Credential Vault**: Secrets are envelope-encrypted using **AES-256-GCM + Scrypt KDF (`pass-v1`)** with Associated Authenticated Data (AAD). Plaintext API keys and secrets never hit disk or unscrubbed logs.
4. **Strict Perpetual Futures Isolation**: Exclusively isolated to USDT-margined linear perpetual swaps across 5 major venues: **Binance USDS-M**, **Bybit**, **OKX**, **Kraken Futures**, and **Coinbase International**.
5. **Localhost & Operator Safety**: Control plane binds strictly to `127.0.0.1:8765` with Host/Origin validation, same-origin referrers, CSRF tokens, strict CSP nonces, single-instance file locking, and laptop battery protection (`LaptopSafetyGuard`).

---

## 2. Quick Start

### Option A: Standalone Desktop Binary (Zero-Setup)
Download the latest standalone distribution from [GitHub Releases]((https://github.com/Hylmi123/Dandelion-Trade-Core/releases/tag/v2.0.0)):
- **Windows (`x64`)**: Extract `dandelion-trade-core-windows-x64.zip` and double-click `dandelion-trade-core.exe`. *(If SmartScreen warns, click "More info" -> "Run anyway")*.
- **macOS (`arm64`)**: Extract `dandelion-trade-core-macos-arm64.zip` and launch the executable. *(Run `xattr -dr com.apple.quarantine dandelion-trade-core` if Gatekeeper flags the downloaded binary)*.

### Option B: Self-Bootstrapping Launchers (Source Repo)
Clone the repository and run the OS-specific launcher. It automatically installs standalone `uv`, provisions portable Python 3.11, syncs locked runtime dependencies (`--no-dev`), and opens the local dashboard:
- **Windows**: Double-click or run `Start-Dandelion.bat`
- **macOS / Linux**: Run `./Start-Dandelion.command`

### Option C: Developer Environment via `uv`
```bash
# 1. Install uv (if not already installed)
curl -LsSf https://astral.sh/uv/install.sh | sh

# 2. Sync locked dependencies (including dev tools)
uv sync --locked --extra dev

# 3. Launch the local Web UI (Dashboard at http://127.0.0.1:8765)
uv run python -m src.web.launcher
```

---

## 3. Core Capabilities

- **Trading Session Runner**: Execute automated trend-following loops across **`SHADOW`** (live-data dry run, 0 orders), **`DEMO / TESTNET`** (exchange testnet APIs), and **`LIVE MAINNET`** (real capital with double-confirmation guardrails). Available via the Web UI Dashboard or headless CLI (`uv run python -m src.runtime.session_runner`).
- **Exchange-Safe Stop-Loss Routing**: Dedicated `CCXTLiveOrderClient` normalizes conditional `stop_market` orders with `reduceOnly` across exchanges, preventing liquidation slippage and closing-side mismatches.
- **Responsible Trader HUD**: Live Fear & Greed Index (`api.alternative.me` cached feed), deterministic multi-timeframe market regime estimation (`MTFRegime`), daily drawdown tracking, and official 2027 FOMC & US CPI countdown timers.
- **Universal Contract Explorer**: Search and chart all active linear USDT perpetual swap contracts with sub-cent price precision (up to 8 decimal places for micro-cap assets).
- **Multi-Account Allocation**: Slices capital waves across multiple sub-accounts under 5% orderbook depth caps, RTT-compensated clock sync (`ClockOffsetSynchronizer`), and anti-detection execution jitter (50–300ms).

---

## 4. Verification & Quality Gates

The codebase strictly enforces 100% strict typing, comprehensive linting, and high test coverage:

```bash
# Run static analysis and lint checks
uv run ruff check .

# Run strict type checking across all 81 modules
uv run mypy src

# Run test suite with branch coverage enforcement (>= 80% required)
uv run pytest
```

---

## 5. Documentation & Operations

For complete operator workflows, Master Passphrase setup, exchange API key permission checklists, and network troubleshooting (ISP DNS filtering mitigations), refer to [MANUAL.md](MANUAL.md).

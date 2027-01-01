# Dandelion Trade Core — Operator Manual & Wiki (`v2.0.1`)

This manual details setup, security, risk configuration, live operational procedures, and troubleshooting for running `dandelion-trade-core` in production or demo environments.

---

## Chapter 1: Master Passphrase & Vault Management

`dandelion-trade-core` enforces zero-plaintext credential storage. All API keys, secrets, and passphrases are envelope-encrypted using **AES-256-GCM** with keys derived via **Scrypt KDF (`pass-v1`)**.

### 1.1 Initial Master Passphrase Onboarding
When launching the application for the first time via terminal or console launcher:
```text
[Vault] Buat Master Passphrase agar API Key tersimpan permanen lintas restart.
        Syarat: minimal 8 karakter.
        (Karakter sengaja tidak tampil di layar saat diketik demi keamanan.)
Master Passphrase baru (min 8 karakter, kosongkan = mode sementara): ********
Ulangi Master Passphrase: ********
```
- **Requirements**: Minimum **8 characters**. Keystrokes are masked for shoulder-surfing protection.
- **Persistence**: Entering a valid passphrase writes KDF parameters (`salt`, `N=32768`, `r=8`, `p=1`) to `runtime_kv_state` in `~/.dandelion/dandelion.db`. Credentials saved thereafter are tagged `key_version="pass-v1"` and remain decryptable across system restarts.
- **Ephemeral Fallback**: Pressing *Enter* with a blank passphrase triggers temporary `ephemeral-v1` in-memory keys. Credentials saved in ephemeral mode cannot be decrypted after restarting the process.

### 1.2 Automated / Headless Operations
For headless servers or automated service scripts where interactive console input is unavailable, provide the passphrase via environment variable:
```bash
export DANDELION_MASTER_PASSPHRASE="your-secure-passphrase-here"
uv run python -m src.runtime.session_runner --exchange bybit --account laptop_main --mode demo
```

---

## Chapter 2: Exchange Onboarding & Network Configuration

Navigate to **Connect Exchange (`/onboarding`)** in the local dashboard (`http://127.0.0.1:8765/onboarding`).

### 2.1 API Key Security Checklist
Before generating API credentials on your exchange:
1. **Account Mode**: Position Mode must be set to **One-Way Mode** (Hedge Mode is strictly rejected by the execution engine).
2. **Permissions**: Enable **Read** and **Futures / Derivatives Trading** only.
   - **NEVER enable Withdrawal or Transfer permissions.** Keys with withdrawal permissions are rejected by vault policy.
3. **IP Whitelisting**: Bind the API key strictly to your public egress IPv4 address (displayed on the `/onboarding` page).
4. **Environment Selection**:
   - `Mainnet (Real Account)`: Real capital execution.
   - `Demo Trading`: Dedicated demo endpoints (e.g., Bybit Demo Trading `api-demo.bybit.com`).
   - `Testnet / Sandbox`: Venue developer testnets.

### 2.2 Network & DNS Handling (ISP Filtering Mitigation)
In certain jurisdictions (notably Indonesia), local Internet Service Providers intercept crypto API domains via DNS poisoning / transparent port 53 redirection to filtering landing pages. This triggers:
```text
SSLCertVerificationError: certificate verify failed: Hostname mismatch
```
**Mandatory Workaround (Do NOT disable TLS verification):**
1. **Primary Solution (Recommended)**: Install and enable **Cloudflare WARP (`1.1.1.1`)** in full tunnel mode.
2. **Alternative Solution**: Enable **DNS-over-HTTPS (DoH)** in OS Network Settings:
   - **Windows 11**: `Settings -> Network & internet -> Wi-Fi/Ethernet -> DNS assignment (Manual) -> IPv4: 1.1.1.1 -> DNS over HTTPS: On (automatic template)`. Run `ipconfig /flushdns`.
   - **Important**: If WARP is active, copy the newly assigned Cloudflare egress IP from `/onboarding` to your exchange API key IP whitelist.

---

## Chapter 3: Risk Calibration & Responsible Trader HUD

Access **Risk Calculator (`/risk`)** to adjust capital allocation policies.

### 3.1 Granular Risk Controls
- **Session Equity**: Working capital balance in USDT assigned to the trading loop.
- **Risk per Trade**: Configurable between **0.25% and 10.0%**.
  - `SAFE` (<= 2.0%): Standard institutional swing allocation.
  - `CAUTION` (2.1% – 3.0%): Elevated volatility buffer.
  - `HIGH RISK` (> 3.0% or Leverage > 5x): Requires explicit user acknowledgement via confirmation checkbox.
- **Max Leverage Cap**: Hard-capped between **1x and 25x** (Engine default recommends 2x–3x).

### 3.2 Real-Time HUD Interpretation
- **Fear & Greed Index Gauge**: Renders semi-circle SVG needle using live sentiment data:
  - `EXTREME FEAR` (0–24): Trend shorting allowed, trailing stop-losses tightened, no knife-catching.
  - `FEAR` (25–39): Healthy trend pullback regime ("wall of worry").
  - `NEUTRAL` (40–59): Balanced execution.
  - `GREED` / `EXTREME GREED` (60–100): Overheated funding caution; entry sizes throttled to prevent long squeezes.
- **Macro Event Countdown**: Tracks remaining time to high-impact 2027 FOMC and US CPI releases. Scalping entries are automatically paused within the active window (15m prior to 90m post release).

---

## Chapter 4: Trading Session Runner Operations

The trading runner continuously evaluates market data, computes indicators, classifies MTF regimes, scores trade confluence, and dispatches protected orders.

### 4.1 Running via Local Web UI
1. Unlock dashboard at `http://127.0.0.1:8765`.
2. Scroll to the **Trading Runner (Demo / Live)** card.
3. Select connected account, trading pair (e.g., `BTC/USDT:USDT`, `DOGE/USDT:USDT`), timeframe, and execution mode:
   - `SHADOW`: Connects to real exchange feeds, processes indicators, logs signal decisions, but sends **zero orders**.
   - `DEMO / TESTNET`: Dispatches real orders to exchange Demo Trading accounts with automated Stop-Loss placement.
   - `LIVE MAINNET`: Dispatches real capital orders on mainnet (requires explicit confirmation).
4. Click **Start Runner**. Controls lock automatically while active.
5. Click **Stop Runner (Safe-Close)** to safely cancel unfilled entry orders and verify that open positions have server-side Stop-Loss protection.

### 4.2 Running Headless via CLI
```bash
# Run one evaluation cycle on Bybit Demo
uv run python -m src.runtime.session_runner \
  --exchange bybit \
  --account laptop_main \
  --symbol BTC/USDT:USDT \
  --timeframe 15m \
  --mode demo \
  --once

# Run continuous 15-second loop
uv run python -m src.runtime.session_runner \
  --exchange bybit \
  --account laptop_main \
  --symbol ETH/USDT:USDT \
  --timeframe 15m \
  --mode demo \
  --interval 15.0
```

---

## Chapter 5: Incident Response & Emergency Procedures

### 5.1 Emergency Kill-Switch
If anomalous market volatility occurs or manual intervention is needed:
1. Click **Emergency Kill-Switch** in the dashboard.
2. Confirm the prompt (`CONFIRM_KILL`).
3. **Immediate Impact**: Trips the global `CircuitBreaker`. All new entry orders across every connected account are blocked instantly.
4. **Protection Preservation**: Existing exchange-side `reduceOnly` Stop-Loss orders remain active on exchange servers.
5. **Resetting**: Click **Reset Kill-Switch** (`CONFIRM_RESET`) to restore normal operations.

### 5.2 Safe Laptop Shutdown
Before putting your laptop to sleep or closing the lid:
1. Check the top header badge:
   - `SAFE TO CLOSE LAPTOP` (Green): Zero resting entry orders; all open positions have active server-side Stop-Loss orders.
   - `DO NOT CLOSE — ACTIVE ENTRY ORDERS` (Red): Entry orders are resting in the orderbook. Click **Pause All Entries** or stop the runner to cancel pending orders before closing the lid.
2. The runner integrates `KeepAwakeController` to prevent operating system sleep while a trading loop is running.

---

## Chapter 6: Troubleshooting & Dashboard Reading Guide

### 6.1 `BLOCKED_CIRCUIT_BREAKER` in Recent Trade History
- **Cause**: The account-level or global `CircuitBreaker` blocked order dispatch. Historically, clicking **Stop Runner (Safe-Close)** tripped the account breaker (`"Safe-close requested (no new entries)."`), blocking subsequent runs until manually cleared.
- **Resolution (`v2.0.1+`)**:
  - Restarting the runner automatically clears a previous `Safe-close requested` trip.
  - Critical trips (global Kill-Switch, daily drawdown limit, failed SL placement, or manual pause) are **never** auto-cleared. Check the **Note** column in **Recent Trade History**, click **Enable** on the **Connected Exchange Accounts** table (or **Reset Kill-Switch** for global trips), and verify exchange status before restarting.

### 6.2 Interpreting `SL` Badges & Open Positions
- **`-` (Blue / Neutral)**: No fill occurred (`filled_quantity == 0`, e.g., `BLOCKED_CIRCUIT_BREAKER`, `TIMED_OUT_UNFILLED`, `POST_ONLY_REJECTED`). No position is open or unprotected.
- **`YES` / `YA` (Green)**: Position filled and server-side `reduceOnly` Stop-Loss is confirmed active.
- **`CHECK` / `CEK` (Red)** or **`NO SL`** in **Open Trades / Positions**: An actual open position lacks confirmed SL protection. Inspect the venue immediately and attach a `reduceOnly` Stop-Loss or close the position.
- **Source of Truth**: As of `v2.0.1`, **Open Trades / Positions** and `open_positions_count` synchronize directly from exchange `fetch_positions()` and `fetch_open_orders()`.

### 6.3 Chart `ENTRY` / `TP` / `SL` / `MARK` Overlay Lines
- Overlay lines are drawn **only** when a real position is open on the exchange **and** the displayed chart symbol matches that position's symbol.
- Hypothetical candidate levels from `HOLD` or blocked evaluations are never rendered as active trades, and switching chart symbols automatically hides unrelated overlays.

### 6.4 `DecryptionError: DEK authentication failed`
- Occurs when an account was saved under temporary `ephemeral-v1` mode before setting a Master Passphrase, or when a different Master Passphrase was entered at startup.
- Confirm the stored `key_version` without exposing any secrets:
```bash
uv run python -c "import sqlite3, os; c=sqlite3.connect(os.path.expanduser('~/.dandelion/dandelion.db')); print(c.execute('select account_id, exchange_id, key_version, revoked from encrypted_credentials').fetchall())"
```
- Delete any `ephemeral-v1` entries from the dashboard, relaunch with your persistent Master Passphrase (min 8 characters), and re-onboard the key so it is stored under `pass-v1`.

### 6.5 `bybit fetchMarkPrices() is not supported yet`
- Benign notice logged once (`INFO`) per runner lifecycle on venues where CCXT lacks a standalone `fetch_mark_price()` endpoint.
- The runner automatically falls back to `funding_info.mark_price` or validated orderbook `mid_price` (`Decimal`) while still submitting exchange Stop-Loss orders with `triggerBy: "MarkPrice"`.

### 6.6 `ExchangeNotAvailable` / `SSLCertVerificationError: Hostname mismatch`
- Typically indicates ISP DNS hijacking redirecting exchange domains to a local block page (see **Section 2.2**). Enable **Cloudflare WARP (`1.1.1.1`)** or OS-level **DoH**, flush DNS, and update your exchange API key IP whitelist to match the new egress IP shown on `/onboarding`.
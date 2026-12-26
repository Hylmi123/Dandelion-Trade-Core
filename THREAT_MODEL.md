# Threat Model — `dandelion-trade-core`

This document defines the trust boundaries, assets, STRIDE threat analysis, concrete mitigations, and residual risks for **`dandelion-trade-core`** (Model A local-first laptop execution and Model B server deployments).

---

## 1. Protected Assets
1. **Exchange API Credentials:** API keys, secrets, passphrases, Ed25519/RSA private keys, and Coinbase CDP JWT bundles.
2. **Account Equity & Open Positions:** Capital held on CEX linear perpetual futures venues (`binanceusdm`, `bybit`, `okx`, `coinbaseinternational`, `krakenfutures`).
3. **Deterministic Execution Integrity:** Guarantee that no duplicate, unauthorized, oversized, or generative-AI-driven orders are dispatched.
4. **Immutable Audit & Telemetry Trail:** `decision_log`, `wave_allocation_log`, `execution_telemetry_log`, and `security_audit_log`.

---

## 2. Trust Boundaries
```text
[Browser / Local User]
        │  Loopback HTTP (127.0.0.1 only, Session Cookie + CSRF + Host Check)
        ▼
[Local Web UI / FastAPI Control Plane]  ──►  [OS Lock & SQLite WAL (~/.dandelion/)]
        │  Scoped in-memory decrypt (SecretStr) + Scrypt/KMS Envelope Encryption
        ▼
[Deterministic Trading Core & Allocator] (0% GenAI, Decimal boundaries, 5% depth cap)
        │  TLS + Signed Requests + Static IP Whitelist + One-Way Mode + reduceOnly SL
        ▼
[External CEX Perpetual Futures APIs] (Binance, Bybit, OKX, Coinbase INTX, Kraken)
```

---

## 3. STRIDE Analysis & Mitigations

| Threat Category | Attack Scenario | Concrete Mitigation in Repo |
|---|---|---|
| **Spoofing** | Forged API requests to the Control Plane or drive-by websites hitting `http://127.0.0.1:8765`. | Control Plane uses SHA-256 hashed bearer tokens compared via `hmac.compare_digest` (`src/api/control_plane.py`). Local Web UI enforces loopback-only `Host` checks (anti DNS-rebinding), per-startup 256-bit session/CSRF tokens, `SameSite=Strict; HttpOnly` cookies, and `Origin` checks (`src/web/session_security.py`). |
| **Tampering** | Ciphertext swap across database rows (copying Alice's key into Bob's account), or altering audit logs. | AES-256-GCM envelope encryption binds **AAD** = `dtc-vault-v1\|account_id\|exchange_id\|key_version` to both wrapped DEK and payload (`src/security/vault.py`). Audit tables are protected by `BEFORE UPDATE` / `BEFORE DELETE` immutability triggers in both SQLite (`src/storage/sqlite_store.py`) and TimescaleDB (`src/storage/schema.sql`). |
| **Repudiation** | Disputed credential access, kill-switch activation, or order decisions. | Every `STORE`, `DECRYPT`, `ROTATE`, `REVOKE`, `POLICY_REJECTED`, and `DECRYPT_FAILED` emits an append-only `VaultAuditEvent` with actor, timestamp, and non-reversible 12-char `api_key_fingerprint`. Order waves carry deterministic `wave_id` and 28-char `clientOrderId`s. |
| **Information Disclosure** | API secrets leaking into logs, tracebacks, HTML responses, or Git commits. | Credentials are wrapped in Pydantic `SecretStr`, scrubbed via `SecretScrubbingFilter` & `redact_secrets()`, escaped via `html.escape()` in all Web UI templates, and never returned from `/v1/credentials` or Web UI pages. Zero plaintext secrets exist in SQLite/PostgreSQL. |
| **Denial of Service** | API brute force, rate-limit bans, duplicate local instances, stale feeds, or network timeouts. | Sliding-window rate limiter (`429`), bounded exponential backoff (`ccxt_futures.py`), `SingleInstanceLock` preventing double-launch order storms, TTL staleness fail-safes on Cold/Warm caches, and `WebSocketHeartbeatWatchdog` freezing new entries while keeping `reduceOnly` exits active. |
| **Elevation of Privilege** | Compromised API key withdrawing funds, `VIEWER` triggering/resetting kill-switches, or unguarded leverage blow-ups. | `validate_api_key_policy()` rejects `can_withdraw`, `can_internal_transfer`, missing IP restrictions, and `0.0.0.0/0` wildcards. RBAC restricts kill-switch resets to `OPERATOR` + `"CONFIRM_RESET"`. Risk presets cap leverage & require explicit confirmation above `5x`. |

---

## 4. Residual Risks & Out-of-Scope
- **Compromised Host OS / Memory Scraper:** A root-level infostealer on the user's laptop can read RAM while credentials are unlocked in `scoped_decrypt()`. Mitigation: run on a clean OS, use a strong `DANDELION_MASTER_PASSPHRASE` (Scrypt KDF), and use an external KMS (`allow_local_key_provider=False`) for Model B servers.
- **Home Power / ISP Loss (Model A):** Resting `reduceOnly` `MARK_PRICE` stop-losses remain live on the exchange server, but adaptive trailing updates pause while the laptop is offline.
- **Exchange Insolvency / Extreme Liquidation Cascades:** Counterparty custody risk and exchange-side outage/slippage beyond stop orders cannot be eliminated by client software.
- **Non-Reversible Human Error:** Misconfigured strategy rules remain the user's responsibility; always pass `ExpandingWalkForwardEvaluator` and `SHADOW_DRY_RUN` first.

---

## 5. Production Security Checklist
- [ ] Exchange API keys grant **Read + Futures Trade ONLY** (no Withdraw / Transfer).
- [ ] Static IP whitelisting enabled (no wildcards); OKX 14-day / Bybit 90-day expiry monitored.
- [ ] Account set to **One-Way Mode** & **Single-Asset Mode** (`Isolated` margin recommended).
- [ ] External KMS/Vault provider configured (`VaultConfig(allow_local_key_provider=False)`) for 24/7 server deployments.
- [ ] Private vulnerability reports submitted via GitHub Security Advisories (see `SECURITY.md`).
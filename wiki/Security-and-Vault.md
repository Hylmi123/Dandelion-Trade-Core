# Security and Vault

`dandelion-trade-core` handles multi-account exchange API keys. To protect funds even if a database is exposed, `src/security/vault.py` enforces strict exchange-side permission checks, **Envelope Encryption**, short-lived in-memory decryption, and automatic secret redaction.

See also the repository's [SECURITY.md](../SECURITY.md) for vulnerability reporting instructions.

---

## 1. Mandatory Exchange API Key Rules

Before you add any key to `CredentialVault`, configure it on your exchange with:

1. **Read + Futures Trade ONLY** (`can_read=True`, `can_trade_futures=True`).
2. **NO Withdrawals** (`can_withdraw=False`).
3. **NO Internal Transfers** (`can_internal_transfer=False`).
4. **IP Whitelisting Enabled** (`ip_restricted=True`) bound exclusively to your execution server's static outbound IP(s) or narrow CIDR range(s). Wildcard entries like `0.0.0.0/0` or `::/0` (`prefixlen == 0`) are rejected.

### Policy Enforcement (`validate_api_key_policy`)

Every call to `vault.store_credential(...)` validates an `ExchangeApiPermissionSnapshot`:

| Failure Condition | Exception Raised |
| :--- | :--- |
| `verified_at` older than `max_verification_age_seconds` (default `3600s` / 1h) or `> 60s` in the future | `PolicyStaleError` |
| `can_withdraw=True` or `can_internal_transfer=True` | `ForbiddenPermissionError` |
| `can_read=False` or `can_trade_futures=False` | `InsufficientPermissionError` |
| `ip_restricted=False`, empty `whitelisted_ips`, invalid IP/CIDR, `0.0.0.0/0`, `::/0`, or missing `required_egress_ips` | `IPWhitelistError` |

Rejected attempts still record a `POLICY_REJECTED` event in the vault audit log.

---

## 2. How Envelope Encryption Works

Instead of encrypting every account with one shared password, `CredentialVault` uses two-layer **AES-256-GCM Envelope Encryption**:

```mermaid
flowchart LR
    P["API Key + Secret + Passphrase (JSON)"] --> E["Encrypt with unique 32-byte DEK + 12-byte nonce (AES-256-GCM + AAD)"]
    E --> DB["EncryptedCredentialRecord (ciphertext + nonce + fingerprint)"]
    DEK["Per-Record DEK"] --> KMS["KeyEncryptionProvider.wrap_key() (KEK)"]
    KMS --> WD["wrapped_dek_b64 + key_version"]
    WD --> DB
```

* **Additional Authenticated Data (AAD):** `dtc-vault-v{schema_version}|{account_id}|{exchange_id}|{key_version}` binds the ciphertext and wrapped DEK to the exact account, exchange, and key version. Copying a ciphertext row onto another account fails decryption immediately.
* **Fingerprinting:** Only the first 12 hex characters of `sha256("dtc-fp:" + api_key)` are stored for logging/display (`compute_api_key_fingerprint`).
* **No Plaintext Secrets:** Returned `DecryptedCredentials` wrap `api_key`, `api_secret`, and `passphrase` in Pydantic `SecretStr`.

> [!WARNING]
> **`LocalEnvKeyProvider` is for development and testing only.** It stores 32-byte keys in memory and reports `is_external_kms = False`. For production deployments, set `VaultConfig(allow_local_key_provider=False)` and supply your own `KeyEncryptionProvider` backed by AWS KMS, GCP KMS, Azure Key Vault, or HashiCorp Vault. (An external KMS adapter is **not** bundled yet in `v0.3.0`.)

---

## 3. Credential Lifecycle (`CredentialVault`)

| Method | What it does | Audit Action |
| :--- | :--- | :--- |
| `store_credential(...)` | Validates API policy, generates a fresh 32-byte DEK & 12-byte nonce, encrypts JSON payload, wraps DEK, saves `EncryptedCredentialRecord` | `STORE` (or `POLICY_REJECTED`) |
| `get_record(account_id, exchange_id)` | Returns metadata and encrypted blob (never plaintext) | — |
| `scoped_decrypt(account_id, exchange_id)` | Context manager: rejects revoked keys (`CredentialRevokedError`), decrypts into `SecretStr`, yields credentials, and drops the reference in `finally` | `DECRYPT` (or `DECRYPT_FAILED`) |
| `rotate_credential(account_id, exchange_id)` | Re-encrypts an active credential with a fresh DEK, fresh nonce, and the provider's active KEK `key_version` | `ROTATE` |
| `revoke_credential(account_id, exchange_id)` | Marks `revoked=True`; future `scoped_decrypt` and `rotate_credential` calls fail | `REVOKE` |

### Minimal Usage Example

```python
from datetime import UTC, datetime
from src.security import (
    CredentialVault,
    ExchangeApiPermissionSnapshot,
    LocalEnvKeyProvider,
    VaultConfig,
)

# DEV/TEST ONLY key provider (use an external KMS in production)
provider = LocalEnvKeyProvider.from_base64_keyring(
    {"v1": "<base64-encoded-32-byte-key>"},
    active_key_version="v1",
)
vault = CredentialVault(
    provider,
    config=VaultConfig(
        allow_local_key_provider=True,
        required_egress_ips=frozenset({"203.0.113.10"}),
    ),
)

record = vault.store_credential(
    account_id="acct_01",
    exchange_id="binanceusdm",
    api_key="your_api_key",
    api_secret="your_api_secret",
    permissions=ExchangeApiPermissionSnapshot(
        exchange_id="binanceusdm",
        can_read=True,
        can_trade_futures=True,
        can_withdraw=False,
        can_internal_transfer=False,
        ip_restricted=True,
        whitelisted_ips=("203.0.113.10/32",),
        verified_at=datetime.now(UTC),
    ),
)

with vault.scoped_decrypt("acct_01", "binanceusdm") as creds:
    # Only read .get_secret_value() inside the short-lived execution call
    api_key = creds.api_key.get_secret_value()
    _ = api_key
```

---

## 4. Preventing Secret Leaks in Logs

Use `SecretScrubbingFilter` (and/or `redact_secrets(text, known_secrets)`):

```python
from src.observability import configure_structured_logging
from src.security import SecretScrubbingFilter

secret_filter = SecretScrubbingFilter()
secret_filter.register_secret("super_secret_value")
logger = configure_structured_logging(secret_filter=secret_filter)
```

Any registered secret of length `>= 4` is replaced with `[REDACTED]`, and `record.args` is cleared after formatting.

> [!CAUTION]
> Always pass `secret_filter` explicitly when calling `configure_structured_logging()`. By default, `StructuredJsonFormatter()` is instantiated with an empty `secrets_to_scrub` tuple.

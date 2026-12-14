# Security Policy & Multi-Account Credential Standards

`dandelion-trade-core` is architected to interact with multi-account exchange APIs. Protecting user funds against unauthorized access, credential leaks, and market manipulation (*wash trading*) is a primary design requirement.

---

## 1. Mandatory API Key Controls
Before storing or activating any exchange API credential in `dandelion-trade-core`, the system enforces the following rules:
- **Zero Withdrawal Permissions:** API keys with `Withdraw` or `Internal Transfer` permissions enabled must be rejected immediately upon validation.
- **Mandatory Exchange-Side IP Whitelisting:** Users must bind their exchange API keys exclusively to the static outbound IP address(es) of the execution server. Credentials without active IP restrictions are rejected to prevent unauthorized *wash trading* even in the event of database compromise.
- **Minimum Scope Principle:** Only `Read` and `Spot/Futures Trade` permissions are permitted.

## 2. Cryptographic Storage (Envelope Encryption)
- **Envelope Encryption:** User API keys and secrets are encrypted at rest using **Envelope Encryption**—combining a unique per-user Data Encryption Key (DEK) with a Master Key managed via an external Key Management Service (KMS) or isolated HashiCorp Vault instance.
- **Zero Plaintext Logging:** Secrets, API keys, signatures, and decrypted payloads must never be written to application logs, error traces, metrics, or stdout/stderr.
- **In-Memory Scoped Decryption:** Decrypted credentials exist strictly within short-lived async execution contexts and are dereferenced immediately after request signing.

## 3. Execution & Liquidity Safeguards
- **Liquidity Cap:** Aggregated multi-account order volume per signal batch is hard-capped at **5% of available orderbook depth within a 0.5% spread**.
- **Batch Jitter:** Multi-account order dispatch uses randomized delays (`50–300ms`) and limit orders with expiration timeouts to mitigate *self-front-running*.

## 4. Reporting a Vulnerability
If you discover a security vulnerability in `dandelion-trade-core`, **do not open a public GitHub issue**.

Please report the vulnerability privately to the repository maintainers via GitHub Security Advisories (**Security -> Advisories -> Report a vulnerability**) with:
1. A clear description of the vulnerability and affected module(s);
2. Step-by-step reproduction instructions or proof-of-concept;
3. Potential impact assessment.

We aim to acknowledge reports within 48 hours and provide a patched release as quickly as possible.

# Control Plane API and Observability

`src/api/control_plane.py` provides a FastAPI control plane for managing credentials, strategy profiles, emergency kill switches, audit logs, and Prometheus metrics—with RBAC, bearer-token hashing, sliding-window rate limiting, and correlation IDs.

> [!NOTE]
> `create_control_plane_app()` disables interactive Swagger/ReDoc (`docs_url=None`, `redoc_url=None`) to minimize exposed attack surface. Use this page as your endpoint reference.

---

## 1. Authentication & Roles (RBAC)

Every `/v1/*` route requires an `Authorization: Bearer <token>` header. Tokens are **never stored in plaintext** in `ControlPlaneConfig`—store their SHA-256 hex digest using `hash_bearer_token(raw_token)` and match using constant-time `hmac.compare_digest`.

| Role (`UserRole`) | Permissions |
| :--- | :--- |
| `VIEWER` | Read status, credential metadata, strategies, and audit logs |
| `EMERGENCY` | Everything in `VIEWER` + **trip** global or per-account kill switches |
| `OPERATOR` | Everything in `EMERGENCY` + store/rotate/revoke credentials, upsert strategies, and **reset** kill switches |

### Rate Limiting & CORS
* **Authenticated requests:** Rate-limited per principal (`principal:{principal_id}`), default `60` requests per `60s` (`429`).
* **Failed auth attempts:** Rate-limited per client IP (`unauth:{client_ip}`) (`429`).
* **Invalid/missing token:** `401`. Insufficient role: `403`.
* **CORS:** Enabled only when `ControlPlaneConfig.allowed_origins` is non-empty (`allow_credentials=False`, methods `GET`, `POST`, `PUT`, headers `Authorization`, `Content-Type`, `X-Request-ID`).

---

## 2. Complete Endpoint Reference

### Health & Metrics

| Method | Path | Auth | Success | Description |
| :--- | :--- | :--- | :--- | :--- |
| `GET` | `/health`, `/healthz` | None | `200` | Liveness probe (`{"status": "ok"}`) |
| `GET` | `/readyz` | None | `200` / `503` | Readiness probe (`status`, `global_entry_allowed`, `audit_counts`) |
| `GET` | `/metrics` | Optional (`metrics_require_auth`, default `False`) | `200` | Prometheus text exposition (`text/plain; version=0.0.4`) |

### Control Plane (`/v1`)

| Method | Path | Min Role | Request Body | Success | Common Errors |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `GET` | `/v1/status` | `VIEWER` | — | `200` `StatusResponse` | `401`, `429` |
| `POST` | `/v1/credentials` | `OPERATOR` | `StoreCredentialRequest` | `201` `CredentialMetadataResponse` | `400` (`ValueError`), `403` (policy/IP/perm) |
| `GET` | `/v1/accounts/{account_id}/credentials/{exchange_id}` | `VIEWER` | — | `200` `CredentialMetadataResponse` | `404` |
| `POST` | `/v1/accounts/{account_id}/credentials/{exchange_id}/rotate` | `OPERATOR` | — | `200` `CredentialMetadataResponse` | `400` (revoked), `404` |
| `POST` | `/v1/accounts/{account_id}/credentials/{exchange_id}/revoke` | `OPERATOR` | `KillSwitchRequest` (`reason`) | `200` `CredentialMetadataResponse` | `404` |
| `GET` | `/v1/strategies` | `VIEWER` | — | `200` `list[StrategySummaryResponse]` | `401` |
| `PUT` | `/v1/strategies/{profile_id}` | `OPERATOR` | `StrategyProfile` | `200` `StrategySummaryResponse` | `400` (`profile_id` mismatch) |
| `POST` | `/v1/kill-switch/global` | `EMERGENCY` | `KillSwitchRequest` (`reason`) | `200` (`scope="GLOBAL"`, `status="TRIPPED"`) | `403` |
| `POST` | `/v1/kill-switch/accounts/{account_id}` | `EMERGENCY` | `KillSwitchRequest` (`reason`) | `200` (`scope=account_id`, `status="TRIPPED"`) | `403` |
| `POST` | `/v1/kill-switch/global/reset` | `OPERATOR` | `KillSwitchResetRequest` | `200` (`scope="GLOBAL"`, `status="RESET"`) | `400` (wrong confirmation) |
| `POST` | `/v1/kill-switch/accounts/{account_id}/reset` | `OPERATOR` | `KillSwitchResetRequest` | `200` (`scope=account_id`, `status="RESET"`) | `400` (wrong confirmation) |
| `GET` | `/v1/audit/executions?limit=50` | `VIEWER` | — (`limit` `1..200`) | `200` `list[ExecutionTelemetry]` | `401` |
| `GET` | `/v1/audit/security?limit=50` | `VIEWER` | — (`limit` `1..200`) | `200` `list[VaultAuditEvent]` | `401` |

### Resetting a Kill Switch (`CONFIRM_RESET`)

Resetting a tripped circuit breaker requires the exact confirmation string `"CONFIRM_RESET"` to prevent accidental resets:

```bash
# Trip global kill switch (EMERGENCY or OPERATOR token)
curl -X POST http://localhost:8000/v1/kill-switch/global \
  -H "Authorization: Bearer $EMERGENCY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"reason": "Abnormal exchange spread spike"}'

# Reset global kill switch (OPERATOR token only)
curl -X POST http://localhost:8000/v1/kill-switch/global/reset \
  -H "Authorization: Bearer $OPERATOR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"confirmation": "CONFIRM_RESET", "reason": "Exchange spreads normalized"}'
```

---

## 3. Structured Logging & Correlation IDs (`src/observability/logging.py`)

Every HTTP request passes through `observability_middleware`:
* Reads `X-Request-ID` if it matches `^[A-Za-z0-9_.\-]{1,64}$`; otherwise generates a new `uuid4().hex`.
* Binds it to a `ContextVar` (`get_correlation_id()` / `set_correlation_id()` / `reset_correlation_id()`) and echoes `X-Request-ID` on the response.
* Logs compact single-line JSON via `StructuredJsonFormatter` with `timestamp` (UTC ISO8601), `level`, `logger`, `message`, `correlation_id`, any `extra` attributes, and optional `exception`.

---

## 4. Prometheus Metrics (`src/observability/metrics.py`)

`MetricsRegistry` is thread-safe with zero external dependencies. Metrics exposed on `GET /metrics`:

| Metric | Type | Labels | Meaning |
| :--- | :--- | :--- | :--- |
| `dtc_http_requests_total` | Counter | `method`, `path`, `status` | Total HTTP requests |
| `dtc_http_request_duration_ms_sum` | Counter | `method`, `path` | Total HTTP request latency (ms) |
| `dtc_http_request_duration_ms_count` | Counter | `method`, `path` | HTTP request count for avg latency |
| `dtc_executions_total` | Counter | `outcome`, `side`, `sleeve` | Live execution outcomes |
| `dtc_execution_latency_ms_sum` | Counter | `outcome` | Submit-to-terminal execution latency (ms) |
| `dtc_execution_filled_ratio_sum` | Counter | `sleeve` | Sum of fill ratios |
| `dtc_circuit_breaker_global_tripped` | Gauge | — | `1` when global kill switch is tripped, else `0` |
| `dtc_registered_strategies` | Gauge | — | Count of strategies registered via API |
| `dtc_audit_records_total` | Gauge | `kind` | Counts of `decisions`, `wave_allocations`, `execution_telemetry`, `security_events` |

---

## 5. Audit Storage & TimescaleDB Schema (`src/storage/`)

`src/storage/schema.sql` defines 5 tables ready for PostgreSQL + TimescaleDB:

| Table | Hypertable Time Column | Append-Only? |
| :--- | :--- | :--- |
| `encrypted_credentials` | *(normal table, PK `(account_id, exchange_id)`)* | Mutable (supports rotation & revocation) |
| `decision_log` | `timestamp` | Yes (`trg_decision_log_immutable`) |
| `wave_allocation_log` | `created_at` | Yes (`trg_wave_allocation_log_immutable`) |
| `execution_telemetry_log` | `recorded_at` | Yes (`trg_execution_telemetry_log_immutable`) |
| `security_audit_log` | `timestamp` | Yes (`trg_security_audit_log_immutable`) |

Append-only tables attach `prevent_audit_mutation()`, a trigger that raises an exception on any `UPDATE` or `DELETE`.

> [!WARNING]
> In `v0.3.0`, only **`InMemoryAuditStorage`** is implemented in `src/storage/repositories.py` (enforcing append-only uniqueness by ID and raising `AppendOnlyViolationError` on duplicates). No PostgreSQL/TimescaleDB driver is bundled in `pyproject.toml` yet—wire your own `AuditStorageProtocol` adapter against `schema.sql` for persistent production storage. Strategies registered via `PUT /v1/strategies/{profile_id}` are also held in memory.

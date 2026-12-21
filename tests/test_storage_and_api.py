from __future__ import annotations

import re
import secrets
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from src.api import (
    ApiPrincipal,
    ControlPlaneConfig,
    UserRole,
    create_control_plane_app,
    hash_bearer_token,
)
from src.engine.scoring_engine import build_default_trend_pullback_profile
from src.execution.live_executor import CircuitBreaker
from src.security import CredentialVault, LocalEnvKeyProvider
from src.storage import (
    AppendOnlyViolationError,
    DecisionLogRecord,
    InMemoryAuditStorage,
    StorageAuditSinkAdapter,
)

_NOW = datetime(2026, 12, 22, 0, 5, 0, tzinfo=UTC)
_VIEWER_TOKEN = "viewer-secret-token-001"
_EMERGENCY_TOKEN = "emergency-secret-token-002"
_OPERATOR_TOKEN = "operator-secret-token-003"


def _build_app(
    *,
    rate_limit_requests: int = 60,
) -> tuple[TestClient, CircuitBreaker, InMemoryAuditStorage]:
    storage = InMemoryAuditStorage()
    sink = StorageAuditSinkAdapter(storage)
    kms = LocalEnvKeyProvider({"kek-v1": secrets.token_bytes(32)}, active_key_version="kek-v1")
    vault = CredentialVault(kms, audit_sink=sink, clock=lambda: _NOW)
    breaker = CircuitBreaker(clock=lambda: _NOW)
    cfg = ControlPlaneConfig(
        principals=(
            ApiPrincipal(
                principal_id="viewer_1",
                token_sha256=hash_bearer_token(_VIEWER_TOKEN),
                role=UserRole.VIEWER,
            ),
            ApiPrincipal(
                principal_id="emergency_1",
                token_sha256=hash_bearer_token(_EMERGENCY_TOKEN),
                role=UserRole.EMERGENCY,
            ),
            ApiPrincipal(
                principal_id="operator_1",
                token_sha256=hash_bearer_token(_OPERATOR_TOKEN),
                role=UserRole.OPERATOR,
            ),
        ),
        rate_limit_requests=rate_limit_requests,
        rate_limit_window_seconds=60,
    )
    app = create_control_plane_app(
        config=cfg,
        vault=vault,
        circuit_breaker=breaker,
        storage=storage,
        clock=lambda: _NOW,
    )
    return TestClient(app), breaker, storage


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_schema_sql_uses_numeric_and_append_only_triggers() -> None:
    sql_path = Path("src/storage/schema.sql")
    sql = sql_path.read_text(encoding="utf-8")
    sql_no_comments = re.sub(r"--.*?$", "", sql, flags=re.MULTILINE)
    assert "NUMERIC(" in sql_no_comments
    assert "prevent_audit_mutation" in sql_no_comments
    assert "create_hypertable" in sql_no_comments
    assert (
        re.search(r"\b(FLOAT|DOUBLE PRECISION|REAL)\b", sql_no_comments, flags=re.IGNORECASE)
        is None
    )

def test_in_memory_storage_is_append_only() -> None:
    storage = InMemoryAuditStorage()
    rec = DecisionLogRecord(
        decision_id=uuid4(),
        timestamp=_NOW,
        market_type="cex_perpetual_futures",
        symbol="BTC/USDT:USDT",
        regime="trend_pullback",
        action="BUY",
        total_score="85.0",
        activation_threshold="75.0",
        breakdown_json="[]",
    )
    storage.append_decision(rec)
    with pytest.raises(AppendOnlyViolationError):
        storage.append_decision(rec)


def test_auth_rbac_and_zero_secret_credential_endpoints() -> None:
    client, _, storage = _build_app()

    assert client.get("/health").status_code == 200
    assert client.get("/v1/status").status_code == 401
    assert client.get("/v1/status", headers=_auth("bad-token")).status_code == 401
    assert client.get("/v1/status", headers=_auth(_VIEWER_TOKEN)).status_code == 200

    api_key = "EXCHANGE_KEY_SECRET_ABCDE"
    api_secret = "EXCHANGE_API_SECRET_VWXYZ"
    cred_payload = {
        "account_id": "acc_1",
        "exchange_id": "binanceusdm",
        "api_key": api_key,
        "api_secret": api_secret,
        "permissions": {
            "exchange_id": "binanceusdm",
            "can_read": True,
            "can_trade_futures": True,
            "can_withdraw": False,
            "can_internal_transfer": False,
            "ip_restricted": True,
            "whitelisted_ips": ["203.0.113.10/32"],
            "verified_at": _NOW.isoformat(),
        },
    }

    # Viewer cannot store credentials
    assert (
        client.post("/v1/credentials", json=cred_payload, headers=_auth(_VIEWER_TOKEN)).status_code
        == 403
    )

    # Operator succeeds, zero plaintext returned
    res = client.post("/v1/credentials", json=cred_payload, headers=_auth(_OPERATOR_TOKEN))
    assert res.status_code == 201
    assert api_key not in res.text
    assert api_secret not in res.text
    assert len(res.json()["api_key_fingerprint"]) == 12

    # Metadata endpoint also exposes zero plaintext/ciphertext
    meta_res = client.get(
        "/v1/accounts/acc_1/credentials/binanceusdm",
        headers=_auth(_VIEWER_TOKEN),
    )
    assert meta_res.status_code == 200
    assert api_key not in meta_res.text
    assert api_secret not in meta_res.text
    assert "ciphertext_b64" not in meta_res.text

    # Withdraw-enabled key is rejected (403) and logged to append-only audit store
    bad_payload = {
        **cred_payload,
        "account_id": "acc_bad",
        "permissions": {**cred_payload["permissions"], "can_withdraw": True},
    }
    bad_res = client.post("/v1/credentials", json=bad_payload, headers=_auth(_OPERATOR_TOKEN))
    assert bad_res.status_code == 403

    audit_res = client.get("/v1/audit/security", headers=_auth(_VIEWER_TOKEN))
    assert audit_res.status_code == 200
    assert api_key not in audit_res.text
    assert api_secret not in audit_res.text
    assert storage.count_summary()["security_events"] == 2


def test_kill_switch_rbac_and_confirmation_guard() -> None:
    client, breaker, _ = _build_app()

    # Viewer cannot trip kill-switch
    assert (
        client.post(
            "/v1/kill-switch/global",
            json={"reason": "test"},
            headers=_auth(_VIEWER_TOKEN),
        ).status_code
        == 403
    )

    # Emergency role CAN trip global kill-switch
    trip = client.post(
        "/v1/kill-switch/global",
        json={"reason": "Abnormal spread cascade"},
        headers=_auth(_EMERGENCY_TOKEN),
    )
    assert trip.status_code == 200
    assert breaker.is_entry_allowed("acc_1")[0] is False

    # Emergency role CANNOT reset kill-switch
    assert (
        client.post(
            "/v1/kill-switch/global/reset",
            json={"confirmation": "CONFIRM_RESET", "reason": "recovery"},
            headers=_auth(_EMERGENCY_TOKEN),
        ).status_code
        == 403
    )

    # Operator without exact confirmation phrase is rejected
    assert (
        client.post(
            "/v1/kill-switch/global/reset",
            json={"confirmation": "yes", "reason": "recovery"},
            headers=_auth(_OPERATOR_TOKEN),
        ).status_code
        == 400
    )

    # Operator with exact confirmation resets cleanly
    reset = client.post(
        "/v1/kill-switch/global/reset",
        json={"confirmation": "CONFIRM_RESET", "reason": "exchange recovered"},
        headers=_auth(_OPERATOR_TOKEN),
    )
    assert reset.status_code == 200
    assert breaker.is_entry_allowed("acc_1")[0] is True


def test_strategy_registration_and_rate_limiter() -> None:
    client, _, _ = _build_app(rate_limit_requests=3)
    profile = build_default_trend_pullback_profile()

    put_res = client.put(
        f"/v1/strategies/{profile.profile_id}",
        json=profile.model_dump(mode="json"),
        headers=_auth(_OPERATOR_TOKEN),
    )
    assert put_res.status_code == 200
    assert client.get("/v1/strategies", headers=_auth(_VIEWER_TOKEN)).status_code == 200
    assert client.get("/v1/status", headers=_auth(_VIEWER_TOKEN)).status_code == 200

    # Rate limit exceeded (each principal has its own bucket; viewer already used 2/3)
    assert client.get("/v1/status", headers=_auth(_VIEWER_TOKEN)).status_code == 200
    assert client.get("/v1/status", headers=_auth(_VIEWER_TOKEN)).status_code == 429

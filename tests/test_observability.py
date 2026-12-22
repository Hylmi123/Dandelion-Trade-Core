import io
import json
import logging
import secrets
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from src.api import (
    ApiPrincipal,
    ControlPlaneConfig,
    UserRole,
    create_control_plane_app,
    hash_bearer_token,
)
from src.execution.live_executor import CircuitBreaker, ExecutionOutcome, ExecutionTelemetry
from src.execution.multi_account_allocator import StrategySleeve
from src.execution.paper_executor import OrderSide
from src.fees import ExecutionRole
from src.observability import (
    MetricsRegistry,
    StructuredJsonFormatter,
    configure_structured_logging,
    get_correlation_id,
    reset_correlation_id,
    set_correlation_id,
)
from src.security import CredentialVault, LocalEnvKeyProvider, SecretScrubbingFilter
from src.storage import InMemoryAuditStorage, StorageAuditSinkAdapter

_NOW = datetime(2026, 12, 22, 2, 55, 0, tzinfo=UTC)
_EMERGENCY_TOKEN = "obs-emergency-token-123"
_VIEWER_TOKEN = "obs-viewer-token-456"


def test_structured_json_logging_correlation_and_secret_scrubbing() -> None:
    stream = io.StringIO()
    secret = "LIVE_EXCHANGE_SECRET_99999"
    scrub_filter = SecretScrubbingFilter([secret])
    logger = configure_structured_logging(
        logger_name="test_obs_logger",
        secret_filter=scrub_filter,
        stream=stream,
    )
    # Replace formatter with secret-aware instance as well to scrub extra fields
    logger.handlers[0].setFormatter(StructuredJsonFormatter(secrets_to_scrub=(secret,)))

    assert get_correlation_id() is None
    token = set_correlation_id("wave-corr-123")
    try:
        logger.info("Order failed with key=%s", secret, extra={"raw": secret})
    finally:
        reset_correlation_id(token)
    assert get_correlation_id() is None

    parsed = json.loads(stream.getvalue().strip())
    assert parsed["correlation_id"] == "wave-corr-123"
    assert parsed["level"] == "INFO"
    assert secret not in stream.getvalue()
    assert "[REDACTED]" in parsed["message"]
    assert parsed["raw"] == "[REDACTED]"


def test_metrics_registry_prometheus_format_and_execution_telemetry() -> None:
    reg = MetricsRegistry()
    tel = ExecutionTelemetry(
        wave_id="wave-1",
        client_order_id="dtc0123456789abcdef012345678",
        account_id="acc_1",
        sleeve=StrategySleeve.SWING,
        symbol="BTC/USDT:USDT",
        side=OrderSide.LONG,
        outcome=ExecutionOutcome.FILLED,
        requested_quantity=Decimal("0.1"),
        filled_quantity=Decimal("0.1"),
        fill_ratio=Decimal(1),
        intended_price=Decimal(50000),
        spread_pct_at_submit=Decimal("0.0001"),
        entry_role=ExecutionRole.MAKER,
        maker_assumed=True,
        submit_to_terminal_ms=145,
        sl_protected=True,
        recorded_at=_NOW,
    )
    reg.record_execution_telemetry(tel)
    output = reg.render_prometheus_text()

    assert "# TYPE dtc_executions_total counter" in output
    assert 'dtc_executions_total{outcome="FILLED",side="LONG",sleeve="SWING"} 1' in output
    assert 'dtc_execution_latency_ms_sum{outcome="FILLED"} 145' in output

    with pytest.raises(ValueError, match=">= 0"):
        reg.inc_counter("bad_counter", -1.0)


def test_control_plane_healthz_readyz_metrics_and_request_id() -> None:
    storage = InMemoryAuditStorage()
    sink = StorageAuditSinkAdapter(storage)
    kms = LocalEnvKeyProvider({"kek-v1": secrets.token_bytes(32)}, active_key_version="kek-v1")
    vault = CredentialVault(kms, audit_sink=sink, clock=lambda: _NOW)
    breaker = CircuitBreaker(clock=lambda: _NOW)
    metrics = MetricsRegistry()
    cfg = ControlPlaneConfig(
        principals=(
            ApiPrincipal(
                principal_id="viewer_obs",
                token_sha256=hash_bearer_token(_VIEWER_TOKEN),
                role=UserRole.VIEWER,
            ),
            ApiPrincipal(
                principal_id="emergency_obs",
                token_sha256=hash_bearer_token(_EMERGENCY_TOKEN),
                role=UserRole.EMERGENCY,
            ),
        ),
        metrics_require_auth=False,
    )
    app = create_control_plane_app(
        config=cfg,
        vault=vault,
        circuit_breaker=breaker,
        storage=storage,
        clock=lambda: _NOW,
        metrics_registry=metrics,
    )
    client = TestClient(app)

    # /healthz & /readyz
    hz = client.get("/healthz", headers={"X-Request-ID": "req-custom-77"})
    assert hz.status_code == 200
    assert hz.headers["X-Request-ID"] == "req-custom-77"
    assert client.get("/readyz").json()["status"] == "ready"

    # Trip kill-switch -> /metrics updates gauge dtc_circuit_breaker_global_tripped to 1
    assert (
        client.post(
            "/v1/kill-switch/global",
            json={"reason": "Volatility circuit"},
            headers={"Authorization": f"Bearer {_EMERGENCY_TOKEN}"},
        ).status_code
        == 200
    )
    metrics_res = client.get("/metrics")
    assert metrics_res.status_code == 200
    assert "text/plain" in metrics_res.headers["content-type"]
    assert "dtc_circuit_breaker_global_tripped 1" in metrics_res.text
    assert "dtc_http_requests_total" in metrics_res.text
    assert len(metrics_res.headers["X-Request-ID"]) == 32


def test_metrics_endpoint_can_require_auth() -> None:
    storage = InMemoryAuditStorage()
    kms = LocalEnvKeyProvider({"kek-v1": secrets.token_bytes(32)}, active_key_version="kek-v1")
    vault = CredentialVault(kms, clock=lambda: _NOW)
    breaker = CircuitBreaker(clock=lambda: _NOW)
    cfg = ControlPlaneConfig(
        principals=(
            ApiPrincipal(
                principal_id="viewer_obs",
                token_sha256=hash_bearer_token(_VIEWER_TOKEN),
                role=UserRole.VIEWER,
            ),
        ),
        metrics_require_auth=True,
    )
    app = create_control_plane_app(
        config=cfg,
        vault=vault,
        circuit_breaker=breaker,
        storage=storage,
        clock=lambda: _NOW,
    )
    client = TestClient(app)
    assert client.get("/metrics").status_code == 401
    assert (
        client.get("/metrics", headers={"Authorization": f"Bearer {_VIEWER_TOKEN}"}).status_code
        == 200
    )

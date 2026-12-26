import pytest
from fastapi.testclient import TestClient

from src.api.asgi import app, create_default_asgi_app
from src.api.control_plane import hash_bearer_token


def test_default_asgi_app_exposes_health_readyz_metrics_and_protects_v1() -> None:
    client = TestClient(app)
    assert client.get("/health").status_code == 200
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 200
    metrics = client.get("/metrics")
    assert metrics.status_code == 200
    assert "dtc_circuit_breaker_global_tripped" in metrics.text
    assert client.get("/v1/status").status_code == 401


def test_asgi_app_accepts_valid_env_hash_and_rejects_malformed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_token = "operator-env-secret-token-xyz"
    monkeypatch.setenv("DTC_OPERATOR_TOKEN_SHA256", hash_bearer_token(raw_token))
    custom_app = create_default_asgi_app()
    client = TestClient(custom_app)
    res = client.get("/v1/status", headers={"Authorization": f"Bearer {raw_token}"})
    assert res.status_code == 200

    monkeypatch.setenv("DTC_OPERATOR_TOKEN_SHA256", "not-a-valid-sha256")
    with pytest.raises(ValueError, match="64-character"):
        create_default_asgi_app()
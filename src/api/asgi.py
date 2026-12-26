import os
import secrets

from fastapi import FastAPI

from src.api.control_plane import (
    ApiPrincipal,
    ControlPlaneConfig,
    UserRole,
    create_control_plane_app,
    hash_bearer_token,
)
from src.execution.circuit_breaker import CircuitBreaker
from src.security.vault import CredentialVault, LocalEnvKeyProvider
from src.storage.repositories import InMemoryAuditStorage, StorageAuditSinkAdapter

_HEX_CHARS = frozenset("0123456789abcdef")


def _resolve_operator_token_hash() -> str:
    env_hash = os.environ.get("DTC_OPERATOR_TOKEN_SHA256", "").strip().lower()
    if not env_hash:
        # Fail-closed ephemeral token hash when no operator hash is configured
        return hash_bearer_token(secrets.token_urlsafe(32))
    if len(env_hash) != 64 or not all(ch in _HEX_CHARS for ch in env_hash):
        raise ValueError("DTC_OPERATOR_TOKEN_SHA256 must be a valid 64-character hex SHA-256 hash.")
    return env_hash


def create_default_asgi_app() -> FastAPI:
    """Build a fail-closed FastAPI control-plane instance ready for uvicorn/Docker."""
    storage = InMemoryAuditStorage()
    audit_sink = StorageAuditSinkAdapter(storage)
    key_provider = LocalEnvKeyProvider(
        {"ephemeral-v1": secrets.token_bytes(32)},
        active_key_version="ephemeral-v1",
    )
    vault = CredentialVault(key_provider, audit_sink=audit_sink)
    breaker = CircuitBreaker()
    cfg = ControlPlaneConfig(
        principals=(
            ApiPrincipal(
                principal_id="operator",
                token_sha256=_resolve_operator_token_hash(),
                role=UserRole.OPERATOR,
            ),
        ),
        metrics_require_auth=False,
    )
    return create_control_plane_app(
        config=cfg,
        vault=vault,
        circuit_breaker=breaker,
        storage=storage,
    )


# Module-level ASGI app entrypoint: `uvicorn src.api.asgi:app --host 127.0.0.1 --port 8000`
app: FastAPI = create_default_asgi_app()
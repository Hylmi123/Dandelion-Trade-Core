import hashlib
import hmac
import logging
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from enum import Enum
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Security, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from src.engine.scoring_engine import StrategyProfile
from src.execution.live_executor import CircuitBreaker, ExecutionTelemetry
from src.observability.logging import reset_correlation_id, set_correlation_id
from src.observability.metrics import MetricsRegistry
from src.security.vault import (
    AuditAction,
    CredentialNotFoundError,
    CredentialRevokedError,
    CredentialVault,
    EncryptedCredentialRecord,
    ExchangeApiPermissionSnapshot,
    ForbiddenPermissionError,
    InsufficientPermissionError,
    IPWhitelistError,
    PolicyStaleError,
    VaultAuditEvent,
)
from src.storage.repositories import AuditStorageProtocol
from src.version import APP_VERSION

ClockFn = Callable[[], datetime]

_RESET_CONFIRMATION_PHRASE = "CONFIRM_RESET"
_REQUEST_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_bearer_scheme = HTTPBearer(auto_error=False)
_api_logger = logging.getLogger("dandelion_trade_core.api")


class UserRole(str, Enum):
    """RBAC roles for non-discretionary control plane operations."""

    VIEWER = "VIEWER"
    EMERGENCY = "EMERGENCY"
    OPERATOR = "OPERATOR"


def hash_bearer_token(raw_token: str) -> str:
    """Hash a control-plane bearer token using SHA-256 so plaintext tokens are never stored."""
    if not raw_token.strip():
        raise ValueError("Bearer token must not be empty.")
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


class ApiPrincipal(BaseModel):
    """Authenticated API identity mapped from a hashed bearer token."""

    model_config = ConfigDict(frozen=True)

    principal_id: str = Field(..., min_length=2)
    token_sha256: str = Field(..., min_length=64, max_length=64)
    role: UserRole


class ControlPlaneConfig(BaseModel):
    """Security and rate-limit configuration for the FastAPI control plane."""

    model_config = ConfigDict(frozen=True)

    principals: tuple[ApiPrincipal, ...] = Field(..., min_length=1)
    rate_limit_requests: int = Field(default=60, gt=0)
    rate_limit_window_seconds: int = Field(default=60, gt=0)
    allowed_origins: tuple[str, ...] = ()
    metrics_require_auth: bool = False


class StoreCredentialRequest(BaseModel):
    """Secret-safe request payload for registering exchange API credentials."""

    model_config = ConfigDict(frozen=True)

    account_id: str = Field(..., min_length=2)
    exchange_id: str = Field(..., min_length=2)
    api_key: SecretStr
    api_secret: SecretStr
    passphrase: SecretStr | None = None
    permissions: ExchangeApiPermissionSnapshot


class CredentialMetadataResponse(BaseModel):
    """Zero-secret metadata view returned to callers (no key, secret, or ciphertext)."""

    model_config = ConfigDict(frozen=True)

    account_id: str
    exchange_id: str
    key_version: str
    api_key_fingerprint: str
    whitelisted_ips: tuple[str, ...]
    permissions_verified_at: datetime
    created_at: datetime
    rotated_at: datetime | None
    revoked: bool


class KillSwitchRequest(BaseModel):
    """Reason payload for activating a non-discretionary emergency kill-switch."""

    model_config = ConfigDict(frozen=True)

    reason: str = Field(..., min_length=3, max_length=256)


class KillSwitchResetRequest(BaseModel):
    """Explicit confirmation payload required to clear a tripped circuit breaker."""

    model_config = ConfigDict(frozen=True)

    confirmation: str
    reason: str = Field(..., min_length=3, max_length=256)


class StrategySummaryResponse(BaseModel):
    """Public metadata view of a registered StrategyProfile."""

    model_config = ConfigDict(frozen=True)

    profile_id: str
    name: str
    regime: str
    direction: str
    activation_threshold: float
    rule_count: int


class StatusResponse(BaseModel):
    """High-level platform health and audit counter snapshot."""

    model_config = ConfigDict(frozen=True)

    service: str
    global_entry_allowed: bool
    global_block_reason: str | None
    registered_strategies: int
    audit_counts: dict[str, int]
    checked_at: datetime


class ReadinessResponse(BaseModel):
    """Readiness probe status checking storage and circuit breaker state."""

    model_config = ConfigDict(frozen=True)

    status: str
    global_entry_allowed: bool
    audit_counts: dict[str, int]


class SlidingWindowRateLimiter:
    """In-memory per-key sliding-window rate limiter with injectable clock."""

    def __init__(self, *, max_requests: int, window_seconds: int, clock: ClockFn) -> None:
        self._max_requests = max_requests
        self._window_seconds = window_seconds
        self._clock = clock
        self._buckets: dict[str, deque[float]] = {}

    def allow(self, key: str) -> bool:
        now_ts = self._clock().timestamp()
        cutoff = now_ts - self._window_seconds
        bucket = self._buckets.setdefault(key, deque())
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= self._max_requests:
            return False
        bucket.append(now_ts)
        return True


def _to_metadata_response(record: EncryptedCredentialRecord) -> CredentialMetadataResponse:
    return CredentialMetadataResponse(
        account_id=record.account_id,
        exchange_id=record.exchange_id,
        key_version=record.key_version,
        api_key_fingerprint=record.api_key_fingerprint,
        whitelisted_ips=record.whitelisted_ips,
        permissions_verified_at=record.permissions_verified_at,
        created_at=record.created_at,
        rotated_at=record.rotated_at,
        revoked=record.revoked,
    )


def _match_principal(
    raw_token: str,
    principals: tuple[ApiPrincipal, ...],
) -> ApiPrincipal | None:
    candidate_hash = hash_bearer_token(raw_token)
    matched: ApiPrincipal | None = None
    for principal in principals:
        if hmac.compare_digest(candidate_hash, principal.token_sha256):
            matched = principal
    return matched


def _resolve_request_id(raw_header: str | None) -> str:
    if raw_header is not None:
        stripped = raw_header.strip()
        if _REQUEST_ID_SAFE_RE.match(stripped):
            return stripped
    return uuid4().hex


def create_control_plane_app(
    *,
    config: ControlPlaneConfig,
    vault: CredentialVault,
    circuit_breaker: CircuitBreaker,
    storage: AuditStorageProtocol,
    clock: ClockFn | None = None,
    metrics_registry: MetricsRegistry | None = None,
) -> FastAPI:
    """Create a hardened FastAPI control plane (non-discretionary; zero manual trade endpoints)."""
    time_source: ClockFn = clock or _utc_now
    metrics: MetricsRegistry = metrics_registry or MetricsRegistry()
    rate_limiter = SlidingWindowRateLimiter(
        max_requests=config.rate_limit_requests,
        window_seconds=config.rate_limit_window_seconds,
        clock=time_source,
    )
    strategies: dict[str, StrategyProfile] = {}

    app = FastAPI(
        title="dandelion-trade-core Control Plane",
        version=APP_VERSION,
        docs_url=None,
        redoc_url=None,
    )

    if config.allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(config.allowed_origins),
            allow_credentials=False,
            allow_methods=["GET", "POST", "PUT"],
            allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
        )

    @app.middleware("http")
    async def observability_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        req_id = _resolve_request_id(request.headers.get("X-Request-ID"))
        token = set_correlation_id(req_id)
        started = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers["X-Request-ID"] = req_id
            return response
        finally:
            duration_ms = (time.perf_counter() - started) * 1000.0
            route = request.scope.get("route")
            route_path = getattr(route, "path", request.url.path)
            metrics.record_http_request(
                method=request.method,
                path=str(route_path),
                status_code=status_code,
                duration_ms=duration_ms,
            )
            _api_logger.info(
                "HTTP request handled",
                extra={
                    "method": request.method,
                    "path": str(route_path),
                    "status_code": status_code,
                    "duration_ms": round(duration_ms, 3),
                },
            )
            reset_correlation_id(token)

    def _authenticate(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer_scheme)],
    ) -> ApiPrincipal:
        if credentials is None or credentials.scheme.lower() != "bearer":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing or invalid Bearer token.",
            )
        principal = _match_principal(credentials.credentials, config.principals)
        if principal is None:
            client_ip = request.client.host if request.client is not None else "unknown"
            if not rate_limiter.allow(f"unauth:{client_ip}"):
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Rate limit exceeded.",
                )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized.",
            )
        if not rate_limiter.allow(f"principal:{principal.principal_id}"):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded.",
            )
        return principal

    def _require_roles(*allowed_roles: UserRole) -> Callable[[ApiPrincipal], ApiPrincipal]:
        allowed_set = frozenset(allowed_roles)

        def _checker(
            principal: Annotated[ApiPrincipal, Depends(_authenticate)],
        ) -> ApiPrincipal:
            if principal.role not in allowed_set:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Role '{principal.role.value}' is not permitted for this action.",
                )
            return principal

        return _checker

    require_viewer = _require_roles(UserRole.VIEWER, UserRole.EMERGENCY, UserRole.OPERATOR)
    require_emergency = _require_roles(UserRole.EMERGENCY, UserRole.OPERATOR)
    require_operator = _require_roles(UserRole.OPERATOR)

    def _record_control_audit(
        *,
        actor: str,
        account_id: str,
        exchange_id: str,
        action: AuditAction,
        success: bool,
        detail: str,
    ) -> None:
        storage.append_security_event(
            VaultAuditEvent(
                timestamp=time_source(),
                action=action,
                account_id=account_id,
                exchange_id=exchange_id,
                actor=actor,
                success=success,
                detail=detail,
            )
        )

    @app.get("/health")
    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", response_model=ReadinessResponse)
    def readyz() -> ReadinessResponse:
        try:
            counts = storage.count_summary()
            allowed, _ = circuit_breaker.is_entry_allowed("__readyz_probe__")
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Service not ready: {exc}",
            ) from exc
        return ReadinessResponse(
            status="ready",
            global_entry_allowed=allowed,
            audit_counts=counts,
        )

    @app.get("/metrics")
    def get_metrics(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer_scheme)],
    ) -> PlainTextResponse:
        if config.metrics_require_auth:
            _authenticate(request, credentials)
        allowed, _ = circuit_breaker.is_entry_allowed("__metrics_probe__")
        metrics.set_gauge(
            "dtc_circuit_breaker_global_tripped",
            0.0 if allowed else 1.0,
            help_text="1 if global kill-switch/circuit breaker is tripped, 0 otherwise.",
        )
        metrics.set_gauge(
            "dtc_registered_strategies",
            float(len(strategies)),
            help_text="Number of validated strategy profiles registered in control plane.",
        )
        for kind, count in storage.count_summary().items():
            metrics.set_gauge(
                "dtc_audit_records_total",
                float(count),
                labels={"kind": kind},
                help_text="Total immutable audit records stored by category.",
            )
        return PlainTextResponse(
            content=metrics.render_prometheus_text(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.get("/v1/status", response_model=StatusResponse)
    def get_status(
        _principal: Annotated[ApiPrincipal, Depends(require_viewer)],
    ) -> StatusResponse:
        allowed, reason = circuit_breaker.is_entry_allowed("__global_probe__")
        return StatusResponse(
            service="dandelion-trade-core",
            global_entry_allowed=allowed,
            global_block_reason=reason,
            registered_strategies=len(strategies),
            audit_counts=storage.count_summary(),
            checked_at=time_source(),
        )

    @app.post(
        "/v1/credentials",
        response_model=CredentialMetadataResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def register_credential(
        payload: StoreCredentialRequest,
        principal: Annotated[ApiPrincipal, Depends(require_operator)],
    ) -> CredentialMetadataResponse:
        try:
            record = vault.store_credential(
                account_id=payload.account_id,
                exchange_id=payload.exchange_id,
                api_key=payload.api_key.get_secret_value(),
                api_secret=payload.api_secret.get_secret_value(),
                passphrase=(
                    None if payload.passphrase is None else payload.passphrase.get_secret_value()
                ),
                permissions=payload.permissions,
                actor=principal.principal_id,
            )
        except (
            ForbiddenPermissionError,
            InsufficientPermissionError,
            IPWhitelistError,
            PolicyStaleError,
        ) as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return _to_metadata_response(record)

    @app.get(
        "/v1/accounts/{account_id}/credentials/{exchange_id}",
        response_model=CredentialMetadataResponse,
    )
    def get_credential_metadata(
        account_id: str,
        exchange_id: str,
        _principal: Annotated[ApiPrincipal, Depends(require_viewer)],
    ) -> CredentialMetadataResponse:
        try:
            record = vault.get_record(account_id, exchange_id)
        except CredentialNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        return _to_metadata_response(record)

    @app.post(
        "/v1/accounts/{account_id}/credentials/{exchange_id}/rotate",
        response_model=CredentialMetadataResponse,
    )
    def rotate_credential(
        account_id: str,
        exchange_id: str,
        principal: Annotated[ApiPrincipal, Depends(require_operator)],
    ) -> CredentialMetadataResponse:
        try:
            record = vault.rotate_credential(
                account_id,
                exchange_id,
                actor=principal.principal_id,
            )
        except CredentialNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except CredentialRevokedError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return _to_metadata_response(record)

    @app.post(
        "/v1/accounts/{account_id}/credentials/{exchange_id}/revoke",
        response_model=CredentialMetadataResponse,
    )
    def revoke_credential(
        account_id: str,
        exchange_id: str,
        body: KillSwitchRequest,
        principal: Annotated[ApiPrincipal, Depends(require_operator)],
    ) -> CredentialMetadataResponse:
        try:
            record = vault.revoke_credential(
                account_id,
                exchange_id,
                actor=principal.principal_id,
                reason=body.reason,
            )
        except CredentialNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        return _to_metadata_response(record)

    @app.get("/v1/strategies", response_model=list[StrategySummaryResponse])
    def list_strategies(
        _principal: Annotated[ApiPrincipal, Depends(require_viewer)],
    ) -> list[StrategySummaryResponse]:
        return [
            StrategySummaryResponse(
                profile_id=p.profile_id,
                name=p.name,
                regime=p.regime.value,
                direction=p.direction,
                activation_threshold=p.activation_threshold,
                rule_count=len(p.rules),
            )
            for p in sorted(strategies.values(), key=lambda item: item.profile_id)
        ]

    @app.put("/v1/strategies/{profile_id}", response_model=StrategySummaryResponse)
    def register_strategy(
        profile_id: str,
        profile: StrategyProfile,
        _principal: Annotated[ApiPrincipal, Depends(require_operator)],
    ) -> StrategySummaryResponse:
        if profile.profile_id != profile_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="URL profile_id does not match request body profile_id.",
            )
        strategies[profile_id] = profile
        return StrategySummaryResponse(
            profile_id=profile.profile_id,
            name=profile.name,
            regime=profile.regime.value,
            direction=profile.direction,
            activation_threshold=profile.activation_threshold,
            rule_count=len(profile.rules),
        )

    @app.post("/v1/kill-switch/global")
    def trigger_global_kill_switch(
        body: KillSwitchRequest,
        principal: Annotated[ApiPrincipal, Depends(require_emergency)],
    ) -> dict[str, str]:
        circuit_breaker.trip_global(f"{body.reason} (by {principal.principal_id})")
        _record_control_audit(
            actor=principal.principal_id,
            account_id="*",
            exchange_id="*",
            action=AuditAction.REVOKE,
            success=True,
            detail=f"GLOBAL_KILL_SWITCH: {body.reason}",
        )
        return {"scope": "GLOBAL", "status": "TRIPPED"}

    @app.post("/v1/kill-switch/accounts/{account_id}")
    def trigger_account_kill_switch(
        account_id: str,
        body: KillSwitchRequest,
        principal: Annotated[ApiPrincipal, Depends(require_emergency)],
    ) -> dict[str, str]:
        circuit_breaker.trip_account(account_id, f"{body.reason} (by {principal.principal_id})")
        _record_control_audit(
            actor=principal.principal_id,
            account_id=account_id,
            exchange_id="*",
            action=AuditAction.REVOKE,
            success=True,
            detail=f"ACCOUNT_KILL_SWITCH: {body.reason}",
        )
        return {"scope": account_id, "status": "TRIPPED"}

    @app.post("/v1/kill-switch/global/reset")
    def reset_global_kill_switch(
        body: KillSwitchResetRequest,
        principal: Annotated[ApiPrincipal, Depends(require_operator)],
    ) -> dict[str, str]:
        if body.confirmation != _RESET_CONFIRMATION_PHRASE:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"confirmation must equal '{_RESET_CONFIRMATION_PHRASE}'.",
            )
        circuit_breaker.reset_global()
        _record_control_audit(
            actor=principal.principal_id,
            account_id="*",
            exchange_id="*",
            action=AuditAction.ROTATE,
            success=True,
            detail=f"GLOBAL_KILL_SWITCH_RESET: {body.reason}",
        )
        return {"scope": "GLOBAL", "status": "RESET"}

    @app.post("/v1/kill-switch/accounts/{account_id}/reset")
    def reset_account_kill_switch(
        account_id: str,
        body: KillSwitchResetRequest,
        principal: Annotated[ApiPrincipal, Depends(require_operator)],
    ) -> dict[str, str]:
        if body.confirmation != _RESET_CONFIRMATION_PHRASE:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"confirmation must equal '{_RESET_CONFIRMATION_PHRASE}'.",
            )
        circuit_breaker.reset_account(account_id)
        _record_control_audit(
            actor=principal.principal_id,
            account_id=account_id,
            exchange_id="*",
            action=AuditAction.ROTATE,
            success=True,
            detail=f"ACCOUNT_KILL_SWITCH_RESET: {body.reason}",
        )
        return {"scope": account_id, "status": "RESET"}

    @app.get("/v1/audit/executions", response_model=list[ExecutionTelemetry])
    def list_execution_audit(
        _principal: Annotated[ApiPrincipal, Depends(require_viewer)],
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> list[ExecutionTelemetry]:
        return list(storage.list_execution_telemetry(limit=limit))

    @app.get("/v1/audit/security", response_model=list[VaultAuditEvent])
    def list_security_audit(
        _principal: Annotated[ApiPrincipal, Depends(require_viewer)],
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> list[VaultAuditEvent]:
        return list(storage.list_security_events(limit=limit))

    return app

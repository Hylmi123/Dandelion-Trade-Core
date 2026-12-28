import base64
import binascii
import hashlib
import logging
import secrets
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from enum import Enum
from typing import Protocol
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

ClockFn = Callable[[], datetime]

DEK_BYTES = 32
KEK_BYTES = 32
NONCE_BYTES = 12
SCHEMA_VERSION = 1


class VaultError(Exception):
    """Base exception for zero-trust credential vault errors."""


class ForbiddenPermissionError(VaultError):
    """Raised when an API key grants withdraw or internal transfer permissions."""


class InsufficientPermissionError(VaultError):
    """Raised when an API key lacks required read or futures trade permissions."""


class IPWhitelistError(VaultError):
    """Raised when exchange-side IP whitelisting is missing, invalid, wildcard, or mismatched."""


class PolicyStaleError(VaultError):
    """Raised when API key permission verification timestamp is older than allowed."""


class KeyProviderError(VaultError):
    """Raised when KEK provider configuration or key lookup fails."""


class DecryptionError(VaultError):
    """Raised when ciphertext/DEK authentication fails (tampering, AAD mismatch, wrong key)."""


class CredentialNotFoundError(VaultError):
    """Raised when no credential record exists for the requested account/exchange."""


class CredentialRevokedError(VaultError):
    """Raised when attempting to decrypt or rotate a revoked credential."""


class AuditAction(str, Enum):
    """Immutable audit event types emitted by CredentialVault."""

    STORE = "STORE"
    DECRYPT = "DECRYPT"
    ROTATE = "ROTATE"
    REVOKE = "REVOKE"
    POLICY_REJECTED = "POLICY_REJECTED"
    DECRYPT_FAILED = "DECRYPT_FAILED"


def utc_now() -> datetime:
    return datetime.now(tz=UTC)


def ensure_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be a timezone-aware UTC datetime, got {value!r}.")
    return value.astimezone(UTC)


def b64encode_bytes(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64decode_bytes(encoded: str, label: str) -> bytes:
    try:
        return base64.b64decode(encoded.encode("ascii"), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise DecryptionError(f"Malformed base64 field '{label}'.") from exc


def build_aad(
    *,
    account_id: str,
    exchange_id: str,
    key_version: str,
    schema_version: int = SCHEMA_VERSION,
) -> bytes:
    return f"dtc-vault-v{schema_version}|{account_id}|{exchange_id}|{key_version}".encode()


def compute_api_key_fingerprint(api_key: str) -> str:
    """Return non-reversible 12-char SHA-256 fingerprint safe for logs and UI display."""
    return hashlib.sha256(f"dtc-fp:{api_key}".encode()).hexdigest()[:12]


def redact_secrets(text: str, known_secrets: Sequence[str]) -> str:
    """Scrub any non-empty known secret substrings from arbitrary log or error text."""
    scrubbed = text
    for secret in known_secrets:
        if secret and len(secret) >= 4:
            scrubbed = scrubbed.replace(secret, "[REDACTED]")
    return scrubbed


class SecretScrubbingFilter(logging.Filter):
    """Logging filter that strips registered secret values from log messages and args."""

    def __init__(self, secrets_to_scrub: Sequence[str] = ()) -> None:
        super().__init__()
        self._secrets: set[str] = {s for s in secrets_to_scrub if s and len(s) >= 4}

    def register_secret(self, secret: str) -> None:
        if secret and len(secret) >= 4:
            self._secrets.add(secret)

    def clear_secrets(self) -> None:
        self._secrets.clear()

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        record.msg = redact_secrets(record.getMessage(), tuple(self._secrets))
        record.args = ()
        return True


class WrappedKeyResult(BaseModel):
    """Output returned by a KeyEncryptionProvider when wrapping a per-account DEK."""

    model_config = ConfigDict(frozen=True)

    wrapped_dek: bytes
    key_version: str = Field(..., min_length=1)


class KeyEncryptionProvider(Protocol):
    """KMS / HashiCorp Vault compatible KEK wrapping interface."""

    @property
    def active_key_version(self) -> str: ...

    @property
    def is_external_kms(self) -> bool: ...

    def wrap_key(self, plaintext_dek: bytes, *, aad: bytes) -> WrappedKeyResult: ...

    def unwrap_key(self, wrapped_dek: bytes, *, key_version: str, aad: bytes) -> bytes: ...


class LocalEnvKeyProvider:
    """In-memory AES-256-GCM key-wrapping provider strictly intended for dev/test environments."""

    def __init__(self, keyring: Mapping[str, bytes], *, active_key_version: str) -> None:
        if not keyring:
            raise KeyProviderError("Keyring must contain at least one 32-byte KEK.")
        if active_key_version not in keyring:
            raise KeyProviderError(
                f"active_key_version '{active_key_version}' not found in keyring."
            )
        validated: dict[str, bytes] = {}
        for version, key_bytes in keyring.items():
            if not version.strip():
                raise KeyProviderError("KEK version identifier must not be empty.")
            if len(key_bytes) != KEK_BYTES:
                raise KeyProviderError(
                    f"KEK version '{version}' must be exactly {KEK_BYTES} bytes "
                    f"(256 bits), got {len(key_bytes)} bytes."
                )
            validated[version] = key_bytes
        self._keyring = validated
        self._active_version = active_key_version

    @classmethod
    def from_base64_keyring(
        cls,
        keyring_b64: Mapping[str, str],
        *,
        active_key_version: str,
    ) -> "LocalEnvKeyProvider":
        decoded: dict[str, bytes] = {}
        for version, b64_key in keyring_b64.items():
            try:
                decoded[version] = base64.b64decode(b64_key.encode("ascii"), validate=True)
            except (binascii.Error, ValueError) as exc:
                raise KeyProviderError(f"Invalid base64 KEK for version '{version}'.") from exc
        return cls(decoded, active_key_version=active_key_version)

    @property
    def active_key_version(self) -> str:
        return self._active_version

    @property
    def is_external_kms(self) -> bool:
        return False

    def wrap_key(self, plaintext_dek: bytes, *, aad: bytes) -> WrappedKeyResult:
        if len(plaintext_dek) != DEK_BYTES:
            raise KeyProviderError(f"DEK must be exactly {DEK_BYTES} bytes.")
        kek = self._keyring[self._active_version]
        nonce = secrets.token_bytes(NONCE_BYTES)
        encrypted = AESGCM(kek).encrypt(nonce, plaintext_dek, aad)
        return WrappedKeyResult(wrapped_dek=nonce + encrypted, key_version=self._active_version)

    def unwrap_key(self, wrapped_dek: bytes, *, key_version: str, aad: bytes) -> bytes:
        kek = self._keyring.get(key_version)
        if kek is None:
            raise DecryptionError(f"KEK version '{key_version}' is unavailable in provider.")
        if len(wrapped_dek) <= NONCE_BYTES:
            raise DecryptionError("Wrapped DEK payload is truncated or corrupted.")
        try:
            return AESGCM(kek).decrypt(
                wrapped_dek[:NONCE_BYTES],
                wrapped_dek[NONCE_BYTES:],
                aad,
            )
        except InvalidTag as exc:
            raise DecryptionError(
                "DEK authentication failed (wrong KEK, tampered data, or AAD mismatch)."
            ) from exc


class ExchangeApiPermissionSnapshot(BaseModel):
    """Verified exchange-side API key scope and IP restriction snapshot."""

    model_config = ConfigDict(frozen=True)

    exchange_id: str = Field(..., min_length=2)
    can_read: bool
    can_trade_futures: bool
    can_withdraw: bool
    can_internal_transfer: bool = Field(default=False)
    ip_restricted: bool
    whitelisted_ips: tuple[str, ...] = ()
    verified_at: datetime

    @field_validator("verified_at")
    @classmethod
    def _validate_utc(cls, value: datetime) -> datetime:
        return ensure_utc(value, "verified_at")


class DecryptedCredentials(BaseModel):
    """Short-lived in-memory credential bundle using SecretStr to block accidental leakage."""

    model_config = ConfigDict(frozen=True)

    account_id: str = Field(..., min_length=2)
    exchange_id: str = Field(..., min_length=2)
    api_key: SecretStr
    api_secret: SecretStr
    passphrase: SecretStr | None = None


class EncryptedCredentialRecord(BaseModel):
    """Database-safe envelope-encrypted credential record (zero plaintext secrets)."""

    model_config = ConfigDict(frozen=True)

    account_id: str = Field(..., min_length=2)
    exchange_id: str = Field(..., min_length=2)
    schema_version: int = Field(default=SCHEMA_VERSION, ge=1)
    key_version: str = Field(..., min_length=1)
    wrapped_dek_b64: str = Field(..., min_length=1)
    payload_nonce_b64: str = Field(..., min_length=1)
    ciphertext_b64: str = Field(..., min_length=1)
    api_key_fingerprint: str = Field(..., min_length=12, max_length=12)
    whitelisted_ips: tuple[str, ...] = Field(..., min_length=1)
    permissions_verified_at: datetime
    created_at: datetime
    rotated_at: datetime | None = None
    revoked: bool = Field(default=False)

    @field_validator("permissions_verified_at", "created_at")
    @classmethod
    def _validate_required_utc(cls, value: datetime) -> datetime:
        return ensure_utc(value, "timestamp")

    @field_validator("rotated_at")
    @classmethod
    def _validate_optional_utc(cls, value: datetime | None) -> datetime | None:
        return None if value is None else ensure_utc(value, "rotated_at")


class VaultAuditEvent(BaseModel):
    """Immutable secret-free audit event for every vault access or policy rejection."""

    model_config = ConfigDict(frozen=True)

    event_id: UUID = Field(default_factory=uuid4)
    timestamp: datetime
    action: AuditAction
    account_id: str
    exchange_id: str
    actor: str
    key_version: str | None = None
    api_key_fingerprint: str | None = None
    success: bool
    detail: str = ""


class VaultAuditSinkProtocol(Protocol):
    """Append-only sink interface for security audit events."""

    def record(self, event: VaultAuditEvent) -> None: ...


class InMemoryAuditSink:
    """Append-only in-memory audit sink for dev/tests."""

    def __init__(self) -> None:
        self._events: list[VaultAuditEvent] = []

    def record(self, event: VaultAuditEvent) -> None:
        self._events.append(event)

    def get_events(self) -> tuple[VaultAuditEvent, ...]:
        return tuple(self._events)


class VaultConfig(BaseModel):
    """Policy and key-provider guardrails for CredentialVault."""

    model_config = ConfigDict(frozen=True)

    allow_local_key_provider: bool = Field(default=True)
    required_egress_ips: frozenset[str] = Field(default_factory=frozenset)
    max_verification_age_seconds: int = Field(default=3_600, gt=0)
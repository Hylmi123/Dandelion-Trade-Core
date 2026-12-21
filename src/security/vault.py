from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import logging
import secrets
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import Enum
from typing import Protocol
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

ClockFn = Callable[[], datetime]

_DEK_BYTES = 32
_KEK_BYTES = 32
_NONCE_BYTES = 12
_SCHEMA_VERSION = 1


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


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _ensure_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be a timezone-aware UTC datetime, got {value!r}.")
    return value.astimezone(UTC)


def _b64encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _b64decode(encoded: str, label: str) -> bytes:
    try:
        return base64.b64decode(encoded.encode("ascii"), validate=True)
    except Exception as exc:
        raise DecryptionError(f"Malformed base64 field '{label}'.") from exc


def _build_aad(
    *,
    account_id: str,
    exchange_id: str,
    key_version: str,
    schema_version: int = _SCHEMA_VERSION,
) -> bytes:
    return f"dtc-vault-v{schema_version}|{account_id}|{exchange_id}|{key_version}".encode()


def compute_api_key_fingerprint(api_key: str) -> str:
    """Return non-reversible 12-char SHA-256 fingerprint safe for logs and UI display."""
    digest = hashlib.sha256(f"dtc-fp:{api_key}".encode()).hexdigest()
    return digest[:12]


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
        secrets_list = tuple(self._secrets)
        rendered = redact_secrets(record.getMessage(), secrets_list)
        record.msg = rendered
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

    def __init__(
        self,
        keyring: Mapping[str, bytes],
        *,
        active_key_version: str,
    ) -> None:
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
            if len(key_bytes) != _KEK_BYTES:
                raise KeyProviderError(
                    f"KEK version '{version}' must be exactly {_KEK_BYTES} bytes "
                    f"(256 bits), got {len(key_bytes)} bytes."
                )
            validated[version] = key_bytes

        self._keyring: dict[str, bytes] = validated
        self._active_version: str = active_key_version

    @classmethod
    def from_base64_keyring(
        cls,
        keyring_b64: Mapping[str, str],
        *,
        active_key_version: str,
    ) -> LocalEnvKeyProvider:
        decoded: dict[str, bytes] = {}
        for version, b64_key in keyring_b64.items():
            try:
                decoded[version] = base64.b64decode(b64_key.encode("ascii"), validate=True)
            except Exception as exc:
                raise KeyProviderError(f"Invalid base64 KEK for version '{version}'.") from exc
        return cls(decoded, active_key_version=active_key_version)

    @property
    def active_key_version(self) -> str:
        return self._active_version

    @property
    def is_external_kms(self) -> bool:
        return False

    def wrap_key(self, plaintext_dek: bytes, *, aad: bytes) -> WrappedKeyResult:
        if len(plaintext_dek) != _DEK_BYTES:
            raise KeyProviderError(f"DEK must be exactly {_DEK_BYTES} bytes.")
        kek = self._keyring[self._active_version]
        nonce = secrets.token_bytes(_NONCE_BYTES)
        encrypted = AESGCM(kek).encrypt(nonce, plaintext_dek, aad)
        return WrappedKeyResult(
            wrapped_dek=nonce + encrypted,
            key_version=self._active_version,
        )

    def unwrap_key(self, wrapped_dek: bytes, *, key_version: str, aad: bytes) -> bytes:
        kek = self._keyring.get(key_version)
        if kek is None:
            raise DecryptionError(f"KEK version '{key_version}' is unavailable in provider.")
        if len(wrapped_dek) <= _NONCE_BYTES:
            raise DecryptionError("Wrapped DEK payload is truncated or corrupted.")
        nonce = wrapped_dek[:_NONCE_BYTES]
        ciphertext = wrapped_dek[_NONCE_BYTES:]
        try:
            return AESGCM(kek).decrypt(nonce, ciphertext, aad)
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
        return _ensure_utc(value, "verified_at")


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
    schema_version: int = Field(default=_SCHEMA_VERSION, ge=1)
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
        return _ensure_utc(value, "timestamp")

    @field_validator("rotated_at")
    @classmethod
    def _validate_optional_utc(cls, value: datetime | None) -> datetime | None:
        return None if value is None else _ensure_utc(value, "rotated_at")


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
    """Append-only sink interface for security audit events (TimescaleDB/PostgreSQL in 3B)."""

    def record(self, event: VaultAuditEvent) -> None: ...


class InMemoryAuditSink:
    """Thread-safe-style append-only in-memory audit sink for dev/tests."""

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


def _parse_ip_or_network(
    raw_entry: str,
) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    cleaned = raw_entry.strip()
    if not cleaned:
        raise IPWhitelistError("Empty IP address entry in whitelist.")
    try:
        network = ipaddress.ip_network(cleaned, strict=False)
    except ValueError as exc:
        raise IPWhitelistError(f"Invalid IP or CIDR entry in whitelist: {raw_entry!r}.") from exc

    if network.prefixlen == 0:
        raise IPWhitelistError(
            f"Wildcard IP whitelist '{raw_entry}' (0.0.0.0/0 or ::/0) is strictly prohibited."
        )
    return network


def validate_api_key_policy(
    snapshot: ExchangeApiPermissionSnapshot,
    *,
    required_egress_ips: frozenset[str] = frozenset(),
    max_verification_age_seconds: int = 3_600,
    now_utc: datetime | None = None,
) -> tuple[str, ...]:
    """Enforce zero-withdraw, no-transfer, futures-trade scope, and static IP whitelisting."""
    utc_now = _ensure_utc(now_utc or _utc_now(), "now_utc")
    age_seconds = (utc_now - snapshot.verified_at).total_seconds()
    if age_seconds > max_verification_age_seconds:
        raise PolicyStaleError(
            f"API permission verification is stale ({int(age_seconds)}s > "
            f"{max_verification_age_seconds}s) for exchange '{snapshot.exchange_id}'."
        )
    if age_seconds < -60:
        raise PolicyStaleError(
            f"API permission verification timestamp is in the future for '{snapshot.exchange_id}'."
        )

    if snapshot.can_withdraw:
        raise ForbiddenPermissionError(
            f"API key for '{snapshot.exchange_id}' rejected: withdrawal permission is ENABLED."
        )
    if snapshot.can_internal_transfer:
        raise ForbiddenPermissionError(
            f"API key for '{snapshot.exchange_id}' rejected: "
            "internal transfer permission is ENABLED."
        )
    if not snapshot.can_read:
        raise InsufficientPermissionError(
            f"API key for '{snapshot.exchange_id}' rejected: read permission is required."
        )
    if not snapshot.can_trade_futures:
        raise InsufficientPermissionError(
            f"API key for '{snapshot.exchange_id}' rejected: futures trade permission is required."
        )

    if not snapshot.ip_restricted or not snapshot.whitelisted_ips:
        raise IPWhitelistError(
            f"API key for '{snapshot.exchange_id}' rejected: "
            "exchange-side IP whitelisting is mandatory."
        )

    parsed_networks = [_parse_ip_or_network(entry) for entry in snapshot.whitelisted_ips]
    normalized_entries = tuple(sorted({str(net) for net in parsed_networks}))

    for egress_raw in sorted(required_egress_ips):
        try:
            egress_ip = ipaddress.ip_address(egress_raw.strip())
        except ValueError as exc:
            raise IPWhitelistError(f"Invalid required egress IP: {egress_raw!r}.") from exc
        if not any(egress_ip in net for net in parsed_networks):
            raise IPWhitelistError(
                f"Execution server egress IP '{egress_ip}' is NOT covered by exchange whitelist "
                f"for '{snapshot.exchange_id}'."
            )

    return normalized_entries


class CredentialVault:
    """Zero-trust multi-account credential vault using AES-256-GCM envelope encryption."""

    def __init__(
        self,
        key_provider: KeyEncryptionProvider,
        *,
        config: VaultConfig | None = None,
        audit_sink: VaultAuditSinkProtocol | None = None,
        clock: ClockFn | None = None,
    ) -> None:
        self._config: VaultConfig = config or VaultConfig()
        if not self._config.allow_local_key_provider and not key_provider.is_external_kms:
            raise KeyProviderError(
                "LocalEnvKeyProvider is disabled by VaultConfig (allow_local_key_provider=False); "
                "configure an external KMS/Vault provider for production."
            )
        self._kms: KeyEncryptionProvider = key_provider
        self._audit: VaultAuditSinkProtocol = audit_sink or InMemoryAuditSink()
        self._clock: ClockFn = clock or _utc_now
        self._records: dict[tuple[str, str], EncryptedCredentialRecord] = {}

    @property
    def audit_sink(self) -> VaultAuditSinkProtocol:
        return self._audit

    def _emit_audit(
        self,
        *,
        action: AuditAction,
        account_id: str,
        exchange_id: str,
        actor: str,
        success: bool,
        key_version: str | None = None,
        api_key_fingerprint: str | None = None,
        detail: str = "",
    ) -> None:
        self._audit.record(
            VaultAuditEvent(
                timestamp=_ensure_utc(self._clock(), "clock()"),
                action=action,
                account_id=account_id,
                exchange_id=exchange_id,
                actor=actor,
                key_version=key_version,
                api_key_fingerprint=api_key_fingerprint,
                success=success,
                detail=detail,
            )
        )

    def _encrypt_bundle(
        self,
        *,
        account_id: str,
        exchange_id: str,
        api_key: str,
        api_secret: str,
        passphrase: str | None,
    ) -> tuple[str, str, str, str]:
        if not api_key.strip() or not api_secret.strip():
            raise ValueError("api_key and api_secret must not be empty.")

        dek = secrets.token_bytes(_DEK_BYTES)
        nonce = secrets.token_bytes(_NONCE_BYTES)
        key_version = self._kms.active_key_version
        aad = _build_aad(
            account_id=account_id,
            exchange_id=exchange_id,
            key_version=key_version,
        )
        payload = json.dumps(
            {
                "api_key": api_key,
                "api_secret": api_secret,
                "passphrase": passphrase,
            },
            separators=(",", ":"),
        ).encode("utf-8")

        ciphertext = AESGCM(dek).encrypt(nonce, payload, aad)
        wrapped = self._kms.wrap_key(dek, aad=aad)
        if wrapped.key_version != key_version:
            raise KeyProviderError(
                f"KMS returned mismatched key_version '{wrapped.key_version}' != '{key_version}'."
            )
        return (
            wrapped.key_version,
            _b64encode(wrapped.wrapped_dek),
            _b64encode(nonce),
            _b64encode(ciphertext),
        )

    def _decrypt_record(self, record: EncryptedCredentialRecord) -> DecryptedCredentials:
        aad = _build_aad(
            account_id=record.account_id,
            exchange_id=record.exchange_id,
            key_version=record.key_version,
            schema_version=record.schema_version,
        )
        wrapped_dek = _b64decode(record.wrapped_dek_b64, "wrapped_dek_b64")
        nonce = _b64decode(record.payload_nonce_b64, "payload_nonce_b64")
        ciphertext = _b64decode(record.ciphertext_b64, "ciphertext_b64")

        dek = self._kms.unwrap_key(wrapped_dek, key_version=record.key_version, aad=aad)
        if len(dek) != _DEK_BYTES:
            raise DecryptionError("Unwrapped DEK has invalid length.")
        if len(nonce) != _NONCE_BYTES:
            raise DecryptionError("Payload nonce has invalid length.")

        try:
            plaintext = AESGCM(dek).decrypt(nonce, ciphertext, aad)
        except InvalidTag as exc:
            raise DecryptionError(
                "Credential ciphertext authentication failed (possible tampering or swap attack)."
            ) from exc

        try:
            parsed = json.loads(plaintext.decode("utf-8"))
        except Exception as exc:
            raise DecryptionError("Decrypted credential payload is invalid JSON.") from exc

        if not isinstance(parsed, dict):
            raise DecryptionError("Decrypted credential payload must be a JSON object.")
        api_key = parsed.get("api_key")
        api_secret = parsed.get("api_secret")
        passphrase = parsed.get("passphrase")
        if not isinstance(api_key, str) or not isinstance(api_secret, str):
            raise DecryptionError("Decrypted payload missing string api_key/api_secret.")
        if passphrase is not None and not isinstance(passphrase, str):
            raise DecryptionError("Decrypted payload has non-string passphrase.")

        return DecryptedCredentials(
            account_id=record.account_id,
            exchange_id=record.exchange_id,
            api_key=SecretStr(api_key),
            api_secret=SecretStr(api_secret),
            passphrase=None if passphrase is None else SecretStr(passphrase),
        )

    def store_credential(
        self,
        *,
        account_id: str,
        exchange_id: str,
        api_key: str,
        api_secret: str,
        permissions: ExchangeApiPermissionSnapshot,
        passphrase: str | None = None,
        actor: str = "system",
    ) -> EncryptedCredentialRecord:
        norm_account = account_id.strip()
        norm_exchange = exchange_id.strip().lower()
        if permissions.exchange_id.strip().lower() != norm_exchange:
            raise ValueError(
                f"Permission snapshot exchange '{permissions.exchange_id}' "
                f"does not match '{norm_exchange}'."
            )

        now = _ensure_utc(self._clock(), "clock()")
        fingerprint = compute_api_key_fingerprint(api_key)

        try:
            normalized_ips = validate_api_key_policy(
                permissions,
                required_egress_ips=self._config.required_egress_ips,
                max_verification_age_seconds=self._config.max_verification_age_seconds,
                now_utc=now,
            )
        except VaultError as exc:
            self._emit_audit(
                action=AuditAction.POLICY_REJECTED,
                account_id=norm_account,
                exchange_id=norm_exchange,
                actor=actor,
                success=False,
                api_key_fingerprint=fingerprint,
                detail=str(exc),
            )
            raise

        key_version, wrapped_dek_b64, nonce_b64, ciphertext_b64 = self._encrypt_bundle(
            account_id=norm_account,
            exchange_id=norm_exchange,
            api_key=api_key,
            api_secret=api_secret,
            passphrase=passphrase,
        )
        record = EncryptedCredentialRecord(
            account_id=norm_account,
            exchange_id=norm_exchange,
            schema_version=_SCHEMA_VERSION,
            key_version=key_version,
            wrapped_dek_b64=wrapped_dek_b64,
            payload_nonce_b64=nonce_b64,
            ciphertext_b64=ciphertext_b64,
            api_key_fingerprint=fingerprint,
            whitelisted_ips=normalized_ips,
            permissions_verified_at=permissions.verified_at,
            created_at=now,
            rotated_at=None,
            revoked=False,
        )
        self._records[(norm_account, norm_exchange)] = record
        self._emit_audit(
            action=AuditAction.STORE,
            account_id=norm_account,
            exchange_id=norm_exchange,
            actor=actor,
            key_version=key_version,
            api_key_fingerprint=fingerprint,
            success=True,
            detail="Stored envelope-encrypted API credential.",
        )
        return record

    def get_record(self, account_id: str, exchange_id: str) -> EncryptedCredentialRecord:
        key = (account_id.strip(), exchange_id.strip().lower())
        record = self._records.get(key)
        if record is None:
            raise CredentialNotFoundError(
                f"No credential found for account='{key[0]}', exchange='{key[1]}'."
            )
        return record

    def load_external_record(self, record: EncryptedCredentialRecord) -> None:
        """Register an encrypted record fetched from persistent storage (Modul 3B)."""
        self._records[(record.account_id, record.exchange_id.lower())] = record

    @contextmanager
    def scoped_decrypt(
        self,
        account_id: str,
        exchange_id: str,
        *,
        actor: str = "execution_engine",
    ) -> Generator[DecryptedCredentials, None, None]:
        """Decrypt credentials for a short-lived context and emit an immutable audit log."""
        record = self.get_record(account_id, exchange_id)
        if record.revoked:
            self._emit_audit(
                action=AuditAction.DECRYPT_FAILED,
                account_id=record.account_id,
                exchange_id=record.exchange_id,
                actor=actor,
                key_version=record.key_version,
                api_key_fingerprint=record.api_key_fingerprint,
                success=False,
                detail="Attempted decryption of revoked credential.",
            )
            raise CredentialRevokedError(
                f"Credential for account='{record.account_id}', "
                f"exchange='{record.exchange_id}' is revoked."
            )

        try:
            creds = self._decrypt_record(record)
        except DecryptionError as exc:
            self._emit_audit(
                action=AuditAction.DECRYPT_FAILED,
                account_id=record.account_id,
                exchange_id=record.exchange_id,
                actor=actor,
                key_version=record.key_version,
                api_key_fingerprint=record.api_key_fingerprint,
                success=False,
                detail=str(exc),
            )
            raise

        self._emit_audit(
            action=AuditAction.DECRYPT,
            account_id=record.account_id,
            exchange_id=record.exchange_id,
            actor=actor,
            key_version=record.key_version,
            api_key_fingerprint=record.api_key_fingerprint,
            success=True,
            detail="Scoped credential decryption granted.",
        )
        try:
            yield creds
        finally:
            del creds

    def rotate_credential(
        self,
        account_id: str,
        exchange_id: str,
        *,
        actor: str = "key_rotator",
    ) -> EncryptedCredentialRecord:
        """Re-encrypt credential under a fresh DEK, fresh nonce, and active KEK version."""
        record = self.get_record(account_id, exchange_id)
        if record.revoked:
            raise CredentialRevokedError(
                f"Cannot rotate revoked credential for '{record.account_id}'."
            )

        old_version = record.key_version
        creds = self._decrypt_record(record)
        new_version, wrapped_dek_b64, nonce_b64, ciphertext_b64 = self._encrypt_bundle(
            account_id=record.account_id,
            exchange_id=record.exchange_id,
            api_key=creds.api_key.get_secret_value(),
            api_secret=creds.api_secret.get_secret_value(),
            passphrase=None if creds.passphrase is None else creds.passphrase.get_secret_value(),
        )
        now = _ensure_utc(self._clock(), "clock()")
        rotated = record.model_copy(
            update={
                "key_version": new_version,
                "wrapped_dek_b64": wrapped_dek_b64,
                "payload_nonce_b64": nonce_b64,
                "ciphertext_b64": ciphertext_b64,
                "rotated_at": now,
            }
        )
        self._records[(rotated.account_id, rotated.exchange_id)] = rotated
        self._emit_audit(
            action=AuditAction.ROTATE,
            account_id=rotated.account_id,
            exchange_id=rotated.exchange_id,
            actor=actor,
            key_version=new_version,
            api_key_fingerprint=rotated.api_key_fingerprint,
            success=True,
            detail=f"Rotated credential from KEK '{old_version}' to '{new_version}'.",
        )
        return rotated

    def revoke_credential(
        self,
        account_id: str,
        exchange_id: str,
        *,
        actor: str = "operator",
        reason: str = "Manual revocation",
    ) -> EncryptedCredentialRecord:
        record = self.get_record(account_id, exchange_id)
        revoked = record.model_copy(update={"revoked": True})
        self._records[(revoked.account_id, revoked.exchange_id)] = revoked
        self._emit_audit(
            action=AuditAction.REVOKE,
            account_id=revoked.account_id,
            exchange_id=revoked.exchange_id,
            actor=actor,
            key_version=revoked.key_version,
            api_key_fingerprint=revoked.api_key_fingerprint,
            success=True,
            detail=reason,
        )
        return revoked
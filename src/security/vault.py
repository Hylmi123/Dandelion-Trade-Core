import json
import secrets
from collections.abc import Generator
from contextlib import contextmanager

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr

from src.security.vault_models import (
    DEK_BYTES,
    NONCE_BYTES,
    SCHEMA_VERSION,
    AuditAction,
    ClockFn,
    CredentialNotFoundError,
    CredentialRevokedError,
    DecryptedCredentials,
    DecryptionError,
    EncryptedCredentialRecord,
    ExchangeApiPermissionSnapshot,
    ForbiddenPermissionError,
    InMemoryAuditSink,
    InsufficientPermissionError,
    IPWhitelistError,
    KeyEncryptionProvider,
    KeyProviderError,
    LocalEnvKeyProvider,
    PolicyStaleError,
    SecretScrubbingFilter,
    VaultAuditEvent,
    VaultAuditSinkProtocol,
    VaultConfig,
    VaultError,
    WrappedKeyResult,
    b64decode_bytes,
    b64encode_bytes,
    build_aad,
    compute_api_key_fingerprint,
    ensure_utc,
    redact_secrets,
    utc_now,
)
from src.security.vault_policies import validate_api_key_policy

__all__ = [
    "AuditAction",
    "ClockFn",
    "CredentialNotFoundError",
    "CredentialRevokedError",
    "CredentialVault",
    "DecryptedCredentials",
    "DecryptionError",
    "EncryptedCredentialRecord",
    "ExchangeApiPermissionSnapshot",
    "ForbiddenPermissionError",
    "IPWhitelistError",
    "InMemoryAuditSink",
    "InsufficientPermissionError",
    "KeyEncryptionProvider",
    "KeyProviderError",
    "LocalEnvKeyProvider",
    "PolicyStaleError",
    "SecretScrubbingFilter",
    "VaultAuditEvent",
    "VaultAuditSinkProtocol",
    "VaultConfig",
    "VaultError",
    "WrappedKeyResult",
    "compute_api_key_fingerprint",
    "redact_secrets",
    "validate_api_key_policy",
]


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
        self._clock: ClockFn = clock or utc_now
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
                timestamp=ensure_utc(self._clock(), "clock()"),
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

        dek = secrets.token_bytes(DEK_BYTES)
        nonce = secrets.token_bytes(NONCE_BYTES)
        key_version = self._kms.active_key_version
        aad = build_aad(
            account_id=account_id,
            exchange_id=exchange_id,
            key_version=key_version,
        )
        payload = json.dumps(
            {"api_key": api_key, "api_secret": api_secret, "passphrase": passphrase},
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
            b64encode_bytes(wrapped.wrapped_dek),
            b64encode_bytes(nonce),
            b64encode_bytes(ciphertext),
        )

    def _decrypt_record(self, record: EncryptedCredentialRecord) -> DecryptedCredentials:
        aad = build_aad(
            account_id=record.account_id,
            exchange_id=record.exchange_id,
            key_version=record.key_version,
            schema_version=record.schema_version,
        )
        wrapped_dek = b64decode_bytes(record.wrapped_dek_b64, "wrapped_dek_b64")
        nonce = b64decode_bytes(record.payload_nonce_b64, "payload_nonce_b64")
        ciphertext = b64decode_bytes(record.ciphertext_b64, "ciphertext_b64")

        dek = self._kms.unwrap_key(wrapped_dek, key_version=record.key_version, aad=aad)
        if len(dek) != DEK_BYTES:
            raise DecryptionError("Unwrapped DEK has invalid length.")
        if len(nonce) != NONCE_BYTES:
            raise DecryptionError("Payload nonce has invalid length.")

        try:
            plaintext = AESGCM(dek).decrypt(nonce, ciphertext, aad)
        except InvalidTag as exc:
            raise DecryptionError(
                "Credential ciphertext authentication failed (possible tampering or swap attack)."
            ) from exc

        try:
            parsed = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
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

        now = ensure_utc(self._clock(), "clock()")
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
            schema_version=SCHEMA_VERSION,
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
        """Register an encrypted record fetched from persistent storage."""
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
        rotated = record.model_copy(
            update={
                "key_version": new_version,
                "wrapped_dek_b64": wrapped_dek_b64,
                "payload_nonce_b64": nonce_b64,
                "ciphertext_b64": ciphertext_b64,
                "rotated_at": ensure_utc(self._clock(), "clock()"),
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
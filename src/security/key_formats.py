import base64
import json
import secrets
from datetime import UTC, datetime

from cryptography.exceptions import InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from pydantic import BaseModel, ConfigDict, Field

from src.adapters.venue_drivers import AuthScheme, get_venue_capability
from src.security.vault import DecryptionError, KeyProviderError, WrappedKeyResult

_KEK_BYTES = 32
_DEK_BYTES = 32
_NONCE_BYTES = 12
_SALT_BYTES = 16


def _ensure_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be a timezone-aware UTC datetime, got {value!r}.")
    return value.astimezone(UTC)


def _derive_kek_scrypt(
    passphrase: str,
    salt: bytes,
    *,
    scrypt_n: int,
    scrypt_r: int,
    scrypt_p: int,
) -> bytes:
    kdf = Scrypt(
        salt=salt,
        length=_KEK_BYTES,
        n=scrypt_n,
        r=scrypt_r,
        p=scrypt_p,
    )
    return kdf.derive(passphrase.encode("utf-8"))


class PassphraseDerivedKeyConfig(BaseModel):
    """Serializable salt/KDF parameters for laptop passphrase-derived KEK (no passphrase)."""

    model_config = ConfigDict(frozen=True)

    key_version: str = Field(..., min_length=1)
    salt_b64: str = Field(..., min_length=1)
    scrypt_n: int = Field(default=32_768, ge=1_024)
    scrypt_r: int = Field(default=8, ge=1)
    scrypt_p: int = Field(default=1, ge=1)


class PassphraseDerivedKeyProvider:
    """In-memory KEK provider derived from a user master passphrase via Scrypt + AES-256-GCM."""

    def __init__(
        self,
        *,
        active_key_version: str,
        active_kek: bytes,
        keks_by_version: dict[str, bytes] | None = None,
        config_snapshot: PassphraseDerivedKeyConfig | None = None,
    ) -> None:
        if len(active_kek) != _KEK_BYTES:
            raise KeyProviderError(f"Derived KEK must be {_KEK_BYTES} bytes.")
        mapping = dict(keks_by_version or {})
        mapping[active_key_version] = active_kek
        self._active_version = active_key_version
        self._keks = mapping
        self._config_snapshot = config_snapshot

    @classmethod
    def create_new(
        cls,
        passphrase: str,
        *,
        key_version: str = "pass-v1",
        scrypt_n: int = 32_768,
        scrypt_r: int = 8,
        scrypt_p: int = 1,
    ) -> "PassphraseDerivedKeyProvider":
        if len(passphrase) < 8:
            raise KeyProviderError("Master passphrase must be at least 8 characters long.")
        if scrypt_n < 1_024 or (scrypt_n & (scrypt_n - 1)) != 0:
            raise KeyProviderError("scrypt_n must be a power of 2 >= 1024.")
        salt = secrets.token_bytes(_SALT_BYTES)
        kek = _derive_kek_scrypt(
            passphrase,
            salt,
            scrypt_n=scrypt_n,
            scrypt_r=scrypt_r,
            scrypt_p=scrypt_p,
        )
        cfg = PassphraseDerivedKeyConfig(
            key_version=key_version,
            salt_b64=base64.b64encode(salt).decode("ascii"),
            scrypt_n=scrypt_n,
            scrypt_r=scrypt_r,
            scrypt_p=scrypt_p,
        )
        return cls(active_key_version=key_version, active_kek=kek, config_snapshot=cfg)

    @classmethod
    def unlock_from_config(
        cls,
        passphrase: str,
        config: PassphraseDerivedKeyConfig,
    ) -> "PassphraseDerivedKeyProvider":
        try:
            salt = base64.b64decode(config.salt_b64.encode("ascii"), validate=True)
        except ValueError as exc:
            raise KeyProviderError("Malformed base64 salt in KDF config.") from exc
        if len(salt) < _SALT_BYTES:
            raise KeyProviderError("KDF salt length is too short.")
        kek = _derive_kek_scrypt(
            passphrase,
            salt,
            scrypt_n=config.scrypt_n,
            scrypt_r=config.scrypt_r,
            scrypt_p=config.scrypt_p,
        )
        return cls(
            active_key_version=config.key_version,
            active_kek=kek,
            config_snapshot=config,
        )

    @property
    def config_snapshot(self) -> PassphraseDerivedKeyConfig | None:
        return self._config_snapshot

    @property
    def active_key_version(self) -> str:
        return self._active_version

    @property
    def is_external_kms(self) -> bool:
        return False

    def wrap_key(self, plaintext_dek: bytes, *, aad: bytes) -> WrappedKeyResult:
        if len(plaintext_dek) != _DEK_BYTES:
            raise KeyProviderError(f"DEK must be exactly {_DEK_BYTES} bytes.")
        kek = self._keks[self._active_version]
        nonce = secrets.token_bytes(_NONCE_BYTES)
        encrypted = AESGCM(kek).encrypt(nonce, plaintext_dek, aad)
        return WrappedKeyResult(
            wrapped_dek=nonce + encrypted,
            key_version=self._active_version,
        )

    def unwrap_key(self, wrapped_dek: bytes, *, key_version: str, aad: bytes) -> bytes:
        kek = self._keks.get(key_version)
        if kek is None:
            raise DecryptionError(f"KEK version '{key_version}' is unavailable.")
        if len(wrapped_dek) <= _NONCE_BYTES:
            raise DecryptionError("Wrapped DEK payload is truncated or corrupted.")
        nonce = wrapped_dek[:_NONCE_BYTES]
        ciphertext = wrapped_dek[_NONCE_BYTES:]
        try:
            return AESGCM(kek).decrypt(nonce, ciphertext, aad)
        except InvalidTag as exc:
            raise DecryptionError(
                "DEK decryption failed (wrong master passphrase, tampered data, or AAD mismatch)."
            ) from exc


class KeyFormatValidationResult(BaseModel):
    """Secret-free result of validating exchange API secret/key format."""

    model_config = ConfigDict(frozen=True)

    valid: bool
    auth_scheme: AuthScheme
    key_bits: int | None = None
    detail: str


def validate_exchange_api_secret_format(
    auth_scheme: AuthScheme,
    raw_secret: str,
) -> KeyFormatValidationResult:
    """Validate HMAC, Ed25519 PEM, RSA>=2048 PEM, or Coinbase CDP JWT bundle without logging."""
    cleaned = raw_secret.strip()
    if not cleaned:
        return KeyFormatValidationResult(
            valid=False,
            auth_scheme=auth_scheme,
            detail="API secret / private key must not be empty.",
        )

    if auth_scheme == AuthScheme.HMAC_SHA256:
        if any(ch.isspace() for ch in cleaned):
            return KeyFormatValidationResult(
                valid=False,
                auth_scheme=auth_scheme,
                detail="HMAC secret must not contain whitespace or newlines.",
            )
        if len(cleaned) < 16:
            return KeyFormatValidationResult(
                valid=False,
                auth_scheme=auth_scheme,
                detail="HMAC secret appears too short (minimum 16 characters).",
            )
        return KeyFormatValidationResult(
            valid=True,
            auth_scheme=auth_scheme,
            detail="Valid HMAC-SHA256 secret format.",
        )

    if auth_scheme == AuthScheme.CDP_JWT:
        try:
            parsed = json.loads(cleaned)
        except (json.JSONDecodeError, ValueError):
            return KeyFormatValidationResult(
                valid=False,
                auth_scheme=auth_scheme,
                detail="Coinbase CDP key must be a valid JSON object containing name & privateKey.",
            )
        if not isinstance(parsed, dict):
            return KeyFormatValidationResult(
                valid=False,
                auth_scheme=auth_scheme,
                detail="Coinbase CDP key payload must be a JSON object.",
            )
        name_val = parsed.get("name")
        pem_val = parsed.get("privateKey")
        if not isinstance(name_val, str) or not name_val.strip() or not isinstance(pem_val, str):
            return KeyFormatValidationResult(
                valid=False,
                auth_scheme=auth_scheme,
                detail="Coinbase CDP JSON must include non-empty 'name' and 'privateKey' strings.",
            )
        try:
            key_obj = serialization.load_pem_private_key(pem_val.encode("utf-8"), password=None)
        except (ValueError, TypeError, UnsupportedAlgorithm):
            return KeyFormatValidationResult(
                valid=False,
                auth_scheme=auth_scheme,
                detail="Coinbase CDP 'privateKey' is not a valid unencrypted PEM private key.",
            )
        if isinstance(key_obj, (EllipticCurvePrivateKey, Ed25519PrivateKey)):
            bits = key_obj.key_size if isinstance(key_obj, EllipticCurvePrivateKey) else 256
            return KeyFormatValidationResult(
                valid=True,
                auth_scheme=auth_scheme,
                key_bits=bits,
                detail="Valid Coinbase CDP JWT private key bundle.",
            )
        return KeyFormatValidationResult(
            valid=False,
            auth_scheme=auth_scheme,
            detail="Coinbase CDP privateKey must be EC (ES256) or Ed25519.",
        )

    # ED25519 or RSA PEM private key
    try:
        loaded = serialization.load_pem_private_key(cleaned.encode("utf-8"), password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        return KeyFormatValidationResult(
            valid=False,
            auth_scheme=auth_scheme,
            detail=f"Invalid unencrypted PEM private key for {auth_scheme.value}.",
        )

    if auth_scheme == AuthScheme.ED25519:
        if not isinstance(loaded, Ed25519PrivateKey):
            return KeyFormatValidationResult(
                valid=False,
                auth_scheme=auth_scheme,
                detail="Loaded PEM key is not an Ed25519 private key.",
            )
        return KeyFormatValidationResult(
            valid=True,
            auth_scheme=auth_scheme,
            key_bits=256,
            detail="Valid Ed25519 PEM private key.",
        )

    if not isinstance(loaded, RSAPrivateKey):
        return KeyFormatValidationResult(
            valid=False,
            auth_scheme=auth_scheme,
            detail="Loaded PEM key is not an RSA private key.",
        )
    if loaded.key_size < 2048:
        return KeyFormatValidationResult(
            valid=False,
            auth_scheme=auth_scheme,
            key_bits=loaded.key_size,
            detail=f"RSA key size ({loaded.key_size} bits) is too weak; require >= 2048 bits.",
        )
    return KeyFormatValidationResult(
        valid=True,
        auth_scheme=auth_scheme,
        key_bits=loaded.key_size,
        detail=f"Valid RSA-{loaded.key_size} PEM private key.",
    )


class ApiKeyExpiryStatus(BaseModel):
    """Proactive warning for exchange auto-expiry rules (OKX 14d, Bybit 90d)."""

    model_config = ConfigDict(frozen=True)

    exchange_id: str
    expiry_days_limit: int | None
    days_remaining: int | None
    is_warning: bool
    is_expired: bool
    recommendation: str


def evaluate_api_key_expiry_warning(
    exchange_id: str,
    *,
    last_activity_utc: datetime,
    now_utc: datetime | None = None,
    warn_before_days: int = 5,
) -> ApiKeyExpiryStatus:
    """Warn laptop users before exchange auto-expiry removes/deactivates their API key."""
    utc_now = _ensure_utc(now_utc or datetime.now(tz=UTC), "now_utc")
    last_utc = _ensure_utc(last_activity_utc, "last_activity_utc")
    profile = get_venue_capability(exchange_id)
    limit_days = profile.key_expiry_days_without_ip

    if limit_days is None:
        return ApiKeyExpiryStatus(
            exchange_id=profile.exchange_id,
            expiry_days_limit=None,
            days_remaining=None,
            is_warning=False,
            is_expired=False,
            recommendation="Bursa ini tidak memberlakukan auto-expiry berbasis inaktivitas.",
        )

    elapsed_days = max(0, int((utc_now - last_utc).total_seconds() // 86_400))
    remaining = limit_days - elapsed_days
    is_expired = remaining <= 0
    is_warning = not is_expired and remaining <= warn_before_days

    if is_expired:
        rec = (
            f"API key {profile.display_name} mungkin sudah kedaluwarsa/dihapus "
            f"(lewat batas {limit_days} hari tanpa IP whitelist). Buat ulang dan aktifkan IP."
        )
    elif is_warning:
        rec = (
            f"Sisa ~{remaining} hari sebelum batas {limit_days} hari {profile.display_name}. "
            "Aktifkan IP Whitelist atau periksa key Anda."
        )
    else:
        rec = f"Masa aktif aman (~{remaining} hari tersisa)."

    return ApiKeyExpiryStatus(
        exchange_id=profile.exchange_id,
        expiry_days_limit=limit_days,
        days_remaining=remaining,
        is_warning=is_warning,
        is_expired=is_expired,
        recommendation=rec,
    )
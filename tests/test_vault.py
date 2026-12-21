from __future__ import annotations

import logging
import secrets
from datetime import UTC, datetime, timedelta

import pytest

from src.security import (
    AuditAction,
    CredentialRevokedError,
    CredentialVault,
    DecryptionError,
    ExchangeApiPermissionSnapshot,
    ForbiddenPermissionError,
    InMemoryAuditSink,
    InsufficientPermissionError,
    IPWhitelistError,
    KeyProviderError,
    LocalEnvKeyProvider,
    PolicyStaleError,
    SecretScrubbingFilter,
    VaultConfig,
    redact_secrets,
)

_NOW = datetime(2026, 12, 21, 16, 45, 0, tzinfo=UTC)


def _valid_perms(
    *,
    exchange_id: str = "binanceusdm",
    verified_at: datetime = _NOW,
    can_read: bool = True,
    can_trade_futures: bool = True,
    can_withdraw: bool = False,
    can_internal_transfer: bool = False,
    ip_restricted: bool = True,
    whitelisted_ips: tuple[str, ...] = ("203.0.113.10/32",),
) -> ExchangeApiPermissionSnapshot:
    return ExchangeApiPermissionSnapshot(
        exchange_id=exchange_id,
        can_read=can_read,
        can_trade_futures=can_trade_futures,
        can_withdraw=can_withdraw,
        can_internal_transfer=can_internal_transfer,
        ip_restricted=ip_restricted,
        whitelisted_ips=whitelisted_ips,
        verified_at=verified_at,
    )


def test_store_scoped_decrypt_and_zero_plaintext_in_record_or_audit() -> None:
    sink = InMemoryAuditSink()
    kms = LocalEnvKeyProvider({"kek-v1": secrets.token_bytes(32)}, active_key_version="kek-v1")
    vault = CredentialVault(
        kms,
        config=VaultConfig(required_egress_ips=frozenset({"203.0.113.10"})),
        audit_sink=sink,
        clock=lambda: _NOW,
    )

    api_key = "BINANCE_REAL_API_KEY_123456"
    api_secret = "SUPER_SECRET_HEX_VALUE_ABCDEF"

    record = vault.store_credential(
        account_id="acc_alpha",
        exchange_id="binanceusdm",
        api_key=api_key,
        api_secret=api_secret,
        permissions=_valid_perms(),
        actor="onboarding",
    )

    # Record never exposes plaintext key or secret
    serialized = record.model_dump_json()
    assert api_key not in serialized
    assert api_secret not in serialized
    assert record.key_version == "kek-v1"
    assert len(record.api_key_fingerprint) == 12

    with vault.scoped_decrypt("acc_alpha", "binanceusdm", actor="executor") as creds:
        assert api_key not in repr(creds)
        assert api_secret not in repr(creds)
        assert creds.api_key.get_secret_value() == api_key
        assert creds.api_secret.get_secret_value() == api_secret

    events = sink.get_events()
    assert [e.action for e in events] == [AuditAction.STORE, AuditAction.DECRYPT]
    for event in events:
        event_json = event.model_dump_json()
        assert api_key not in event_json
        assert api_secret not in event_json


def test_aad_blocks_ciphertext_swap_attack_between_accounts() -> None:
    kms = LocalEnvKeyProvider({"kek-v1": secrets.token_bytes(32)}, active_key_version="kek-v1")
    vault = CredentialVault(kms, clock=lambda: _NOW)

    alice_record = vault.store_credential(
        account_id="alice",
        exchange_id="binanceusdm",
        api_key="ALICE_KEY_999999",
        api_secret="ALICE_SECRET_999999",
        permissions=_valid_perms(),
    )

    # Attacker copies Alice's encrypted envelope into Bob's account slot
    swapped = alice_record.model_copy(update={"account_id": "bob"})
    vault.load_external_record(swapped)

    with pytest.raises(DecryptionError), vault.scoped_decrypt("bob", "binanceusdm"):
        pass


def test_kek_version_rotation_and_revocation() -> None:
    k1 = secrets.token_bytes(32)
    k2 = secrets.token_bytes(32)
    kms_v1 = LocalEnvKeyProvider({"kek-v1": k1}, active_key_version="kek-v1")
    sink = InMemoryAuditSink()
    vault_v1 = CredentialVault(kms_v1, audit_sink=sink, clock=lambda: _NOW)

    orig = vault_v1.store_credential(
        account_id="acc_1",
        exchange_id="okx",
        api_key="OKX_KEY_11111",
        api_secret="OKX_SECRET_11111",
        passphrase="OKX_PASS_11111",
        permissions=_valid_perms(exchange_id="okx"),
    )
    assert orig.key_version == "kek-v1"

    # Rotate using keyring containing both v1 (to unwrap) and v2 (active)
    kms_v2 = LocalEnvKeyProvider({"kek-v1": k1, "kek-v2": k2}, active_key_version="kek-v2")
    vault_v2 = CredentialVault(kms_v2, audit_sink=sink, clock=lambda: _NOW)
    vault_v2.load_external_record(orig)

    rotated = vault_v2.rotate_credential("acc_1", "okx")
    assert rotated.key_version == "kek-v2"
    assert rotated.wrapped_dek_b64 != orig.wrapped_dek_b64
    assert rotated.payload_nonce_b64 != orig.payload_nonce_b64
    assert rotated.rotated_at == _NOW

    # Can decrypt cleanly using only v2 after rotation completes
    kms_v2_only = LocalEnvKeyProvider({"kek-v2": k2}, active_key_version="kek-v2")
    vault_v2_only = CredentialVault(kms_v2_only, clock=lambda: _NOW)
    vault_v2_only.load_external_record(rotated)
    with vault_v2_only.scoped_decrypt("acc_1", "okx") as creds:
        assert creds.passphrase is not None
        assert creds.passphrase.get_secret_value() == "OKX_PASS_11111"

    # Revoke blocks future decryption and rotation
    vault_v2.revoke_credential("acc_1", "okx", reason="suspected leak")
    with pytest.raises(CredentialRevokedError), vault_v2.scoped_decrypt("acc_1", "okx"):
        pass
    with pytest.raises(CredentialRevokedError):
        vault_v2.rotate_credential("acc_1", "okx")


def test_policy_rejections_emit_audit_events() -> None:
    sink = InMemoryAuditSink()
    kms = LocalEnvKeyProvider({"kek-v1": secrets.token_bytes(32)}, active_key_version="kek-v1")
    vault = CredentialVault(
        kms,
        config=VaultConfig(required_egress_ips=frozenset({"203.0.113.10"})),
        audit_sink=sink,
        clock=lambda: _NOW,
    )

    with pytest.raises(ForbiddenPermissionError):
        vault.store_credential(
            account_id="a1",
            exchange_id="binanceusdm",
            api_key="KEY_WITHDRAW",
            api_secret="SECRET_1234",
            permissions=_valid_perms(can_withdraw=True),
        )
    with pytest.raises(ForbiddenPermissionError):
        vault.store_credential(
            account_id="a2",
            exchange_id="binanceusdm",
            api_key="KEY_TRANSFER",
            api_secret="SECRET_1234",
            permissions=_valid_perms(can_internal_transfer=True),
        )
    with pytest.raises(InsufficientPermissionError):
        vault.store_credential(
            account_id="a3",
            exchange_id="binanceusdm",
            api_key="KEY_NO_FUTURES",
            api_secret="SECRET_1234",
            permissions=_valid_perms(can_trade_futures=False),
        )
    with pytest.raises(IPWhitelistError, match="mandatory"):
        vault.store_credential(
            account_id="a4",
            exchange_id="binanceusdm",
            api_key="KEY_NO_IP",
            api_secret="SECRET_1234",
            permissions=_valid_perms(ip_restricted=False, whitelisted_ips=()),
        )
    with pytest.raises(IPWhitelistError, match="Wildcard"):
        vault.store_credential(
            account_id="a5",
            exchange_id="binanceusdm",
            api_key="KEY_WILDCARD",
            api_secret="SECRET_1234",
            permissions=_valid_perms(whitelisted_ips=("0.0.0.0/0",)),
        )
    with pytest.raises(IPWhitelistError, match="NOT covered"):
        vault.store_credential(
            account_id="a6",
            exchange_id="binanceusdm",
            api_key="KEY_WRONG_IP",
            api_secret="SECRET_1234",
            permissions=_valid_perms(whitelisted_ips=("198.51.100.5/32",)),
        )
    with pytest.raises(PolicyStaleError):
        vault.store_credential(
            account_id="a7",
            exchange_id="binanceusdm",
            api_key="KEY_STALE",
            api_secret="SECRET_1234",
            permissions=_valid_perms(verified_at=_NOW - timedelta(hours=2)),
        )

    assert all(e.action == AuditAction.POLICY_REJECTED for e in sink.get_events())
    assert len(sink.get_events()) == 7


def test_production_mode_blocks_local_key_provider_and_scrubs_logs() -> None:
    kms = LocalEnvKeyProvider({"kek-v1": secrets.token_bytes(32)}, active_key_version="kek-v1")
    with pytest.raises(KeyProviderError, match="disabled"):
        CredentialVault(kms, config=VaultConfig(allow_local_key_provider=False))

    secret = "MY_TOP_SECRET_API_TOKEN_987"
    assert secret not in redact_secrets(f"Failed auth header={secret}", [secret])

    filt = SecretScrubbingFilter([secret])
    rec = logging.LogRecord("test", logging.ERROR, __file__, 1, "Auth err %s", (secret,), None)
    assert filt.filter(rec) is True
    assert secret not in rec.getMessage()
    assert "[REDACTED]" in rec.getMessage()
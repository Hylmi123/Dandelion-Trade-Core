import json
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

from src.adapters.venue_drivers import AuthScheme
from src.security import (
    CredentialVault,
    DecryptionError,
    ExchangeApiPermissionSnapshot,
    KeyProviderError,
    PassphraseDerivedKeyProvider,
    evaluate_api_key_expiry_warning,
    validate_exchange_api_secret_format,
)

_NOW = datetime(2026, 12, 24, 17, 0, 0, tzinfo=UTC)


def test_passphrase_derived_provider_integrates_with_vault_and_rejects_wrong_pass() -> None:
    provider = PassphraseDerivedKeyProvider.create_new(
        "strong-laptop-passphrase-123",
        key_version="pass-v1",
        scrypt_n=1_024,
    )
    assert provider.config_snapshot is not None
    assert provider.is_external_kms is False

    vault = CredentialVault(provider, clock=lambda: _NOW)
    record = vault.store_credential(
        account_id="laptop_acc",
        exchange_id="binanceusdm",
        api_key="BINANCE_KEY_LAPTOP_1234",
        api_secret="BINANCE_SEC_LAPTOP_5678",
        permissions=ExchangeApiPermissionSnapshot(
            exchange_id="binanceusdm",
            can_read=True,
            can_trade_futures=True,
            can_withdraw=False,
            ip_restricted=True,
            whitelisted_ips=("203.0.113.10/32",),
            verified_at=_NOW,
        ),
    )

    # Re-unlock from saved salt config with the RIGHT passphrase
    unlocked = PassphraseDerivedKeyProvider.unlock_from_config(
        "strong-laptop-passphrase-123",
        provider.config_snapshot,
    )
    vault_reopen = CredentialVault(unlocked, clock=lambda: _NOW)
    vault_reopen.load_external_record(record)
    with vault_reopen.scoped_decrypt("laptop_acc", "binanceusdm") as creds:
        assert creds.api_secret.get_secret_value() == "BINANCE_SEC_LAPTOP_5678"

    # WRONG passphrase fails authentication cleanly
    wrong = PassphraseDerivedKeyProvider.unlock_from_config(
        "wrong-passphrase-000",
        provider.config_snapshot,
    )
    vault_wrong = CredentialVault(wrong, clock=lambda: _NOW)
    vault_wrong.load_external_record(record)
    with (
        pytest.raises(DecryptionError),
        vault_wrong.scoped_decrypt("laptop_acc", "binanceusdm"),
    ):
        pass

    with pytest.raises(KeyProviderError, match="8 characters"):
        PassphraseDerivedKeyProvider.create_new("short")


def test_validate_exchange_api_secret_formats() -> None:
    assert validate_exchange_api_secret_format(AuthScheme.HMAC_SHA256, "a" * 32).valid is True
    assert validate_exchange_api_secret_format(AuthScheme.HMAC_SHA256, "has space" * 4).valid is False
    assert validate_exchange_api_secret_format(AuthScheme.HMAC_SHA256, "too-short").valid is False

    ed_pem = (
        ed25519.Ed25519PrivateKey.generate()
        .private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        .decode("utf-8")
    )
    assert validate_exchange_api_secret_format(AuthScheme.ED25519, ed_pem).valid is True
    assert validate_exchange_api_secret_format(AuthScheme.RSA, ed_pem).valid is False

    rsa_pem = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        .decode("utf-8")
    )
    rsa_res = validate_exchange_api_secret_format(AuthScheme.RSA, rsa_pem)
    assert rsa_res.valid is True
    assert rsa_res.key_bits == 2048

    ec_pem = (
        ec.generate_private_key(ec.SECP256R1())
        .private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        .decode("utf-8")
    )
    cdp_json = json.dumps(
        {
            "name": "organizations/test/apiKeys/demo",
            "privateKey": ec_pem,
        }
    )
    assert validate_exchange_api_secret_format(AuthScheme.CDP_JWT, cdp_json).valid is True
    assert validate_exchange_api_secret_format(AuthScheme.CDP_JWT, "not-json").valid is False


def test_api_key_expiry_warnings_for_okx_bybit_and_binance() -> None:
    binance_status = evaluate_api_key_expiry_warning(
        "binanceusdm",
        last_activity_utc=_NOW - timedelta(days=30),
        now_utc=_NOW,
    )
    assert binance_status.expiry_days_limit is None
    assert binance_status.is_warning is False

    okx_warn = evaluate_api_key_expiry_warning(
        "okx",
        last_activity_utc=_NOW - timedelta(days=11),
        now_utc=_NOW,
        warn_before_days=5,
    )
    assert okx_warn.days_remaining == 3
    assert okx_warn.is_warning is True
    assert okx_warn.is_expired is False

    okx_exp = evaluate_api_key_expiry_warning(
        "okx",
        last_activity_utc=_NOW - timedelta(days=15),
        now_utc=_NOW,
    )
    assert okx_exp.is_expired is True

    bybit_ok = evaluate_api_key_expiry_warning(
        "bybit",
        last_activity_utc=_NOW - timedelta(days=10),
        now_utc=_NOW,
    )
    assert bybit_ok.days_remaining == 80
    assert bybit_ok.is_warning is False
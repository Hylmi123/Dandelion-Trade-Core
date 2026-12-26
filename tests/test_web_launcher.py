import socket
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.runtime.single_instance import InstanceAlreadyRunningError
from src.security import ExchangeApiPermissionSnapshot
from src.web import (
    LocalWebLaunchConfig,
    build_launch_url,
    build_local_runtime_bundle,
    find_available_port,
)

_NOW = datetime(2026, 12, 24, 19, 10, 0, tzinfo=UTC)


def test_find_available_port_skips_busy_port() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        busy_port = int(busy.getsockname()[1])
        picked = find_available_port(busy_port, max_scan=10)
        assert picked > busy_port


def test_local_runtime_bundle_lock_passphrase_reload_and_url(tmp_path: Path) -> None:
    cfg = LocalWebLaunchConfig(
        data_dir=tmp_path,
        preferred_port=18_765,
        open_browser=False,
        scrypt_n=1_024,
    )
    passphrase = "my-laptop-vault-pass-2026"

    bundle_1 = build_local_runtime_bundle(
        cfg,
        master_passphrase=passphrase,
        public_ip_provider=lambda: "203.0.113.10",
    )
    try:
        # Second concurrent instance blocked by OS single-instance lock
        with pytest.raises(InstanceAlreadyRunningError):
            build_local_runtime_bundle(cfg, master_passphrase=passphrase)

        # Store a credential in Vault + SQLite
        rec = bundle_1.vault.store_credential(
            account_id="acc_lap",
            exchange_id="binanceusdm",
            api_key="LAPTOP_KEY_123456",
            api_secret="LAPTOP_SEC_123456",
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
        bundle_1.storage.save_encrypted_credential(rec)

        url = build_launch_url(bundle_1.port, bundle_1.guard.session_token, lang="id")
        assert url.startswith(f"http://127.0.0.1:{bundle_1.port}/?token=")

        client = TestClient(bundle_1.app, base_url=f"http://127.0.0.1:{bundle_1.port}")
        res = client.get(f"/?token={bundle_1.guard.session_token}&lang=id")
        assert res.status_code == 200
        assert "acc_lap" in res.text
        assert "LAPTOP_SEC_123456" not in res.text
    finally:
        bundle_1.close()

    # Re-opening with the same passphrase reloads KDF salt & decrypts persisted credential
    bundle_2 = build_local_runtime_bundle(
        cfg,
        master_passphrase=passphrase,
        public_ip_provider=lambda: "203.0.113.10",
    )
    try:
        with bundle_2.vault.scoped_decrypt("acc_lap", "binanceusdm") as creds:
            assert creds.api_key.get_secret_value() == "LAPTOP_KEY_123456"
    finally:
        bundle_2.close()
import argparse
import getpass
import os
import secrets
import sys
import threading
import urllib.request
import webbrowser
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from urllib.error import URLError

import uvicorn
from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field

from src.execution.circuit_breaker import CircuitBreaker
from src.runtime.single_instance import SingleInstanceLock, is_localhost_port_free
from src.security.key_formats import PassphraseDerivedKeyConfig, PassphraseDerivedKeyProvider
from src.security.vault import CredentialVault, KeyEncryptionProvider, LocalEnvKeyProvider
from src.security.vault_models import KeyProviderError
from src.storage.repositories import StorageAuditSinkAdapter
from src.storage.sqlite_store import SQLiteAuditStorage
from src.version import APP_VERSION
from src.web.local_app import (
    LocalDashboardState,
    LocalWebConfig,
    WebMode,
    create_local_web_app,
)
from src.web.session_security import LocalSessionGuard

ClockFn = Callable[[], datetime]
_DEFAULT_DATA_DIR = Path.home() / ".dandelion"
_KDF_STATE_KEY = "vault:kdf_config"
_MIN_PASSPHRASE_LENGTH = 8


class LocalWebLaunchConfig(BaseModel):
    """Startup parameters for launching the laptop-local Web UI."""

    model_config = ConfigDict(frozen=True)

    data_dir: Path = Field(default=_DEFAULT_DATA_DIR)
    host: str = Field(default="127.0.0.1")
    preferred_port: int = Field(default=8765, ge=1024, le=65535)
    max_port_scan: int = Field(default=20, ge=1, le=100)
    default_lang: str = Field(default="id")
    open_browser: bool = True
    scrypt_n: int = Field(default=32_768, ge=1_024)


class LocalRuntimeBundle:
    """Owns initialized local SQLite store, lock, vault, and FastAPI UI app."""

    def __init__(
        self,
        *,
        app: FastAPI,
        storage: SQLiteAuditStorage,
        lock: SingleInstanceLock,
        guard: LocalSessionGuard,
        vault: CredentialVault,
        port: int,
    ) -> None:
        self.app = app
        self.storage = storage
        self.lock = lock
        self.guard = guard
        self.vault = vault
        self.port = port

    def close(self) -> None:
        try:
            self.storage.close()
        finally:
            self.lock.release()


def find_available_port(preferred_port: int = 8765, *, max_scan: int = 20) -> int:
    """Find the first free loopback port starting at preferred_port."""
    for offset in range(max_scan):
        candidate = preferred_port + offset
        if candidate > 65535:
            break
        if is_localhost_port_free(candidate, host="127.0.0.1"):
            return candidate
    raise OSError(f"No free localhost port found in range [{preferred_port}, +{max_scan}].")


def fetch_public_ipv4(*, timeout_seconds: float = 2.0) -> str:
    """Best-effort lookup of current laptop public IPv4 for exchange whitelist display."""
    req = urllib.request.Request(
        "https://api.ipify.org",
        headers={"User-Agent": f"dandelion-trade-core/{APP_VERSION}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            raw = resp.read(64).decode("ascii", errors="ignore").strip()
            return raw or "127.0.0.1 (cek manual)"
    except (URLError, TimeoutError, OSError, ValueError):
        return "offline (cek koneksi internet)"


def build_launch_url(port: int, session_token: str, *, lang: str = "id") -> str:
    """Build localhost URL pre-authenticated with the startup session token."""
    return f"http://127.0.0.1:{port}/?token={session_token}&lang={lang}"


def init_vault_key_provider(
    storage: SQLiteAuditStorage,
    *,
    master_passphrase: str | None,
    scrypt_n: int = 32_768,
) -> KeyEncryptionProvider:
    """Initialize persistent Scrypt KDF provider when passphrase exists, else ephemeral key."""
    if not master_passphrase:
        return LocalEnvKeyProvider(
            {"ephemeral-v1": secrets.token_bytes(32)},
            active_key_version="ephemeral-v1",
        )

    saved = storage.load_state_json(_KDF_STATE_KEY)
    if saved is not None:
        cfg = PassphraseDerivedKeyConfig.model_validate(saved)
        return PassphraseDerivedKeyProvider.unlock_from_config(master_passphrase, cfg)

    provider = PassphraseDerivedKeyProvider.create_new(
        master_passphrase,
        key_version="pass-v1",
        scrypt_n=scrypt_n,
    )
    if provider.config_snapshot is not None:
        storage.save_state_json(
            _KDF_STATE_KEY,
            provider.config_snapshot.model_dump(mode="json"),
        )
    return provider


def prompt_interactive_passphrase(data_dir: Path) -> str | None:
    """Prompt operator in interactive console so saved Vault keys survive restarts."""
    if not sys.stdin or not sys.stdin.isatty():
        return None
    db_file = data_dir / "dandelion.db"
    has_kdf = False
    if db_file.exists():
        probe = SQLiteAuditStorage(db_file)
        try:
            has_kdf = probe.load_state_json(_KDF_STATE_KEY) is not None
        finally:
            probe.close()

    if has_kdf:
        print(
            "\n[Vault] Database terenkripsi ditemukan.\n"
            "        (Karakter sengaja tidak tampil di layar saat diketik demi keamanan.)"
        )
        entered = getpass.getpass(
            "Master Passphrase (kosongkan hanya untuk sesi baru sementara): "
        ).strip()
        return entered or None

    print(
        "\n[Vault] Buat Master Passphrase agar API Key tersimpan permanen lintas restart.\n"
        f"        Syarat: minimal {_MIN_PASSPHRASE_LENGTH} karakter.\n"
        "        (Karakter sengaja tidak tampil di layar saat diketik demi keamanan.)"
    )
    while True:
        entered = getpass.getpass(
            f"Master Passphrase baru (min {_MIN_PASSPHRASE_LENGTH} karakter, "
            "kosongkan = mode sementara): "
        ).strip()
        if not entered:
            return None
        if len(entered) < _MIN_PASSPHRASE_LENGTH:
            print(
                f"[ERROR] Passphrase minimal {_MIN_PASSPHRASE_LENGTH} karakter "
                f"(saat ini {len(entered)} karakter). Silakan coba lagi."
            )
            continue
        confirm = getpass.getpass("Ulangi Master Passphrase: ").strip()
        if entered != confirm:
            print("[ERROR] Passphrase tidak cocok. Silakan coba lagi.")
            continue
        return entered


def build_local_runtime_bundle(
    config: LocalWebLaunchConfig | None = None,
    *,
    master_passphrase: str | None = None,
    public_ip_provider: object | None = None,
    clock: ClockFn | None = None,
) -> LocalRuntimeBundle:
    """Initialize single-instance lock, SQLite WAL store, Vault, and Local Web UI."""
    cfg = config or LocalWebLaunchConfig()
    if cfg.host != "127.0.0.1":
        raise ValueError("Local Web UI must bind strictly to 127.0.0.1.")

    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    lock = SingleInstanceLock(cfg.data_dir / "dandelion.lock")
    lock.acquire()

    try:
        port = find_available_port(cfg.preferred_port, max_scan=cfg.max_port_scan)
        storage = SQLiteAuditStorage(cfg.data_dir / "dandelion.db")
        key_provider = init_vault_key_provider(
            storage,
            master_passphrase=master_passphrase,
            scrypt_n=cfg.scrypt_n,
        )
    except (OSError, KeyProviderError, ValueError):
        lock.release()
        raise

    sink = StorageAuditSinkAdapter(storage)
    vault = CredentialVault(key_provider, audit_sink=sink, clock=clock)
    loaded_creds = storage.load_encrypted_credentials()
    for rec in loaded_creds:
        vault.load_external_record(rec)

    has_active_keys = any(not r.revoked for r in loaded_creds)
    initial_mode = WebMode.SHADOW if has_active_keys else WebMode.EXPLORE

    breaker = CircuitBreaker(clock=clock)
    guard = LocalSessionGuard()
    ip_fn = public_ip_provider if callable(public_ip_provider) else fetch_public_ipv4
    app = create_local_web_app(
        vault=vault,
        circuit_breaker=breaker,
        storage=storage,
        session_guard=guard,
        config=LocalWebConfig(require_session_auth=True, default_lang=cfg.default_lang),
        dashboard_state=LocalDashboardState(mode=initial_mode),
        public_ip_provider=ip_fn,
        clock=clock,
    )
    return LocalRuntimeBundle(
        app=app,
        storage=storage,
        lock=lock,
        guard=guard,
        vault=vault,
        port=port,
    )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Launch dandelion-trade-core Local Web UI")
    parser.add_argument("--data-dir", type=Path, default=_DEFAULT_DATA_DIR)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--lang", choices=("id", "en"), default="id")
    parser.add_argument("--no-browser", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    passphrase = os.environ.get("DANDELION_MASTER_PASSPHRASE", "").strip() or None
    if passphrase is None:
        passphrase = prompt_interactive_passphrase(args.data_dir)
    cfg = LocalWebLaunchConfig(
        data_dir=args.data_dir,
        preferred_port=args.port,
        default_lang=args.lang,
        open_browser=not args.no_browser,
    )
    bundle = build_local_runtime_bundle(cfg, master_passphrase=passphrase)
    url = build_launch_url(bundle.port, bundle.guard.session_token, lang=cfg.default_lang)
    print(f"Dandelion Local Web UI running at: {url}")

    if cfg.open_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()

    try:
        uvicorn.run(bundle.app, host="127.0.0.1", port=bundle.port, log_level="warning")
    finally:
        bundle.close()


if __name__ == "__main__":
    main()
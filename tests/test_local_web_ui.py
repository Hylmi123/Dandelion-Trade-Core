import secrets
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from src.execution.circuit_breaker import CircuitBreaker
from src.security import CredentialVault, LocalEnvKeyProvider
from src.storage import SQLiteAuditStorage, StorageAuditSinkAdapter
from src.web import (
    LocalDashboardState,
    LocalSessionGuard,
    LocalWebConfig,
    WebMode,
    create_local_web_app,
)

_NOW = datetime(2026, 12, 24, 18, 45, 0, tzinfo=UTC)


def _build_client(
    tmp_path: Path,
) -> tuple[TestClient, LocalSessionGuard, CircuitBreaker, LocalDashboardState, SQLiteAuditStorage]:
    store = SQLiteAuditStorage(tmp_path / "ui_test.db")
    sink = StorageAuditSinkAdapter(store)
    kms = LocalEnvKeyProvider({"kek-v1": secrets.token_bytes(32)}, active_key_version="kek-v1")
    vault = CredentialVault(kms, audit_sink=sink, clock=lambda: _NOW)
    breaker = CircuitBreaker(clock=lambda: _NOW)
    guard = LocalSessionGuard()
    state = LocalDashboardState()
    app = create_local_web_app(
        vault=vault,
        circuit_breaker=breaker,
        storage=store,
        session_guard=guard,
        config=LocalWebConfig(require_session_auth=True),
        dashboard_state=state,
        public_ip_provider=lambda: "203.0.113.10",
    )
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    return client, guard, breaker, state, store


def test_localhost_host_guard_auth_and_safe_close_dashboard(tmp_path: Path) -> None:
    client, guard, breaker, state, store = _build_client(tmp_path)
    try:
        # DNS rebinding attempt rejected with 403
        evil = client.get("/", headers={"Host": "evil.attacker.example"})
        assert evil.status_code == 403

        # Unauthenticated request returns 401 unlock page
        unauth = client.get("/")
        assert unauth.status_code == 401

        # Unlock via valid session token sets HttpOnly cookie
        bad_unlock = client.post("/session/unlock", data={"session_token": "wrong"})
        assert bad_unlock.status_code == 401

        good_unlock = client.post(
            "/session/unlock",
            data={"session_token": guard.session_token},
            follow_redirects=True,
        )
        assert good_unlock.status_code == 200
        assert "AMAN UNTUK TUTUP LAPTOP" in good_unlock.text

        # Active entry orders flip banner to unsafe-to-close warning
        state.active_entry_orders = 2
        dash_unsafe = client.get("/?lang=en")
        assert "DO NOT CLOSE" in dash_unsafe.text

        # Pause & Kill-Switch require valid CSRF token
        bad_csrf = client.post("/actions/pause", data={"csrf_token": "bad"})
        assert bad_csrf.status_code == 403

        client.post("/actions/pause", data={"csrf_token": guard.csrf_token})
        assert state.entries_paused is True

        client.post(
            "/actions/kill-switch",
            data={"csrf_token": guard.csrf_token, "confirmation": "CONFIRM_KILL"},
        )
        assert breaker.is_entry_allowed("acc_1")[0] is False
    finally:
        store.close()


def test_onboarding_wizard_zero_secret_leak_risk_and_explore(tmp_path: Path) -> None:
    client, guard, _, state, store = _build_client(tmp_path)
    try:
        client.post("/session/unlock", data={"session_token": guard.session_token})

        assert client.get("/onboarding").status_code == 200
        assert client.get("/fees").status_code == 200
        assert client.get("/explore").status_code == 200

        # Reject withdraw-enabled key cleanly without storing it
        secret_val = "REAL_BINANCE_SECRET_ABC123456"
        key_val = "REAL_BINANCE_KEY_XYZ987654"
        rejected = client.post(
            "/onboarding/validate",
            data={
                "csrf_token": guard.csrf_token,
                "exchange_id": "binanceusdm",
                "account_id": "my_acc",
                "auth_scheme": "HMAC_SHA256",
                "api_key": key_val,
                "api_secret": secret_val,
                "can_read": "1",
                "can_trade_futures": "1",
                "can_withdraw": "1",
                "ip_restricted": "1",
            },
        )
        assert rejected.status_code == 403
        assert secret_val not in rejected.text

        # Valid key stores encrypted in SQLite, shows only fingerprint, switches to SHADOW
        ok_res = client.post(
            "/onboarding/validate",
            data={
                "csrf_token": guard.csrf_token,
                "exchange_id": "binanceusdm",
                "account_id": "my_acc",
                "auth_scheme": "HMAC_SHA256",
                "api_key": key_val,
                "api_secret": secret_val,
                "can_read": "1",
                "can_trade_futures": "1",
                "ip_restricted": "1",
            },
        )
        assert ok_res.status_code == 200
        assert state.mode == WebMode.SHADOW
        assert key_val not in ok_res.text
        assert secret_val not in ok_res.text
        assert len(store.load_encrypted_credentials()) == 1

        # High leverage > 5x requires confirmation checkbox
        risk_no_confirm = client.post(
            "/risk/preview",
            data={
                "csrf_token": guard.csrf_token,
                "equity_usdt": "100",
                "risk_pct": "0.005",
                "max_leverage": "8",
            },
        )
        assert risk_no_confirm.status_code == 400

        risk_ok = client.post(
            "/risk/preview",
            data={
                "csrf_token": guard.csrf_token,
                "equity_usdt": "250",
                "risk_pct": "0.004",
                "max_leverage": "8",
                "confirm_high_leverage": "1",
            },
        )
        assert risk_ok.status_code == 200
        assert state.equity_usdt == Decimal(250)
        assert "Rp16.000" in risk_ok.text
    finally:
        store.close()
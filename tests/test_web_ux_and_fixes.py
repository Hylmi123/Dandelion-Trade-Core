import secrets
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import src.web.local_app as local_app_mod
from src.execution.allocation_models import StrategySleeve
from src.execution.circuit_breaker import CircuitBreaker
from src.execution.live_models import ExecutionOutcome, ExecutionTelemetry
from src.fees import ExecutionRole
from src.models.schemas import OrderSide
from src.security import CredentialVault, LocalEnvKeyProvider
from src.storage import SQLiteAuditStorage, StorageAuditSinkAdapter
from src.web import (
    LocalDashboardState,
    LocalSessionGuard,
    build_security_headers,
    compute_human_risk_preview,
    create_local_web_app,
)
from src.web.ui_assets import UI_CSS, UI_JS

_NOW = datetime(2026, 12, 29, 12, 0, 0, tzinfo=UTC)


def _client(
    tmp_path: Path,
    *,
    live_ok: bool = True,
) -> tuple[
    TestClient,
    LocalSessionGuard,
    CircuitBreaker,
    LocalDashboardState,
    SQLiteAuditStorage,
]:
    store = SQLiteAuditStorage(tmp_path / "ux.db")
    kms = LocalEnvKeyProvider({"k1": secrets.token_bytes(32)}, active_key_version="k1")
    vault = CredentialVault(kms, audit_sink=StorageAuditSinkAdapter(store), clock=lambda: _NOW)
    breaker = CircuitBreaker(clock=lambda: _NOW)
    guard = LocalSessionGuard()
    state = LocalDashboardState()

    async def _mock_verifier(
        exch: str, key: str, sec: str, passp: str | None
    ) -> tuple[bool, str]:
        if not live_ok or "invalid" in key.lower():
            return False, "Kunci API ditolak oleh server bursa (-2015 Invalid API Key)"
        return True, "Kunci terverifikasi"

    app = create_local_web_app(
        vault=vault,
        circuit_breaker=breaker,
        storage=store,
        session_guard=guard,
        dashboard_state=state,
        public_ip_provider=lambda: "203.0.113.10",
        live_key_verifier=_mock_verifier,
        clock=lambda: _NOW,
    )
    return TestClient(app, base_url="http://127.0.0.1:8765"), guard, breaker, state, store


def test_origin_null_referer_security_headers_and_ajax_actions(tmp_path: Path) -> None:
    headers = build_security_headers(script_nonce="nonce123")
    assert headers["Referrer-Policy"] == "same-origin"
    assert "'nonce-nonce123'" in headers["Content-Security-Policy"]

    guard = LocalSessionGuard()
    assert guard.is_same_origin("null", host_header="127.0.0.1:8765") is True
    assert (
        guard.is_same_origin(
            "null",
            host_header="127.0.0.1:8765",
            referer_header="http://127.0.0.1:8765/onboarding",
        )
        is True
    )
    assert (
        guard.is_same_origin(
            "null",
            host_header="127.0.0.1:8765",
            referer_header="https://evil.example/phish",
        )
        is False
    )
    assert guard.is_same_origin("https://evil.example") is False

    client, s_guard, breaker, state, store = _client(tmp_path)
    try:
        client.post("/session/unlock", data={"session_token": s_guard.session_token})

        # Composite key toggle: binanceusdm:acc_main vs bybit:acc_main
        tog_off = client.post(
            "/actions/accounts/binanceusdm/acc_main/toggle",
            headers={"Origin": "null", "Accept": "application/json"},
            data={"csrf_token": s_guard.csrf_token},
        )
        assert tog_off.status_code == 200
        assert "binanceusdm:acc_main" in state.paused_accounts
        assert "bybit:acc_main" not in state.paused_accounts

        tog_on = client.post(
            "/actions/accounts/binanceusdm/acc_main/toggle",
            headers={"Origin": "null", "Accept": "application/json"},
            data={"csrf_token": s_guard.csrf_token},
        )
        assert tog_on.status_code == 200
        assert "binanceusdm:acc_main" not in state.paused_accounts

        # Kill-switch activation & reset with CONFIRM_RESET
        client.post(
            "/actions/kill-switch",
            headers={"Origin": "null", "Accept": "application/json"},
            data={"csrf_token": s_guard.csrf_token, "confirmation": "CONFIRM_KILL"},
        )
        assert breaker.is_entry_allowed("acc_main")[0] is False

        bad_reset = client.post(
            "/actions/kill-switch/reset",
            headers={"Origin": "null", "Accept": "application/json"},
            data={"csrf_token": s_guard.csrf_token, "confirmation": "wrong"},
        )
        assert bad_reset.status_code == 400

        good_reset = client.post(
            "/actions/kill-switch/reset",
            headers={"Origin": "null", "Accept": "application/json"},
            data={"csrf_token": s_guard.csrf_token, "confirmation": "CONFIRM_RESET"},
        )
        assert good_reset.status_code == 200
        assert breaker.is_entry_allowed("acc_main")[0] is True
    finally:
        store.close()


def test_dashboard_shows_open_trades_history_lang_leverage_25x_and_delete_account(
    tmp_path: Path,
) -> None:
    client, guard, _, state, store = _client(tmp_path)
    try:
        state.open_positions.append(
            ("BTC/USDT:USDT", "LONG", "0.05", "50000.0", "MARK_PRICE 49000.0")
        )
        store.append_execution_telemetry(
            ExecutionTelemetry(
                wave_id="wave-ui-1",
                client_order_id="dtc0123456789abcdef012345678",
                account_id="acc_demo",
                sleeve=StrategySleeve.SWING,
                symbol="BTC/USDT:USDT",
                side=OrderSide.LONG,
                outcome=ExecutionOutcome.FILLED,
                requested_quantity=Decimal("0.05"),
                filled_quantity=Decimal("0.05"),
                fill_ratio=Decimal(1),
                intended_price=Decimal(50000),
                avg_fill_price=Decimal(50000),
                spread_pct_at_submit=Decimal("0.0001"),
                entry_role=ExecutionRole.MAKER,
                maker_assumed=True,
                estimated_fee_usdt=Decimal("0.5000"),
                submit_to_terminal_ms=110,
                sl_order_id="sl-99",
                sl_protected=True,
                recorded_at=_NOW,
            )
        )
        client.post("/session/unlock", data={"session_token": guard.session_token})

        dash = client.get("/?lang=en")
        assert dash.status_code == 200
        assert "Open Trades / Positions" in dash.text
        assert "Recent Trade History" in dash.text

        # Dummy key is rejected by live verifier when verify_live=1
        bad_save = client.post(
            "/onboarding/validate",
            headers={"Accept": "application/json"},
            data={
                "csrf_token": guard.csrf_token,
                "exchange_id": "binanceusdm",
                "account_id": "acc_bad",
                "auth_scheme": "HMAC_SHA256",
                "api_key": "invalid_dummy_key",
                "api_secret": "secret" * 5,
                "can_read": "1",
                "can_trade_futures": "1",
                "ip_restricted": "1",
                "verify_live": "1",
            },
        )
        assert bad_save.status_code == 403
        assert "Verifikasi bursa gagal" in bad_save.json()["error"]

        # Valid save works
        client.post(
            "/onboarding/validate",
            headers={"Accept": "application/json"},
            data={
                "csrf_token": guard.csrf_token,
                "exchange_id": "binanceusdm",
                "account_id": "acc_to_del",
                "auth_scheme": "HMAC_SHA256",
                "api_key": "VALID_KEY_12345678",
                "api_secret": "secret" * 5,
                "can_read": "1",
                "can_trade_futures": "1",
                "ip_restricted": "1",
                "verify_live": "1",
            },
        )
        assert len(store.load_encrypted_credentials()) == 1

        # Delete account removes it from active list
        del_res = client.post(
            "/actions/accounts/binanceusdm/acc_to_del/delete",
            headers={"Accept": "application/json"},
            data={"csrf_token": guard.csrf_token},
        )
        assert del_res.status_code == 200
        assert not [c for c in store.load_encrypted_credentials() if not c.revoked]

        # Max leverage up to 25x allowed with confirmation
        prev_25 = compute_human_risk_preview(
            equity_usdt=Decimal(100),
            risk_per_trade_pct=Decimal("0.005"),
            max_leverage=Decimal(25),
        )
        assert prev_25.approx_liq_move_pct == Decimal("4.0")
    finally:
        store.close()


def test_ui_assets_grid4_confirm_and_default_live_verifier_handles_ccxt_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert ".grid-4{" in UI_CSS
    assert ".grid-4{grid-template-columns:1fr}" in UI_CSS
    assert "form.dataset.confirm" in UI_JS
    assert "document.documentElement.lang" in UI_JS

    class _FakeCCXTAuthError(Exception):
        pass

    closed_count = 0

    class _FakeVerifyClient:
        def __init__(self, *, should_fail: bool) -> None:
            self._should_fail = should_fail

        async def fetch_balance(self) -> dict[str, object]:
            if self._should_fail:
                raise _FakeCCXTAuthError(
                    "-2015 Invalid API-key, IP, or permissions for action."
                )
            return {"USDT": {"free": 100.0}}

        async def close(self) -> None:
            nonlocal closed_count
            closed_count += 1

    store = SQLiteAuditStorage(tmp_path / "default_verify.db")
    kms = LocalEnvKeyProvider({"k1": secrets.token_bytes(32)}, active_key_version="k1")
    vault = CredentialVault(kms, audit_sink=StorageAuditSinkAdapter(store), clock=lambda: _NOW)
    breaker = CircuitBreaker(clock=lambda: _NOW)
    guard = LocalSessionGuard()
    app = create_local_web_app(
        vault=vault,
        circuit_breaker=breaker,
        storage=store,
        session_guard=guard,
        public_ip_provider=lambda: "203.0.113.10",
        clock=lambda: _NOW,
    )
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    try:
        client.post("/session/unlock", data={"session_token": guard.session_token})

        monkeypatch.setattr(
            local_app_mod,
            "create_ccxt_futures_client",
            lambda *_args, **_kwargs: _FakeVerifyClient(should_fail=True),
        )
        rejected = client.post(
            "/onboarding/validate",
            headers={"Accept": "application/json"},
            data={
                "csrf_token": guard.csrf_token,
                "exchange_id": "binanceusdm",
                "account_id": "acc_real_fail",
                "auth_scheme": "HMAC_SHA256",
                "api_key": "BAD_KEY_12345678",
                "api_secret": "secret" * 5,
                "can_read": "1",
                "can_trade_futures": "1",
                "ip_restricted": "1",
                "verify_live": "1",
            },
        )
        assert rejected.status_code == 403
        assert "IP Whitelist" in rejected.json()["error"]
        assert closed_count == 1

        monkeypatch.setattr(
            local_app_mod,
            "create_ccxt_futures_client",
            lambda *_args, **_kwargs: _FakeVerifyClient(should_fail=False),
        )
        accepted = client.post(
            "/onboarding/validate",
            headers={"Accept": "application/json"},
            data={
                "csrf_token": guard.csrf_token,
                "exchange_id": "binanceusdm",
                "account_id": "acc_real_ok",
                "auth_scheme": "HMAC_SHA256",
                "api_key": "OK_KEY_12345678",
                "api_secret": "secret" * 5,
                "can_read": "1",
                "can_trade_futures": "1",
                "ip_restricted": "1",
                "verify_live": "1",
            },
        )
        assert accepted.status_code == 200
        assert closed_count == 2
    finally:
        store.close()
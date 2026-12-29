import secrets
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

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

_NOW = datetime(2026, 12, 29, 12, 0, 0, tzinfo=UTC)


def _client(
    tmp_path: Path,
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
    app = create_local_web_app(
        vault=vault,
        circuit_breaker=breaker,
        storage=store,
        session_guard=guard,
        dashboard_state=state,
        public_ip_provider=lambda: "203.0.113.10",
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

        # Per-account toggle pauses only acc_a while leaving acc_b enabled
        tog_off = client.post(
            "/actions/accounts/acc_a/toggle",
            headers={
                "Origin": "null",
                "Accept": "application/json",
                "X-CSRF-Token": s_guard.csrf_token,
            },
            data={"csrf_token": s_guard.csrf_token},
        )
        assert tog_off.status_code == 200
        assert "acc_a" in state.paused_accounts
        assert breaker.is_entry_allowed("acc_a")[0] is False
        assert breaker.is_entry_allowed("acc_b")[0] is True

        tog_on = client.post(
            "/actions/accounts/acc_a/toggle",
            headers={"Origin": "null", "Accept": "application/json"},
            data={"csrf_token": s_guard.csrf_token},
        )
        assert tog_on.status_code == 200
        assert "acc_a" not in state.paused_accounts
        assert breaker.is_entry_allowed("acc_a")[0] is True

        ajax_pause = client.post(
            "/actions/pause",
            headers={"Origin": "null", "Accept": "application/json"},
            data={"csrf_token": s_guard.csrf_token},
        )
        assert ajax_pause.status_code == 200
        assert ajax_pause.json()["ok"] is True

        ajax_kill = client.post(
            "/actions/kill-switch",
            headers={"Origin": "null", "Accept": "application/json"},
            data={"csrf_token": s_guard.csrf_token, "confirmation": "CONFIRM_KILL"},
        )
        assert ajax_kill.status_code == 200
        assert breaker.is_entry_allowed("acc_b")[0] is False

        bad_origin = client.post(
            "/actions/pause",
            headers={"Origin": "https://attacker.example", "Accept": "application/json"},
            data={"csrf_token": s_guard.csrf_token},
        )
        assert bad_origin.status_code == 403
    finally:
        store.close()


def test_dashboard_shows_open_trades_history_lang_leverage_25x_and_backtest_guide(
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
        assert "MARK_PRICE 49000.0" in dash.text
        assert "Recent Trade History" in dash.text
        assert "acc_demo" in dash.text

        risk_en = client.get("/risk?lang=en")
        assert risk_en.status_code == 200
        assert "href='/risk?lang=id'" in risk_en.text
        assert "Risk Calculator (USDT & IDR)" in risk_en.text
        assert "25x" in risk_en.text

        # Leverage up to 25x allowed with explicit confirmation; > 25x rejected
        prev_25 = compute_human_risk_preview(
            equity_usdt=Decimal(100),
            risk_per_trade_pct=Decimal("0.005"),
            max_leverage=Decimal(25),
        )
        assert prev_25.requires_explicit_confirmation is True
        assert prev_25.approx_liq_move_pct == Decimal("4.0")

        with pytest.raises(ValueError, match="max_leverage"):
            compute_human_risk_preview(
                equity_usdt=Decimal(100),
                risk_per_trade_pct=Decimal("0.005"),
                max_leverage=Decimal(26),
            )

        res_25 = client.post(
            "/risk/preview",
            headers={"Accept": "application/json"},
            data={
                "csrf_token": guard.csrf_token,
                "equity_usdt": "100",
                "risk_pct_display": "0.5",
                "max_leverage": "25",
                "confirm_high_leverage": "1",
            },
        )
        assert res_25.status_code == 200
        assert "HIGH RISK" in res_25.json()["summary_text"]

        # Sticky EN cookie carries over to Explore & Backtest Lab guide
        exp_en = client.get("/explore")
        assert exp_en.status_code == 200
        assert "What is Explore Mode?" in exp_en.text
        assert "Technical Details (For Developers)" in exp_en.text

        bt_en = client.get("/backtest")
        assert bt_en.status_code == 200
        assert "Load Sample CSV" in bt_en.text
        assert "Standard Setting Presets" in bt_en.text
    finally:
        store.close()
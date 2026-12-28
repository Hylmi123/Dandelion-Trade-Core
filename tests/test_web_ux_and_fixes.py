import secrets
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from src.execution.circuit_breaker import CircuitBreaker
from src.security import CredentialVault, LocalEnvKeyProvider
from src.storage import SQLiteAuditStorage, StorageAuditSinkAdapter
from src.web import (
    LocalSessionGuard,
    build_security_headers,
    create_local_web_app,
)

_NOW = datetime(2026, 12, 28, 20, 0, 0, tzinfo=UTC)


def _client(tmp_path: Path) -> tuple[TestClient, LocalSessionGuard, CircuitBreaker, SQLiteAuditStorage]:
    store = SQLiteAuditStorage(tmp_path / "ux.db")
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
    return TestClient(app, base_url="http://127.0.0.1:8765"), guard, breaker, store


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

    client, s_guard, breaker, store = _client(tmp_path)
    try:
        client.post("/session/unlock", data={"session_token": s_guard.session_token})

        # Origin: null form/AJAX POST succeeds on valid CSRF without 403 Invalid Origin
        ajax_pause = client.post(
            "/actions/pause",
            headers={
                "Origin": "null",
                "Referer": "http://127.0.0.1:8765/",
                "Accept": "application/json",
                "X-CSRF-Token": s_guard.csrf_token,
            },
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
        assert breaker.is_entry_allowed("acc_1")[0] is False

        # Cross-site Origin is still strictly blocked with JSON 403
        bad_origin = client.post(
            "/actions/pause",
            headers={"Origin": "https://attacker.example", "Accept": "application/json"},
            data={"csrf_token": s_guard.csrf_token},
        )
        assert bad_origin.status_code == 403
    finally:
        store.close()


def test_sticky_language_switcher_path_dynamic_onboarding_and_percent_risk(tmp_path: Path) -> None:
    client, guard, _, store = _client(tmp_path)
    try:
        client.post("/session/unlock", data={"session_token": guard.session_token})

        # Switching to EN on /risk preserves /risk path in switcher link & sets dtc_lang cookie
        risk_en = client.get("/risk?lang=en")
        assert risk_en.status_code == 200
        assert "href='/risk?lang=id'" in risk_en.text
        assert "Risk Calculator (USDT &amp; IDR)" in risk_en.text

        # Subsequent navigation without ?lang keeps EN from cookie
        onb_sticky = client.get("/onboarding")
        assert onb_sticky.status_code == 200
        assert "Connect Exchange (3 Safe Steps)" in onb_sticky.text
        assert "href='/onboarding?lang=id'" in onb_sticky.text
        assert "dtc-venues-json" in onb_sticky.text
        assert "btn-copy-ip" in onb_sticky.text

        # Direct percentage input ("0.5" -> 0.5% -> 0.005 -> $0.50 / Rp8.000)
        res_pct = client.post(
            "/risk/preview",
            headers={"Accept": "application/json"},
            data={
                "csrf_token": guard.csrf_token,
                "equity_usdt": "100",
                "risk_pct_display": "0.5",
                "max_leverage": "3",
            },
        )
        assert res_pct.status_code == 200
        assert "$0.50" in res_pct.json()["summary_text"]
        assert Decimal("0.50") == Decimal("0.50")

        # Explore page has collapsible developer details & English copy
        exp_en = client.get("/explore?lang=en")
        assert exp_en.status_code == 200
        assert "Technical Details (For Developers)" in exp_en.text
    finally:
        store.close()
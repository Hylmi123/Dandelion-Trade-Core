from decimal import Decimal

import pytest

from src.web import (
    LocalSessionGuard,
    RiskPresetId,
    RiskWarningLevel,
    build_security_headers,
    compute_human_risk_preview,
    get_risk_preset,
    get_ui_strings,
    is_allowed_local_host,
    list_risk_presets,
)


def test_local_host_and_session_csrf_security_guards() -> None:
    assert is_allowed_local_host("127.0.0.1:8765") is True
    assert is_allowed_local_host("localhost:8765") is True
    assert is_allowed_local_host("[::1]:8765") is True
    assert is_allowed_local_host("evil.example.com") is False
    assert is_allowed_local_host("127.0.0.1.evil.com") is False
    assert is_allowed_local_host(None) is False

    guard = LocalSessionGuard()
    assert guard.verify_session_token(guard.session_token) is True
    assert guard.verify_session_token("wrong-token") is False
    assert guard.verify_session_token(None) is False
    assert guard.verify_csrf_token(guard.csrf_token) is True
    assert guard.verify_csrf_token("bad-csrf") is False
    assert guard.is_same_origin(None) is True
    assert guard.is_same_origin("http://127.0.0.1:8765") is True
    assert guard.is_same_origin("https://attacker.example") is False

    headers = build_security_headers()
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]


def test_risk_presets_and_human_usdt_idr_preview() -> None:
    presets = list_risk_presets()
    assert len(presets) == 3
    conservative = get_risk_preset(RiskPresetId.CONSERVATIVE)
    assert conservative.max_leverage == Decimal(2)

    balanced_preview = compute_human_risk_preview(
        equity_usdt=Decimal(100),
        risk_per_trade_pct=Decimal("0.005"),
        max_leverage=Decimal(3),
        usd_to_idr_rate=Decimal(16_000),
    )
    assert balanced_preview.max_loss_usdt == Decimal("0.50")
    assert balanced_preview.max_loss_idr == Decimal(8_000)
    assert balanced_preview.max_notional_usdt == Decimal("300.00")
    assert balanced_preview.warning_level == RiskWarningLevel.SAFE
    assert balanced_preview.requires_explicit_confirmation is False
    assert "Rp8.000" in balanced_preview.human_summary_id

    caution_preview = compute_human_risk_preview(
        equity_usdt=Decimal(200),
        risk_per_trade_pct=Decimal("0.01"),
        max_leverage=Decimal(4),
    )
    assert caution_preview.warning_level == RiskWarningLevel.CAUTION
    assert caution_preview.requires_explicit_confirmation is False

    high_preview = compute_human_risk_preview(
        equity_usdt=Decimal(200),
        risk_per_trade_pct=Decimal("0.01"),
        max_leverage=Decimal(8),
    )
    assert high_preview.warning_level == RiskWarningLevel.HIGH_LEVERAGE_CONFIRM_REQUIRED
    assert high_preview.requires_explicit_confirmation is True

    # Flexible risk up to 10%: 5% is valid but requires explicit confirmation (> 3%)
    flexible_preview = compute_human_risk_preview(
        equity_usdt=Decimal(100),
        risk_per_trade_pct=Decimal("0.05"),
        max_leverage=Decimal(2),
    )
    assert flexible_preview.warning_level == RiskWarningLevel.HIGH_LEVERAGE_CONFIRM_REQUIRED
    assert flexible_preview.requires_explicit_confirmation is True
    assert flexible_preview.max_loss_usdt == Decimal("5.00")

    # Values exceeding the 10% UI ceiling must raise ValueError
    with pytest.raises(ValueError, match="risk_per_trade_pct"):
        compute_human_risk_preview(
            equity_usdt=Decimal(100),
            risk_per_trade_pct=Decimal("0.15"),
            max_leverage=Decimal(2),
        )


def test_bilingual_ui_strings_and_fallback() -> None:
    id_copy = get_ui_strings("id")
    en_copy = get_ui_strings("en")
    fallback = get_ui_strings("fr")
    assert id_copy.safe_close_title == "AMAN UNTUK TUTUP LAPTOP"
    assert en_copy.safe_close_title == "SAFE TO CLOSE LAPTOP"
    assert fallback.lang == "id"
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field

SUPPORTED_UI_LANGS: tuple[str, ...] = ("id", "en")
_MAX_UI_RISK_PCT = Decimal("0.10")
_CAUTION_RISK_PCT = Decimal("0.02")
_CONFIRM_RISK_PCT = Decimal("0.03")
_MAX_UI_LEVERAGE = Decimal(25)
_CAUTION_LEVERAGE = Decimal(3)
_CONFIRM_LEVERAGE = Decimal(5)


class RiskPresetId(str, Enum):
    """Beginner-safe risk profiles offered in the Local Web UI."""

    CONSERVATIVE = "CONSERVATIVE"
    BALANCED = "BALANCED"
    CUSTOM_ADVANCED = "CUSTOM_ADVANCED"


class RiskWarningLevel(str, Enum):
    """Visual warning badge rendered beside risk slider previews."""

    SAFE = "SAFE"
    CAUTION = "CAUTION"
    HIGH_LEVERAGE_CONFIRM_REQUIRED = "HIGH_LEVERAGE_CONFIRM_REQUIRED"


class RiskPresetSpec(BaseModel):
    """Static definition of a curated risk preset."""

    model_config = ConfigDict(frozen=True)

    preset_id: RiskPresetId
    label_id: str
    label_en: str
    description_id: str
    description_en: str
    risk_per_trade_pct: Decimal = Field(..., gt=Decimal(0), le=_MAX_UI_RISK_PCT)
    max_leverage: Decimal = Field(..., gt=Decimal(0), le=_MAX_UI_LEVERAGE)
    maker_first: bool = True


_PRESETS: dict[RiskPresetId, RiskPresetSpec] = {
    RiskPresetId.CONSERVATIVE: RiskPresetSpec(
        preset_id=RiskPresetId.CONSERVATIVE,
        label_id="Konservatif (Pemula)",
        label_en="Conservative (Beginner)",
        description_id="Risiko sangat kecil (0,25%/trade, maks 2x leverage). Cocok untuk uji awal.",
        description_en="Very small risk (0.25%/trade, max 2x leverage). Best for initial trials.",
        risk_per_trade_pct=Decimal("0.0025"),
        max_leverage=Decimal(2),
        maker_first=True,
    ),
    RiskPresetId.BALANCED: RiskPresetSpec(
        preset_id=RiskPresetId.BALANCED,
        label_id="Seimbang (Standar)",
        label_en="Balanced (Standard)",
        description_id="Risiko moderat (0,50%/trade, maks 3x leverage) dengan order maker-first.",
        description_en="Moderate risk (0.50%/trade, max 3x leverage) with maker-first orders.",
        risk_per_trade_pct=Decimal("0.005"),
        max_leverage=Decimal(3),
        maker_first=True,
    ),
    RiskPresetId.CUSTOM_ADVANCED: RiskPresetSpec(
        preset_id=RiskPresetId.CUSTOM_ADVANCED,
        label_id="Kustom (Lanjutan)",
        label_en="Custom (Advanced)",
        description_id="Atur manual hingga batas fleksibel UI (10%/trade, maks 25x leverage).",
        description_en="Customize manually up to UI limits (10%/trade, max 25x leverage).",
        risk_per_trade_pct=Decimal("0.01"),
        max_leverage=Decimal(5),
        maker_first=True,
    ),
}


def list_risk_presets() -> tuple[RiskPresetSpec, ...]:
    return (
        _PRESETS[RiskPresetId.CONSERVATIVE],
        _PRESETS[RiskPresetId.BALANCED],
        _PRESETS[RiskPresetId.CUSTOM_ADVANCED],
    )


def get_risk_preset(preset_id: RiskPresetId) -> RiskPresetSpec:
    return _PRESETS[preset_id]


class RiskPreviewResult(BaseModel):
    """Plain-language monetary risk preview translating percentages into USDT and IDR."""

    model_config = ConfigDict(frozen=True)

    equity_usdt: Decimal
    risk_per_trade_pct: Decimal
    risk_pct_display: Decimal
    max_leverage: Decimal
    max_loss_usdt: Decimal
    max_loss_idr: Decimal
    max_notional_usdt: Decimal
    approx_liq_move_pct: Decimal
    warning_level: RiskWarningLevel
    requires_explicit_confirmation: bool
    human_summary_id: str
    human_summary_en: str


def compute_human_risk_preview(
    *,
    equity_usdt: Decimal,
    risk_per_trade_pct: Decimal,
    max_leverage: Decimal,
    usd_to_idr_rate: Decimal = Decimal(16_000),
) -> RiskPreviewResult:
    """Convert abstract % risk settings into concrete USDT/IDR max-loss numbers."""
    if not equity_usdt.is_finite() or equity_usdt <= Decimal(0):
        raise ValueError(f"equity_usdt must be finite and > 0, got {equity_usdt!r}.")
    if not risk_per_trade_pct.is_finite() or not (
        Decimal(0) < risk_per_trade_pct <= _MAX_UI_RISK_PCT
    ):
        raise ValueError(
            f"risk_per_trade_pct must be within (0, {_MAX_UI_RISK_PCT}], got {risk_per_trade_pct!r}."
        )
    if not max_leverage.is_finite() or not (Decimal(0) < max_leverage <= _MAX_UI_LEVERAGE):
        raise ValueError(
            f"max_leverage must be within (0, {_MAX_UI_LEVERAGE}], got {max_leverage!r}."
        )
    if not usd_to_idr_rate.is_finite() or usd_to_idr_rate <= Decimal(0):
        raise ValueError("usd_to_idr_rate must be finite and > 0.")

    max_loss_usdt = (equity_usdt * risk_per_trade_pct).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP,
    )
    max_loss_idr = (max_loss_usdt * usd_to_idr_rate).quantize(
        Decimal(1),
        rounding=ROUND_HALF_UP,
    )
    max_notional_usdt = (equity_usdt * max_leverage).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP,
    )
    pct_display = (risk_per_trade_pct * Decimal(100)).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP,
    )
    approx_liq_pct = (Decimal(100) / max_leverage).quantize(
        Decimal("0.1"),
        rounding=ROUND_HALF_UP,
    )

    if max_leverage > _CONFIRM_LEVERAGE or risk_per_trade_pct > _CONFIRM_RISK_PCT:
        warning = RiskWarningLevel.HIGH_LEVERAGE_CONFIRM_REQUIRED
        needs_confirm = True
        warn_parts_id: list[str] = []
        warn_parts_en: list[str] = []
        if max_leverage > _CONFIRM_LEVERAGE:
            warn_parts_id.append(
                f"leverage {max_leverage}x (gerak ~{approx_liq_pct}% bisa likuidasi!)"
            )
            warn_parts_en.append(
                f"{max_leverage}x leverage (~{approx_liq_pct}% move risks liquidation!)"
            )
        if risk_per_trade_pct > _CONFIRM_RISK_PCT:
            warn_parts_id.append(f"risiko {pct_display}%/trade > 3%")
            warn_parts_en.append(f"risk {pct_display}%/trade > 3%")
        warn_id = f" | PERINGATAN TINGGI: {', '.join(warn_parts_id)}"
        warn_en = f" | HIGH RISK: {', '.join(warn_parts_en)}"
    elif max_leverage > _CAUTION_LEVERAGE or risk_per_trade_pct > _CAUTION_RISK_PCT:
        warning = RiskWarningLevel.CAUTION
        needs_confirm = False
        caution_parts_id: list[str] = []
        caution_parts_en: list[str] = []
        if max_leverage > _CAUTION_LEVERAGE:
            caution_parts_id.append(f"leverage > 3x (jarak likuidasi ~{approx_liq_pct}%)")
            caution_parts_en.append(
                f"leverage > 3x (approx. liquidation distance ~{approx_liq_pct}%)"
            )
        if risk_per_trade_pct > _CAUTION_RISK_PCT:
            caution_parts_id.append(f"risiko {pct_display}% > 2%")
            caution_parts_en.append(f"risk {pct_display}% > 2%")
        warn_id = f" | Hati-hati: {', '.join(caution_parts_id)}."
        warn_en = f" | Caution: {', '.join(caution_parts_en)}."
    else:
        warning = RiskWarningLevel.SAFE
        needs_confirm = False
        warn_id = ""
        warn_en = ""

    idr_formatted = f"{int(max_loss_idr):,}".replace(",", ".")
    summary_id = (
        f"Jika Stop-Loss tersentuh, perkiraan rugi maksimal "
        f"${max_loss_usdt} (~Rp{idr_formatted}, {pct_display}% dari modal).{warn_id}"
    )
    summary_en = (
        f"If Stop-Loss hits, estimated max loss is "
        f"${max_loss_usdt} (~Rp{idr_formatted}, {pct_display}% of equity).{warn_en}"
    )

    return RiskPreviewResult(
        equity_usdt=equity_usdt,
        risk_per_trade_pct=risk_per_trade_pct,
        risk_pct_display=pct_display,
        max_leverage=max_leverage,
        max_loss_usdt=max_loss_usdt,
        max_loss_idr=max_loss_idr,
        max_notional_usdt=max_notional_usdt,
        approx_liq_move_pct=approx_liq_pct,
        warning_level=warning,
        requires_explicit_confirmation=needs_confirm,
        human_summary_id=summary_id,
        human_summary_en=summary_en,
    )


class UIStrings(BaseModel):
    """Complete bilingual label bundle (Indonesian & English) for Local Web UI."""

    model_config = ConfigDict(frozen=True)

    lang: str
    nav_dashboard: str
    nav_onboarding: str
    nav_risk: str
    nav_fees: str
    nav_backtest: str
    nav_explore: str
    safe_close_title: str
    unsafe_close_title: str
    mode_explore_label: str
    mode_shadow_label: str
    mode_live_label: str
    pause_entries_button: str
    resume_entries_button: str
    kill_switch_button: str
    kill_modal_title: str
    kill_modal_body: str
    kill_modal_confirm: str
    cancel_label: str
    status_normal: str
    status_tripped: str
    connected_accounts_title: str
    connected_accounts_tip: str
    no_accounts_msg: str
    starter_title: str
    starter_step_1: str
    starter_step_2: str
    starter_step_3: str
    copy_ip_btn: str
    copied_label: str


_STRINGS: dict[str, UIStrings] = {
    "id": UIStrings(
        lang="id",
        nav_dashboard="Beranda",
        nav_onboarding="Hubungkan Bursa",
        nav_risk="Kalkulator Risiko",
        nav_fees="Biaya Platform",
        nav_backtest="Lab Backtest",
        nav_explore="Mode Jelajah",
        safe_close_title="AMAN UNTUK TUTUP LAPTOP",
        unsafe_close_title="JANGAN TUTUP LAPTOP — ADA ORDER ENTRY AKTIF",
        mode_explore_label="JELAJAH (TANPA API KEY)",
        mode_shadow_label="SIMULASI LIVE (SHADOW)",
        mode_live_label="AKUN NYATA (LIVE)",
        pause_entries_button="Jeda Semua Entry",
        resume_entries_button="Lanjutkan Entry",
        kill_switch_button="Tombol Darurat (Kill-Switch)",
        kill_modal_title="Aktifkan Tombol Darurat (Kill-Switch)?",
        kill_modal_body=(
            "Sistem akan langsung menghentikan semua pembukaan posisi baru di seluruh akun. "
            "Order Stop-Loss yang sudah ada di bursa tetap aktif melindungi posisi terbuka."
        ),
        kill_modal_confirm="Ya, Hentikan Semua Entry Sekarang",
        cancel_label="Batal",
        status_normal="BERJALAN",
        status_tripped="KILL-SWITCH AKTIF",
        connected_accounts_title="Akun Bursa Terhubung",
        connected_accounts_tip=(
            "API Key Anda dienkripsi dengan AES-256-GCM dan tidak pernah disimpan "
            "sebagai teks biasa (Zero Plaintext)."
        ),
        no_accounts_msg="Belum ada API key terhubung (berjalan aman di Mode Jelajah).",
        starter_title="Mulai dalam 3 Langkah Mudah",
        starter_step_1="1. Simulasi Risiko — Hitung batas rugi aman dalam USDT & Rupiah.",
        starter_step_2="2. Uji Coba Backtest — Uji strategi pakai Data Contoh CSV.",
        starter_step_3="3. Hubungkan Bursa — Daftarkan API key read/trade ber-IP Whitelist.",
        copy_ip_btn="Salin IP",
        copied_label="Tersalin!",
    ),
    "en": UIStrings(
        lang="en",
        nav_dashboard="Dashboard",
        nav_onboarding="Connect Exchange",
        nav_risk="Risk Calculator",
        nav_fees="Platform Fees",
        nav_backtest="Backtest Lab",
        nav_explore="Explore Mode",
        safe_close_title="SAFE TO CLOSE LAPTOP",
        unsafe_close_title="DO NOT CLOSE — ACTIVE ENTRY ORDERS",
        mode_explore_label="EXPLORE (NO API KEY)",
        mode_shadow_label="LIVE SIMULATION (SHADOW)",
        mode_live_label="REAL ACCOUNT (LIVE)",
        pause_entries_button="Pause All Entries",
        resume_entries_button="Resume Entries",
        kill_switch_button="Emergency Kill-Switch",
        kill_modal_title="Activate Emergency Kill-Switch?",
        kill_modal_body=(
            "This immediately blocks all new entry orders across every connected account. "
            "Existing exchange Stop-Loss orders remain active to protect open positions."
        ),
        kill_modal_confirm="Yes, Stop All New Entries Now",
        cancel_label="Cancel",
        status_normal="RUNNING",
        status_tripped="KILL-SWITCH ACTIVE",
        connected_accounts_title="Connected Exchange Accounts",
        connected_accounts_tip=(
            "Your API Keys are encrypted with AES-256-GCM and are never stored as plaintext."
        ),
        no_accounts_msg="No API keys connected yet (running safely in Explore Mode).",
        starter_title="Get Started in 3 Easy Steps",
        starter_step_1="1. Risk Calculator — Preview your max loss per trade in USDT & IDR.",
        starter_step_2="2. Backtest Lab — Validate strategy using Sample CSV data.",
        starter_step_3="3. Connect Exchange — Add a read/trade API key with IP Whitelist.",
        copy_ip_btn="Copy IP",
        copied_label="Copied!",
    ),
}


def get_ui_strings(lang: str = "id") -> UIStrings:
    normalized = lang.strip().lower()
    return _STRINGS.get(normalized, _STRINGS["id"])
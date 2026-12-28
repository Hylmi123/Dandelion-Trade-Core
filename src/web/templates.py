from decimal import Decimal
from html import escape

from src.adapters.venue_drivers import VenueCapabilityProfile
from src.fees.fee_registry import VenueFeeComparison
from src.web.risk_presets import (
    RiskPresetSpec,
    RiskPreviewResult,
    UIStrings,
)

_CSS = """
body{font-family:system-ui,-apple-system,sans-serif;background:#0f172a;color:#e2e8f0;
margin:0;padding:0;line-height:1.5}
.wrap{max-width:980px;margin:0 auto;padding:20px}
nav{display:flex;flex-wrap:wrap;gap:10px;align-items:center;justify-content:space-between;
background:#1e293b;padding:12px 18px;border-radius:10px;margin-bottom:18px}
nav a{color:#cbd5e1;text-decoration:none;font-weight:600;padding:6px 10px;border-radius:6px}
nav a:hover{background:#334155;color:#fff}
.card{background:#1e293b;border:1px solid #334155;border-radius:10px;padding:18px;margin-bottom:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px}
.badge{display:inline-block;padding:4px 10px;border-radius:999px;font-size:12px;font-weight:700}
.ok{background:#065f46;color:#d1fae5}.warn{background:#92400e;color:#fef3c7}
.danger{background:#991b1b;color:#fee2e2}.info{background:#1e40af;color:#dbeafe}
button,.btn{background:#2563eb;color:#fff;border:none;border-radius:8px;padding:9px 14px;
font-weight:600;cursor:pointer;text-decoration:none;display:inline-block}
.btn-danger{background:#dc2626}.btn-warn{background:#d97706}.btn-ok{background:#059669}
input,select,textarea{width:100%;box-sizing:border-box;padding:8px 10px;margin:6px 0 12px;
border-radius:6px;border:1px solid #475569;background:#0f172a;color:#f8fafc}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{padding:8px 10px;border-bottom:1px solid #334155;text-align:left}
.flash{padding:12px 16px;border-radius:8px;margin-bottom:14px;font-weight:600}
"""


def _render_layout(
    *,
    title: str,
    strings: UIStrings,
    body_html: str,
    flash_html: str = "",
) -> str:
    lang = escape(strings.lang)
    other_lang = "en" if strings.lang == "id" else "id"
    other_label = "EN" if strings.lang == "id" else "ID"
    backtest_label = "Lab Backtest" if strings.lang == "id" else "Backtest Lab"
    return (
        f"<!doctype html><html lang='{lang}'><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{escape(title)} — dandelion-trade-core</title>"
        f"<style>{_CSS}</style></head><body><div class='wrap'>"
        "<nav><div><strong>Dandelion Trade Core</strong></div>"
        "<div style='display:flex;gap:8px;flex-wrap:wrap;align-items:center'>"
        f"<a href='/?lang={lang}'>{escape(strings.nav_dashboard)}</a>"
        f"<a href='/onboarding?lang={lang}'>{escape(strings.nav_onboarding)}</a>"
        f"<a href='/risk?lang={lang}'>{escape(strings.nav_risk)}</a>"
        f"<a href='/fees?lang={lang}'>{escape(strings.nav_fees)}</a>"
        f"<a href='/backtest?lang={lang}'>{escape(backtest_label)}</a>"
        f"<a href='/explore?lang={lang}'>{escape(strings.nav_explore)}</a>"
        f"<a href='/?lang={other_lang}' class='badge info'>{other_label}</a>"
        f"</div></nav>{flash_html}{body_html}</div></body></html>"
    )


def render_login_page(*, strings: UIStrings, error_msg: str = "") -> str:
    err = f"<div class='flash danger'>{escape(error_msg)}</div>" if error_msg else ""
    body = (
        "<div class='card'><h2>Akses Sesi Lokal / Local Session Unlock</h2>"
        "<p>Masukkan token sesi startup dari launcher untuk membuka dashboard lokal.</p>"
        "<form method='post' action='/session/unlock'>"
        "<label>Session Token</label>"
        "<input type='password' name='session_token' required autocomplete='off'>"
        "<button type='submit'>Buka Dashboard / Unlock</button></form></div>"
    )
    return _render_layout(title="Unlock", strings=strings, body_html=body, flash_html=err)


def render_dashboard_page(
    *,
    strings: UIStrings,
    csrf_token: str,
    mode_label: str,
    safe_to_close: bool,
    active_entry_orders: int,
    open_positions_count: int,
    entries_paused: bool,
    global_tripped: bool,
    connected_accounts: tuple[tuple[str, str, str], ...],
    audit_counts: dict[str, int],
    selected_risk_summary: str,
    flash_msg: str = "",
    flash_ok: bool = True,
) -> str:
    lang = escape(strings.lang)
    flash = (
        f"<div class='flash {'ok' if flash_ok else 'danger'}'>{escape(flash_msg)}</div>"
        if flash_msg
        else ""
    )
    safe_cls = "ok" if safe_to_close else "danger"
    safe_title = strings.safe_close_title if safe_to_close else strings.unsafe_close_title
    breaker_badge = (
        "<span class='badge danger'>KILL-SWITCH AKTIF</span>"
        if global_tripped
        else "<span class='badge ok'>NORMAL</span>"
    )
    pause_action = "/actions/resume" if entries_paused else "/actions/pause"
    pause_label = strings.resume_entries_button if entries_paused else strings.pause_entries_button

    acc_rows = "".join(
        f"<tr><td>{escape(acc)}</td><td>{escape(exch)}</td><td><code>{escape(fp)}</code></td></tr>"
        for acc, exch, fp in connected_accounts
    ) or "<tr><td colspan='3'>Belum ada API key (berjalan di Mode Jelajah).</td></tr>"

    body = (
        f"<div class='card'><div class='badge {safe_cls}'>{escape(safe_title)}</div>"
        f" <span class='badge info'>{escape(mode_label)}</span> {breaker_badge}"
        f"<p>Order entry aktif: <strong>{active_entry_orders}</strong> | "
        f"Posisi terbuka: <strong>{open_positions_count}</strong> | "
        f"Log audit: <strong>{audit_counts.get('execution_telemetry', 0)}</strong> eksekusi</p>"
        f"<p>{escape(selected_risk_summary)}</p>"
        "<div style='display:flex;gap:10px;flex-wrap:wrap'>"
        f"<form method='post' action='{pause_action}?lang={lang}'>"
        f"<input type='hidden' name='csrf_token' value='{escape(csrf_token)}'>"
        f"<button type='submit' class='btn-warn'>{escape(pause_label)}</button></form>"
        f"<form method='post' action='/actions/kill-switch?lang={lang}'>"
        f"<input type='hidden' name='csrf_token' value='{escape(csrf_token)}'>"
        "<input type='hidden' name='confirmation' value='CONFIRM_KILL'>"
        f"<button type='submit' class='btn-danger'>{escape(strings.kill_switch_button)}</button>"
        "</form></div></div>"
        "<div class='card'><h3>Akun Terhubung (Zero Plaintext)</h3>"
        "<table><thead><tr><th>Akun</th><th>Bursa</th><th>Fingerprint</th></tr></thead>"
        f"<tbody>{acc_rows}</tbody></table></div>"
    )
    return _render_layout(
        title=strings.nav_dashboard,
        strings=strings,
        body_html=body,
        flash_html=flash,
    )


def render_onboarding_page(
    *,
    strings: UIStrings,
    csrf_token: str,
    venues: tuple[VenueCapabilityProfile, ...],
    selected_exchange: str,
    public_ip: str,
    flash_msg: str = "",
    flash_ok: bool = True,
) -> str:
    lang = escape(strings.lang)
    flash = (
        f"<div class='flash {'ok' if flash_ok else 'danger'}'>{escape(flash_msg)}</div>"
        if flash_msg
        else ""
    )
    options = "".join(
        "<option value='"
        f"{escape(v.exchange_id)}'{' selected' if v.exchange_id == selected_exchange else ''}>"
        f"{escape(v.display_name)}</option>"
        for v in venues
    )
    active_venue = next(
        (v for v in venues if v.exchange_id == selected_exchange),
        venues[0],
    )
    checklist_items = "".join(
        f"<li>{escape(item)}</li>" for item in active_venue.onboarding_checklist
    )
    passphrase_field = (
        "<label>Passphrase API (Wajib untuk OKX)</label>"
        "<input type='password' name='passphrase' autocomplete='off'>"
        if active_venue.requires_passphrase
        else ""
    )

    body = (
        "<div class='card'><h2>Wizard Koneksi Bursa (3 Langkah Aman)</h2>"
        f"<p>IPv4 Publik Laptop Saat Ini: <code class='badge info'>{escape(public_ip)}</code> "
        "(masukkan ke IP Whitelist API key bursa Anda).</p>"
        f"<h4>Checklist {escape(active_venue.display_name)}:</h4><ul>{checklist_items}</ul>"
        f"<form method='post' action='/onboarding/validate?lang={lang}'>"
        f"<input type='hidden' name='csrf_token' value='{escape(csrf_token)}'>"
        "<label>1. Pilih Bursa</label>"
        f"<select name='exchange_id'>{options}</select>"
        "<label>2. Nama Akun Lokal</label>"
        "<input type='text' name='account_id' value='laptop_main' required>"
        "<label>3. Skema Kunci</label>"
        "<select name='auth_scheme'>"
        "<option value='HMAC_SHA256'>HMAC_SHA256</option>"
        "<option value='ED25519'>ED25519</option>"
        "<option value='RSA'>RSA</option>"
        "<option value='CDP_JWT'>CDP_JWT</option></select>"
        "<label>API Key</label><input type='password' name='api_key' required autocomplete='off'>"
        "<label>API Secret / Private Key</label>"
        "<textarea name='api_secret' rows='3' required></textarea>"
        f"{passphrase_field}"
        "<label><input type='checkbox' name='can_read' value='1' checked> Read aktif</label> "
        "<label><input type='checkbox' name='can_trade_futures' value='1' checked> "
        "Futures Trade aktif</label> "
        "<label><input type='checkbox' name='can_withdraw' value='1'> Withdraw aktif</label> "
        "<label><input type='checkbox' name='ip_restricted' value='1' checked> "
        "IP Whitelist aktif</label><br><br>"
        "<button type='submit' class='btn-ok'>Validasi & Simpan Terenkripsi</button></form>"
        f"<hr><form method='post' action='/actions/explore-mode?lang={lang}'>"
        f"<input type='hidden' name='csrf_token' value='{escape(csrf_token)}'>"
        "<button type='submit'>Coba Dulu Tanpa API Key (Mode Jelajah)</button></form></div>"
    )
    return _render_layout(
        title=strings.nav_onboarding,
        strings=strings,
        body_html=body,
        flash_html=flash,
    )


def render_risk_page(
    *,
    strings: UIStrings,
    csrf_token: str,
    presets: tuple[RiskPresetSpec, ...],
    preview: RiskPreviewResult,
    flash_msg: str = "",
    flash_ok: bool = True,
) -> str:
    lang = escape(strings.lang)
    flash = (
        f"<div class='flash {'ok' if flash_ok else 'danger'}'>{escape(flash_msg)}</div>"
        if flash_msg
        else ""
    )
    preset_cards = "".join(
        "<div class='card'><h4>"
        f"{escape(p.label_id if strings.lang == 'id' else p.label_en)}</h4>"
        f"<p>{escape(p.description_id if strings.lang == 'id' else p.description_en)}</p>"
        "</div>"
        for p in presets
    )
    summary_txt = preview.human_summary_id if strings.lang == "id" else preview.human_summary_en
    warn_cls = "ok" if preview.warning_level.value == "SAFE" else "warn"
    eq_val = escape(str(preview.equity_usdt))
    rp_val = escape(str(preview.risk_per_trade_pct))
    lev_val = escape(str(preview.max_leverage))

    body = (
        f"<div class='grid'>{preset_cards}</div>"
        "<div class='card'><h3>Kalkulator Risiko Nyata (USDT & Rupiah)</h3>"
        f"<div class='flash {warn_cls}'>{escape(summary_txt)} "
        f"(Leverage Maks: {preview.max_leverage}x | Eksposur Maks: ${preview.max_notional_usdt})"
        "</div>"
        f"<form method='post' action='/risk/preview?lang={lang}'>"
        f"<input type='hidden' name='csrf_token' value='{escape(csrf_token)}'>"
        "<label>Modal Sesi (USDT)</label>"
        f"<input type='text' name='equity_usdt' value='{eq_val}' required>"
        "<label>Risiko per Trade (fraksi, mis. 0.005 = 0.5%)</label>"
        f"<input type='text' name='risk_pct' value='{rp_val}' required>"
        "<label>Batas Leverage Maksimum (1 - 10)</label>"
        f"<input type='text' name='max_leverage' value='{lev_val}' required>"
        "<label><input type='checkbox' name='confirm_high_leverage' value='1'> "
        "Saya sadar risiko jika memilih leverage &gt; 5x</label><br><br>"
        "<button type='submit'>Hitung & Terapkan Risiko</button></form></div>"
    )
    return _render_layout(
        title=strings.nav_risk,
        strings=strings,
        body_html=body,
        flash_html=flash,
    )


def render_fees_page(
    *,
    strings: UIStrings,
    comparisons: tuple[VenueFeeComparison, ...],
) -> str:
    rows = "".join(
        f"<tr><td>{escape(c.display_name)}</td>"
        f"<td>{'CEX' if c.is_cex else 'Benchmark'}</td>"
        f"<td>{c.entry_fee_rate * Decimal(100):.4f}%</td>"
        f"<td>{c.exit_fee_rate * Decimal(100):.4f}%</td>"
        f"<td>{c.round_trip_fee_bps:.2f} bps</td>"
        f"<td>{c.funding_interval_hours}h</td></tr>"
        for c in comparisons
    )
    body = (
        "<div class='card'><h2>Perbandingan Biaya Maker-First Antar Platform</h2>"
        "<p>Order <code>postOnly</code> memangkas biaya round-trip hingga 60–70% dibanding Taker. "
        "Diskon Bybit MNT tidak berlaku untuk API bot.</p>"
        "<table><thead><tr><th>Platform</th><th>Tipe</th><th>Entry</th><th>Exit</th>"
        "<th>Round-Trip</th><th>Funding</th></tr></thead>"
        f"<tbody>{rows}</tbody></table></div>"
    )
    return _render_layout(title=strings.nav_fees, strings=strings, body_html=body)


def render_explore_page(
    *,
    strings: UIStrings,
    venues: tuple[VenueCapabilityProfile, ...],
) -> str:
    cards = "".join(
        f"<div class='card'><h4>{escape(v.display_name)}</h4>"
        f"<p>Cluster: <code>{escape(v.region_cluster)}</code> | "
        f"Auth: <code>{escape(v.recommended_auth_scheme.value)}</code></p>"
        f"<ul>{''.join(f'<li>{escape(n)}</li>' for n in v.api_quirk_notes)}</ul></div>"
        for v in venues
    )
    body = (
        "<div class='card'><h2>Mode Jelajah (Tanpa API Key)</h2>"
        "<p>Anda dapat mengecek kompatibilitas 5 bursa 2026, menguji kalkulator risiko, dan "
        "memvalidasi strategi di Walk-Forward Lab tanpa memasukkan API key apa pun.</p></div>"
        f"<div class='grid'>{cards}</div>"
    )
    return _render_layout(title=strings.nav_explore, strings=strings, body_html=body)
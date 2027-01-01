import json
from decimal import Decimal
from html import escape

from src.adapters.venue_drivers import AuthScheme, VenueCapabilityProfile
from src.execution.live_models import ExecutionTelemetry
from src.fees.fee_registry import VenueFeeComparison
from src.web.risk_presets import RiskPresetSpec, RiskPreviewResult, UIStrings
from src.web.ui_assets import UI_CSS, UI_JS


def _tooltip(tip_text: str) -> str:
    return (
        "<span class='tip-wrap' tabindex='0'>"
        "<span class='tip-icon'>?</span>"
        f"<span class='tip-box'>{escape(tip_text)}</span></span>"
    )


def _render_layout(
    *,
    title: str,
    strings: UIStrings,
    current_path: str,
    csp_nonce: str,
    body_html: str,
    flash_html: str = "",
) -> str:
    lang = escape(strings.lang)
    other_lang = "en" if strings.lang == "id" else "id"
    other_label = "EN" if strings.lang == "id" else "ID"
    dirty_warn = (
        "Ada input belum disimpan. Tetap ganti bahasa?"
        if strings.lang == "id"
        else "You have unsaved inputs. Switch language anyway?"
    )
    nav_items = (
        ("/", strings.nav_dashboard),
        ("/onboarding", strings.nav_onboarding),
        ("/risk", strings.nav_risk),
        ("/fees", strings.nav_fees),
        ("/backtest", strings.nav_backtest),
        ("/explore", strings.nav_explore),
    )
    links_html = "".join(
        f"<a href='{path}?lang={lang}' "
        f"class='{'active' if current_path == path else ''}'>{escape(lbl)}</a>"
        for path, lbl in nav_items
    )
    return (
        f"<!doctype html><html lang='{lang}'><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{escape(title)} - dandelion-trade-core</title>"
        f"<style>{UI_CSS}</style></head><body>"
        "<div id='dtc-toasts' class='toast-box' aria-live='polite'></div>"
        "<div class='wrap'><nav><div><strong>Dandelion Trade Core</strong></div>"
        f"<div class='nav-links'>{links_html}"
        f"<a id='dtc-lang-switch' href='{escape(current_path)}?lang={other_lang}' "
        f"data-next-lang='{other_lang}' data-dirty-warn='{escape(dirty_warn)}' "
        f"class='badge info'>{other_label}</a></div></nav>"
        f"{flash_html}{body_html}</div>"
        f"<script nonce='{escape(csp_nonce)}'>{UI_JS}</script></body></html>"
    )


def render_login_page(*, strings: UIStrings, csp_nonce: str, error_msg: str = "") -> str:
    err = f"<div class='flash danger'>{escape(error_msg)}</div>" if error_msg else ""
    heading = "Buka Dashboard Lokal" if strings.lang == "id" else "Unlock Local Dashboard"
    desc = (
        "Masukkan token sesi startup dari launcher untuk membuka kontrol lokal."
        if strings.lang == "id"
        else "Enter the startup session token printed by the launcher."
    )
    btn_txt = "Buka Dashboard" if strings.lang == "id" else "Unlock"
    body = (
        f"<div class='card'><h2>{heading}</h2><p>{desc}</p>"
        "<form method='post' action='/session/unlock'>"
        "<label>Session Token</label>"
        "<input type='password' name='session_token' required autocomplete='off'>"
        f"<button type='submit'>{btn_txt}</button></form></div>"
    )
    return _render_layout(
        title="Unlock",
        strings=strings,
        current_path="/",
        csp_nonce=csp_nonce,
        body_html=body,
        flash_html=err,
    )


def _render_runner_card(
    *,
    lang: str,
    csrf_token: str,
    connected_accounts: tuple[tuple[str, str, str, bool], ...],
    runner_status: dict[str, object] | None,
) -> str:
    is_id = lang == "id"
    status = runner_status or {}
    running = bool(status.get("running", False))
    cycles = int(str(status.get("cycles_completed", 0) or 0))
    last_err = str(status.get("last_error") or "")
    title = "Kontrol Mesin Trading (Demo / Live)" if is_id else "Trading Runner (Demo / Live)"
    badge = (
        f"<span id='dtc-runner-badge' class='badge ok'>{'AKTIF' if is_id else 'ACTIVE'}</span>"
        if running
        else f"<span id='dtc-runner-badge' class='badge info'>{'SIAP' if is_id else 'IDLE'}</span>"
    )

    if not connected_accounts:
        no_acc = (
            "Hubungkan minimal 1 API key di menu Hubungkan Bursa untuk menyalakan runner."
            if is_id
            else "Connect at least 1 API key in Connect Exchange to start the runner."
        )
        return (
            f"<div class='card'><div class='chart-head'><h3 style='margin:0'>{title}</h3>"
            f"{badge}</div><p class='hint' style='margin-top:10px'>{no_acc}</p></div>"
        )

    active_exch = str(status.get("exchange_id") or "").strip().lower()
    active_acc = str(status.get("account_id") or "").strip()
    active_ref = f"{active_exch}:{active_acc}" if active_exch and active_acc else ""
    active_sym = str(status.get("symbol") or "BTC/USDT:USDT").strip().upper()
    active_tf = str(status.get("timeframe") or "15m").strip()
    active_rt = str(status.get("runtime_mode") or "")
    active_env = str(status.get("env_mode") or "")
    if active_rt == "SHADOW_DRY_RUN":
        active_mode = "shadow"
    elif active_rt == "LIVE" and active_env in ("demo", "sandbox"):
        active_mode = "demo"
    elif active_rt == "LIVE":
        active_mode = "live"
    else:
        active_mode = "shadow"

    dis = " disabled" if running else ""
    acc_opts = "".join(
        f"<option value='{escape(exch)}:{escape(acc)}'"
        f"{' selected' if f'{exch}:{acc}' == active_ref else ''}>"
        f"{escape(acc)} ({escape(exch)})</option>"
        for acc, exch, _fp, _paused in connected_accounts
    )
    tf_opts = "".join(
        f"<option value='{tf}'{' selected' if tf == active_tf else ''}>{tf}</option>"
        for tf in ("5m", "15m", "1h", "4h")
    )
    mode_opts = (
        f"<option value='shadow'{' selected' if active_mode == 'shadow' else ''}>"
        f"{'SHADOW (Simulasi Data Live, 0 Order)' if is_id else 'SHADOW (Dry Run)'}</option>"
        f"<option value='demo'{' selected' if active_mode == 'demo' else ''}>"
        f"{'DEMO / TESTNET (Eksekusi API Demo)' if is_id else 'DEMO / TESTNET'}</option>"
        f"<option value='live'{' selected' if active_mode == 'live' else ''}>"
        f"{'LIVE MAINNET (Uang Nyata)' if is_id else 'LIVE MAINNET (Real Money)'}</option>"
    )
    btn_start = "Mulai Runner" if is_id else "Start Runner"
    btn_stop = "Hentikan Runner (Safe-Close)" if is_id else "Stop Runner (Safe-Close)"
    conf_lbl = (
        "Konfirmasi sadar risiko eksekusi uang nyata pada LIVE MAINNET"
        if is_id
        else "Confirm real-money LIVE MAINNET execution"
    )
    err_html = (
        f"<p id='dtc-runner-err' class='hint' style='color:#fca5a5'>{escape(last_err)}</p>"
        if last_err
        else "<p id='dtc-runner-err' class='hint' style='color:#fca5a5'></p>"
    )
    info_txt = f"Siklus selesai: {cycles}" if is_id else f"Cycles completed: {cycles}"
    last_step = status.get("last_step")
    if isinstance(last_step, dict):
        ls_sym = str(last_step.get("symbol") or "")
        ls_reg = str(last_step.get("regime") or "")
        ls_act = str(last_step.get("action") or "")
        ls_score = float(str(last_step.get("score") or 0.0))
        ls_filled = int(str(last_step.get("filled_orders") or 0))
        ls_pos = last_step.get("open_positions")
        pos_len = len(ls_pos) if isinstance(ls_pos, list) else 0
        info_txt += (
            f" | {ls_sym} {ls_reg} -> {ls_act} (score {ls_score:.1f}) "
            f"| filled: {ls_filled} | open_pos: {pos_len}"
        )

    if running:
        action_html = (
            f"<form method='post' action='/actions/runner/stop?lang={escape(lang)}' "
            "data-ajax='true' style='margin:0'>"
            f"<input type='hidden' name='csrf_token' value='{escape(csrf_token)}'>"
            f"<button type='submit' class='btn-warn'>{btn_stop}</button></form>"
        )
        form_wrap = (
            "<div class='grid-4' style='margin-bottom:10px'>"
            f"<div><label>{'Akun' if is_id else 'Account'}</label>"
            f"<select{dis}>{acc_opts}</select></div>"
            "<div><label>Symbol</label>"
            f"<input type='text' value='{escape(active_sym)}'{dis}></div>"
            "<div><label>Timeframe</label>"
            f"<select{dis}>{tf_opts}</select></div>"
            f"<div><label>{'Mode Eksekusi' if is_id else 'Execution Mode'}</label>"
            f"<select id='dtc-runner-mode'{dis}>{mode_opts}</select></div></div>"
            f"{action_html}"
        )
    else:
        conf_disp = "flex" if active_mode == "live" else "none"
        form_wrap = (
            f"<form method='post' action='/actions/runner/start?lang={escape(lang)}' "
            "data-ajax='true' class='grid-4' style='margin-bottom:10px'>"
            f"<input type='hidden' name='csrf_token' value='{escape(csrf_token)}'>"
            f"<div><label>{'Akun' if is_id else 'Account'}</label>"
            f"<select name='account_ref'>{acc_opts}</select></div>"
            "<div><label>Symbol</label>"
            f"<input type='text' name='symbol' value='{escape(active_sym)}' required></div>"
            "<div><label>Timeframe</label>"
            f"<select name='timeframe'>{tf_opts}</select></div>"
            f"<div><label>{'Mode Eksekusi' if is_id else 'Execution Mode'}</label>"
            f"<select id='dtc-runner-mode' name='runner_mode'>{mode_opts}</select></div>"
            "<div style='grid-column:1 / -1'>"
            f"<label id='dtc-runner-mainnet-wrap' class='check-row' style='display:{conf_disp}'>"
            "<input type='checkbox' name='confirm_mainnet_live' value='1'> "
            f"<span>{conf_lbl}</span></label>"
            "<div style='display:flex;gap:10px;flex-wrap:wrap;margin-top:8px'>"
            f"<button type='submit' class='btn-ok'>{btn_start}</button></div></div></form>"
        )

    return (
        f"<div class='card'><div class='chart-head'><h3 style='margin:0'>{title}</h3>"
        f"{badge}</div>"
        f"<p id='dtc-runner-summary' class='hint' style='margin-top:8px'>{escape(info_txt)}</p>"
        f"{err_html}{form_wrap}</div>"
    )


def render_dashboard_page(
    *,
    strings: UIStrings,
    csrf_token: str,
    csp_nonce: str,
    mode_label: str,
    safe_to_close: bool,
    active_entry_orders: int,
    open_positions_count: int,
    entries_paused: bool,
    global_tripped: bool,
    connected_accounts: tuple[tuple[str, str, str, bool], ...],
    audit_counts: dict[str, int],
    selected_risk_summary: str,
    open_positions: tuple[tuple[str, str, str, str, str], ...] = (),
    recent_trades: tuple[ExecutionTelemetry, ...] = (),
    hud_html: str = "",
    runner_status: dict[str, object] | None = None,
    flash_msg: str = "",
    flash_ok: bool = True,
) -> str:
    lang = escape(strings.lang)
    is_id = strings.lang == "id"
    flash = (
        f"<div class='flash {'ok' if flash_ok else 'danger'}'>{escape(flash_msg)}</div>"
        if flash_msg
        else ""
    )
    safe_cls = "ok" if safe_to_close else "danger"
    safe_title = strings.safe_close_title if safe_to_close else strings.unsafe_close_title
    engine_active = (not global_tripped) and (not entries_paused)
    status_badge = (
        f"<span class='badge ok'>{escape(strings.status_normal)}</span>"
        if engine_active
        else (
            f"<span class='badge danger'>{escape(strings.status_tripped)}</span>"
            if global_tripped
            else f"<span class='badge warn'>{'DIJEDA' if is_id else 'PAUSED'}</span>"
        )
    )
    pause_action = "/actions/resume" if entries_paused else "/actions/pause"
    pause_label = strings.resume_entries_button if entries_paused else strings.pause_entries_button

    reset_kill_html = ""
    if global_tripped:
        reset_lbl = "Reset Kill-Switch"
        reset_conf = (
            "Reset Kill-Switch dan izinkan entry baru?"
            if is_id
            else "Reset Kill-Switch and allow new entries?"
        )
        reset_kill_html = (
            f"<form method='post' action='/actions/kill-switch/reset?lang={lang}' "
            f"data-ajax='true' data-confirm='{escape(reset_conf)}'>"
            f"<input type='hidden' name='csrf_token' value='{escape(csrf_token)}'>"
            "<input type='hidden' name='confirmation' value='CONFIRM_RESET'>"
            f"<button type='submit' class='btn-ok'>{reset_lbl}</button></form>"
        )

    stats_line = (
        f"Order entry aktif: <strong>{active_entry_orders}</strong> | "
        f"Posisi terbuka: <strong>{open_positions_count}</strong> | "
        f"Riwayat eksekusi: <strong>{audit_counts.get('execution_telemetry', 0)}</strong>"
        if is_id
        else f"Active entry orders: <strong>{active_entry_orders}</strong> | "
        f"Open positions: <strong>{open_positions_count}</strong> | "
        f"Recorded executions: <strong>{audit_counts.get('execution_telemetry', 0)}</strong>"
    )
    mode_hint = (
        "Catatan: Mode SHADOW/UI hanya memantau & simulasi; gunakan Kontrol Mesin Trading "
        "di bawah untuk menjalankan loop Demo/Sandbox atau Live."
        if is_id
        else "Note: SHADOW/UI mode monitors safely; use Trading Runner below for Demo or Live."
    )

    stepper_html = ""
    if not connected_accounts:
        stepper_html = (
            f"<div class='card'><h3>{escape(strings.starter_title)}</h3>"
            "<div class='stepper'>"
            f"<a class='step-item' href='/risk?lang={lang}'>{escape(strings.starter_step_1)}</a>"
            "<a class='step-item' "
            f"href='/backtest?lang={lang}'>{escape(strings.starter_step_2)}</a>"
            "<a class='step-item' "
            f"href='/onboarding?lang={lang}'>{escape(strings.starter_step_3)}</a>"
            "</div></div>"
        )

    th_acc = "Akun" if is_id else "Account"
    th_ex = "Bursa" if is_id else "Exchange"
    th_act = "Kontrol" if is_id else "Control"
    acc_rows_list: list[str] = []
    for acc, exch, fp, is_acc_paused in connected_accounts:
        acc_badge = (
            f"<span class='badge warn'>{'NONAKTIF' if is_id else 'PAUSED'}</span>"
            if is_acc_paused
            else f"<span class='badge ok'>{'AKTIF' if is_id else 'ACTIVE'}</span>"
        )
        btn_cls = "btn-ok" if is_acc_paused else "btn-warn"
        btn_txt = (
            ("Aktifkan" if is_id else "Enable")
            if is_acc_paused
            else ("Matikan" if is_id else "Pause")
        )
        del_txt = "Hapus" if is_id else "Delete"
        del_conf = (
            f"Cabut & hapus API {acc} ({exch})?"
            if is_id
            else f"Revoke and delete API {acc} ({exch})?"
        )
        tog_url = f"/actions/accounts/{escape(exch)}/{escape(acc)}/toggle?lang={lang}"
        del_url = f"/actions/accounts/{escape(exch)}/{escape(acc)}/delete?lang={lang}"
        acc_rows_list.append(
            f"<tr><td>{escape(acc)}</td><td>{escape(exch)}</td>"
            f"<td><code>{escape(fp)}</code></td><td>{acc_badge}</td>"
            "<td><div style='display:flex;gap:6px;flex-wrap:wrap'>"
            f"<form method='post' action='{tog_url}' data-ajax='true' style='margin:0'>"
            f"<input type='hidden' name='csrf_token' value='{escape(csrf_token)}'>"
            f"<button type='submit' class='btn-sm {btn_cls}'>{btn_txt}</button></form>"
            f"<form method='post' action='{del_url}' data-ajax='true' "
            f"data-confirm='{escape(del_conf)}' style='margin:0'>"
            f"<input type='hidden' name='csrf_token' value='{escape(csrf_token)}'>"
            f"<button type='submit' class='btn-sm btn-danger'>{del_txt}</button></form>"
            "</div></td></tr>"
        )
    acc_rows = "".join(acc_rows_list) or (
        f"<tr><td colspan='5'>{escape(strings.no_accounts_msg)}</td></tr>"
    )

    pos_title = "Posisi / Trade Aktif" if is_id else "Open Trades / Positions"
    pos_empty = "Belum ada posisi terbuka saat ini." if is_id else "No open trades at the moment."
    pos_rows = "".join(
        f"<tr><td>{escape(sym)}</td><td>{escape(side)}</td><td>{escape(qty)}</td>"
        f"<td>${escape(entry)}</td>"
        f"<td><span class='badge {'danger' if sl_info == 'NO SL' else 'ok'}'>"
        f"{escape(sl_info)}</span></td></tr>"
        for sym, side, qty, entry, sl_info in open_positions
    ) or f"<tr><td colspan='5'>{pos_empty}</td></tr>"

    hist_title = "Riwayat Trade / Eksekusi Terbaru" if is_id else "Recent Trade History"
    hist_empty = "Belum ada riwayat trade tercatat." if is_id else "No recorded trades yet."
    th_note = "Alasan" if is_id else "Note"
    hist_rows_list: list[str] = []
    for t in recent_trades:
        if t.filled_quantity <= Decimal(0):
            sl_badge = "<span class='badge info'>-</span>"
        elif t.sl_protected:
            sl_badge = f"<span class='badge ok'>{'YA' if is_id else 'YES'}</span>"
        else:
            sl_badge = f"<span class='badge danger'>{'CEK' if is_id else 'CHECK'}</span>"
        px_txt = "" if t.avg_fill_price is None else f"${t.avg_fill_price}"
        note_short = escape((t.note or "").strip()[:70])
        hist_rows_list.append(
            f"<tr><td>{escape(t.recorded_at.strftime('%Y-%m-%d %H:%M'))}</td>"
            f"<td>{escape(t.account_id)}</td><td>{escape(t.symbol)}</td>"
            f"<td>{escape(t.side.value)}</td><td>{escape(t.outcome.value)}</td>"
            f"<td>{t.filled_quantity}</td><td>{escape(px_txt)}</td>"
            f"<td>${t.estimated_fee_usdt:.4f}</td><td>{sl_badge}</td>"
            f"<td class='hint' style='white-space:normal;max-width:260px'>{note_short}</td></tr>"
        )
    hist_rows = "".join(hist_rows_list) or f"<tr><td colspan='10'>{hist_empty}</td></tr>"

    modal_html = (
        "<div id='dtc-kill-modal' class='modal-bg' role='dialog' aria-modal='true'>"
        "<div class='modal-card'>"
        f"<h3 style='margin-top:0'>{escape(strings.kill_modal_title)}</h3>"
        f"<p>{escape(strings.kill_modal_body)}</p>"
        "<div style='display:flex;gap:10px;justify-content:flex-end;flex-wrap:wrap'>"
        "<button type='button' id='btn-cancel-kill' class='btn-ghost'>"
        f"{escape(strings.cancel_label)}</button>"
        f"<form id='form-kill-confirm' method='post' action='/actions/kill-switch?lang={lang}'>"
        f"<input type='hidden' name='csrf_token' value='{escape(csrf_token)}'>"
        "<input type='hidden' name='confirmation' value='CONFIRM_KILL'>"
        f"<button type='submit' class='btn-danger'>{escape(strings.kill_modal_confirm)}</button>"
        "</form></div></div></div>"
    )
    runner_card = _render_runner_card(
        lang=strings.lang,
        csrf_token=csrf_token,
        connected_accounts=connected_accounts,
        runner_status=runner_status,
    )

    body = (
        f"<div class='card'><div class='badge {safe_cls}'>{escape(safe_title)}</div>"
        f" <span class='badge info'>{escape(mode_label)}</span> {status_badge}"
        f"<p>{stats_line}</p><p>{escape(selected_risk_summary)}</p>"
        f"<p class='hint'>{mode_hint}</p>"
        "<div style='display:flex;gap:10px;flex-wrap:wrap'>"
        f"<form method='post' action='{pause_action}?lang={lang}' data-ajax='true'>"
        f"<input type='hidden' name='csrf_token' value='{escape(csrf_token)}'>"
        f"<button type='submit' class='btn-warn'>{escape(pause_label)}</button></form>"
        "<button type='button' id='btn-open-kill-modal' class='btn-danger'>"
        f"{escape(strings.kill_switch_button)}</button>{reset_kill_html}</div></div>"
        f"{stepper_html}{runner_card}{hud_html}"
        f"<div class='card'><h3>{escape(strings.connected_accounts_title)} "
        f"{_tooltip(strings.connected_accounts_tip)}</h3>"
        "<div class='table-scroll'><table><thead><tr>"
        f"<th>{th_acc}</th><th>{th_ex}</th><th>Fingerprint</th>"
        f"<th>Status</th><th>{th_act}</th></tr></thead>"
        f"<tbody>{acc_rows}</tbody></table></div></div>"
        f"<div class='card'><h3>{pos_title}</h3>"
        "<div class='table-scroll'><table><thead><tr>"
        "<th>Symbol</th><th>Side</th><th>Qty</th><th>Entry</th><th>Stop-Loss</th>"
        f"</tr></thead><tbody>{pos_rows}</tbody></table></div></div>"
        f"<div class='card'><h3>{hist_title}</h3>"
        "<div class='table-scroll'><table><thead><tr>"
        "<th>UTC</th><th>Account</th><th>Symbol</th><th>Side</th><th>Outcome</th>"
        f"<th>Filled</th><th>Price</th><th>Fee</th><th>SL</th><th>{th_note}</th>"
        f"</tr></thead><tbody>{hist_rows}</tbody></table></div></div>{modal_html}"
    )
    return _render_layout(
        title=strings.nav_dashboard,
        strings=strings,
        current_path="/",
        csp_nonce=csp_nonce,
        body_html=body,
        flash_html=flash,
    )


def _auth_hint_text(scheme: AuthScheme, lang: str) -> str:
    hints_id = {
        AuthScheme.ED25519: "ED25519: Disarankan (kunci asimetris modern, cepat & aman).",
        AuthScheme.HMAC_SHA256: "HMAC_SHA256: Standar klasik (gunakan API Key + Secret).",
        AuthScheme.RSA: "RSA: Kunci privat PEM minimal 2048-bit.",
        AuthScheme.CDP_JWT: "CDP_JWT: Bundle JSON Coinbase Developer Platform.",
    }
    hints_en = {
        AuthScheme.ED25519: "ED25519: Recommended modern asymmetric key.",
        AuthScheme.HMAC_SHA256: "HMAC_SHA256: Classic API Key + Secret pair.",
        AuthScheme.RSA: "RSA: Unencrypted PEM private key >= 2048 bits.",
        AuthScheme.CDP_JWT: "CDP_JWT: Coinbase Developer Platform JSON bundle.",
    }
    return hints_id[scheme] if lang == "id" else hints_en[scheme]


def render_onboarding_page(
    *,
    strings: UIStrings,
    csrf_token: str,
    csp_nonce: str,
    venues: tuple[VenueCapabilityProfile, ...],
    selected_exchange: str,
    public_ip: str,
    flash_msg: str = "",
    flash_ok: bool = True,
) -> str:
    lang = escape(strings.lang)
    is_id = strings.lang == "id"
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
    clean_ip = public_ip.split(" ", maxsplit=1)[0]
    venues_json = json.dumps(
        {
            v.exchange_id: {
                "display_name": v.display_name,
                "checklist": list(v.onboarding_checklist),
                "recommended_auth": v.recommended_auth_scheme.value,
                "auth_hint": _auth_hint_text(v.recommended_auth_scheme, strings.lang),
                "requires_passphrase": v.requires_passphrase,
            }
            for v in venues
        }
    ).replace("</", "<\\/")

    checklist_items = "".join(
        f"<li>{escape(item)}</li>" for item in active_venue.onboarding_checklist
    )
    title = "Hubungkan Bursa (3 Langkah Aman)" if is_id else "Connect Exchange (3 Safe Steps)"
    ip_lbl = "IPv4 Publik Laptop Saat Ini:" if is_id else "Current Laptop Public IPv4:"
    lbl_ex = "1. Pilih Bursa" if is_id else "1. Select Exchange"
    lbl_env = "Mode Lingkungan API" if is_id else "API Environment Mode"
    env_opts = (
        "<option value='mainnet' selected>"
        f"{'Mainnet (Akun Real)' if is_id else 'Mainnet (Real Account)'}</option>"
        "<option value='demo'>"
        f"{'Demo Trading (Bybit Demo / Binance Demo)' if is_id else 'Demo Trading'}</option>"
        "<option value='sandbox'>"
        f"{'Testnet / Sandbox (OKX Demo / Testnet)' if is_id else 'Testnet / Sandbox'}</option>"
    )
    env_hint = (
        "Pilih Demo Trading bila kunci dibuat dari menu Demo Trading (mis. Bybit Demo)."
        if is_id
        else "Select Demo Trading if the key was generated inside Demo Trading (e.g. Bybit Demo)."
    )
    lbl_acc = "2. Nama Akun Lokal (unik per bursa)" if is_id else "2. Local Account Name"
    lbl_auth = "3. Skema Kunci" if is_id else "3. Key Auth Type"
    lbl_sec = "API Secret / Private Key"
    lbl_pass = "Passphrase API (Wajib untuk OKX)" if is_id else "API Passphrase (Required for OKX)"
    lbl_verify = (
        "Verifikasi kunci asli ke server bursa (tolak key palsu)"
        if is_id
        else "Verify real key against exchange API (reject dummy keys)"
    )
    btn_save = "Validasi & Simpan Terenkripsi" if is_id else "Validate & Save Encrypted"
    btn_exp = "Coba Dulu Tanpa API Key (Mode Jelajah)" if is_id else "Try Without API Key (Explore)"
    pass_display = "block" if active_venue.requires_passphrase else "none"

    body = (
        f"<script id='dtc-venues-json' type='application/json'>{venues_json}</script>"
        f"<div class='card'><h2>{title}</h2>"
        f"<p>{ip_lbl} <code id='dtc-public-ip' data-ip='{escape(clean_ip)}' "
        f"class='badge info'>{escape(public_ip)}</code> "
        f"<button type='button' id='btn-copy-ip' class='btn-sm btn-ghost' "
        f"data-copied='{escape(strings.copied_label)}'>{escape(strings.copy_ip_btn)}</button></p>"
        f"<h4>Checklist <span id='onboarding-guide-title'>{escape(active_venue.display_name)}"
        f"</span>:</h4><ul id='onboarding-checklist'>{checklist_items}</ul>"
        f"<form method='post' action='/onboarding/validate?lang={lang}' data-ajax='true'>"
        f"<input type='hidden' name='csrf_token' value='{escape(csrf_token)}'>"
        f"<label>{lbl_ex}</label>"
        f"<select id='onboarding-exchange-select' name='exchange_id'>{options}</select>"
        f"<label>{lbl_env}</label>"
        f"<select id='onboarding-env-select' name='env_mode'>{env_opts}</select>"
        f"<p class='hint'>{env_hint}</p>"
        f"<label>{lbl_acc}</label>"
        "<input type='text' name='account_id' value='laptop_main' required>"
        f"<label>{lbl_auth}</label>"
        "<select id='onboarding-auth-select' name='auth_scheme'>"
        "<option value='HMAC_SHA256'>HMAC_SHA256</option>"
        "<option value='ED25519'>ED25519</option>"
        "<option value='RSA'>RSA</option>"
        "<option value='CDP_JWT'>CDP_JWT</option></select>"
        f"<p id='onboarding-auth-hint' style='font-size:13px;color:#93c5fd;margin-top:-6px'></p>"
        "<label>API Key</label><input type='password' name='api_key' required autocomplete='off'>"
        f"<label>{lbl_sec}</label>"
        "<textarea name='api_secret' rows='3' required></textarea>"
        f"<div id='onboarding-passphrase-wrap' style='display:{pass_display}'>"
        f"<label>{lbl_pass}</label>"
        "<input type='password' name='passphrase' autocomplete='off'></div>"
        "<label class='check-row'><input type='checkbox' name='verify_live' value='1' checked> "
        f"<span>{lbl_verify}</span></label>"
        "<label class='check-row'><input type='checkbox' name='can_read' value='1' checked> "
        f"{'Izin Read aktif' if is_id else 'Read permission enabled'}</label>"
        "<label class='check-row'>"
        "<input type='checkbox' name='can_trade_futures' value='1' checked> "
        f"{'Izin Futures Trade aktif' if is_id else 'Futures Trade enabled'}</label>"
        "<label class='check-row'><input type='checkbox' name='can_withdraw' value='1'> "
        f"{'Izin Withdraw aktif (dilarang)' if is_id else 'Withdraw enabled (forbidden)'}</label>"
        "<label class='check-row'><input type='checkbox' name='ip_restricted' value='1' checked> "
        f"{'IP Whitelist aktif' if is_id else 'IP Whitelist enabled'}</label><br>"
        f"<button type='submit' class='btn-ok'>{btn_save}</button></form>"
        f"<hr><form method='post' action='/actions/explore-mode?lang={lang}'>"
        f"<input type='hidden' name='csrf_token' value='{escape(csrf_token)}'>"
        f"<button type='submit'>{btn_exp}</button></form></div>"
    )
    return _render_layout(
        title=strings.nav_onboarding,
        strings=strings,
        current_path="/onboarding",
        csp_nonce=csp_nonce,
        body_html=body,
        flash_html=flash,
    )


def render_risk_page(
    *,
    strings: UIStrings,
    csrf_token: str,
    csp_nonce: str,
    presets: tuple[RiskPresetSpec, ...],
    preview: RiskPreviewResult,
    flash_msg: str = "",
    flash_ok: bool = True,
) -> str:
    lang = escape(strings.lang)
    is_id = strings.lang == "id"
    flash = (
        f"<div class='flash {'ok' if flash_ok else 'danger'}'>{escape(flash_msg)}</div>"
        if flash_msg
        else ""
    )
    active_lbl = "Aktif" if is_id else "Active"
    preset_cards = ""
    for p in presets:
        pct_num = (p.risk_per_trade_pct * Decimal(100)).normalize()
        selected = (
            " selected"
            if p.risk_per_trade_pct == preview.risk_per_trade_pct
            and p.max_leverage == preview.max_leverage
            else ""
        )
        lbl = p.label_id if is_id else p.label_en
        desc = p.description_id if is_id else p.description_en
        preset_cards += (
            f"<div class='preset-card{selected}' data-pct='{pct_num}' data-lev='{p.max_leverage}'>"
            f"<span class='preset-badge'>{active_lbl}</span>"
            f"<h4 style='margin:0 0 6px'>{escape(lbl)}</h4><p style='margin:0'>{escape(desc)}</p>"
            "</div>"
        )

    summary_txt = preview.human_summary_id if is_id else preview.human_summary_en
    warn_cls = (
        "danger"
        if preview.warning_level.value == "HIGH_LEVERAGE_CONFIRM_REQUIRED"
        else ("warn" if preview.warning_level.value == "CAUTION" else "ok")
    )
    eq_val = escape(str(preview.equity_usdt))
    pct_val = escape(str(preview.risk_pct_display))
    lev_val = escape(str(preview.max_leverage))
    high_disp = "flex" if preview.requires_explicit_confirmation else "none"

    heading = "Kalkulator Risiko Nyata (USDT & Rupiah)" if is_id else "Risk Calculator (USDT & IDR)"
    lbl_eq = "Modal Sesi (USDT)" if is_id else "Session Equity (USDT)"
    lbl_rp = "Risiko per Trade (% — maks 10%)" if is_id else "Risk per Trade (% — max 10%)"
    rp_note = (
        "Risiko di atas 2% meningkatkan fluktuasi; di atas 3% wajib centang konfirmasi."
        if is_id
        else "Risk above 2% increases drawdown; above 3% requires explicit confirmation."
    )
    lbl_lev = "Batas Leverage Maksimum (1 - 25x)" if is_id else "Max Leverage Cap (1 - 25x)"
    lev_note = (
        "Leverage di atas 3x meningkatkan risiko; di atas 5x wajib centang konfirmasi."
        if is_id
        else "Leverage above 3x increases risk; above 5x requires explicit confirmation."
    )
    lbl_conf = (
        "Saya sadar risiko rugi besar/likuidasi jika leverage > 5x atau risiko > 3%"
        if is_id
        else "I understand high loss/liquidation risk for leverage > 5x or risk > 3%"
    )
    btn_txt = "Hitung & Terapkan Risiko" if is_id else "Calculate & Apply Risk"

    body = (
        f"<div class='preset-grid'>{preset_cards}</div>"
        f"<div class='card'><h3>{heading}</h3>"
        f"<div id='risk-preview-banner' class='flash {warn_cls}'>{escape(summary_txt)}</div>"
        f"<form method='post' action='/risk/preview?lang={lang}' data-ajax='true'>"
        f"<input type='hidden' name='csrf_token' value='{escape(csrf_token)}'>"
        f"<label>{lbl_eq}</label>"
        f"<input id='risk-equity-input' type='text' name='equity_usdt' value='{eq_val}' required>"
        f"<label>{lbl_rp}</label>"
        f"<input id='risk-pct-input' type='text' name='risk_pct_display' value='{pct_val}' required>"
        f"<p class='hint'>{rp_note}</p>"
        "<div class='quick-row'>"
        "<button type='button' class='btn-sm btn-ghost quick-pct-btn' data-val='0.25'>0.25%</button>"
        "<button type='button' class='btn-sm btn-ghost quick-pct-btn' data-val='0.5'>0.5%</button>"
        "<button type='button' class='btn-sm btn-ghost quick-pct-btn' data-val='1'>1%</button>"
        "<button type='button' class='btn-sm btn-ghost quick-pct-btn' data-val='2'>2%</button>"
        "<button type='button' class='btn-sm btn-warn quick-pct-btn' data-val='3'>3%</button>"
        "<button type='button' class='btn-sm btn-danger quick-pct-btn' data-val='5'>5%</button>"
        "<button type='button' class='btn-sm btn-danger quick-pct-btn' data-val='10'>10%</button>"
        "</div>"
        f"<label>{lbl_lev}</label>"
        f"<input id='risk-lev-input' type='text' name='max_leverage' value='{lev_val}' required>"
        f"<p class='hint'>{lev_note}</p>"
        "<div class='quick-row'>"
        "<button type='button' class='btn-sm btn-ghost quick-lev-btn' data-val='2'>2x</button>"
        "<button type='button' class='btn-sm btn-ghost quick-lev-btn' data-val='3'>3x</button>"
        "<button type='button' class='btn-sm btn-ghost quick-lev-btn' data-val='5'>5x</button>"
        "<button type='button' class='btn-sm btn-warn quick-lev-btn' data-val='10'>10x</button>"
        "<button type='button' class='btn-sm btn-danger quick-lev-btn' data-val='20'>20x</button>"
        "<button type='button' class='btn-sm btn-danger quick-lev-btn' data-val='25'>25x</button>"
        "</div>"
        f"<label id='risk-high-lev-wrap' class='check-row' style='display:{high_disp}'>"
        "<input type='checkbox' name='confirm_high_leverage' value='1'> "
        f"<span>{lbl_conf}</span></label><br>"
        f"<button type='submit' class='btn-ok'>{btn_txt}</button></form></div>"
    )
    return _render_layout(
        title=strings.nav_risk,
        strings=strings,
        current_path="/risk",
        csp_nonce=csp_nonce,
        body_html=body,
        flash_html=flash,
    )


def render_fees_page(
    *,
    strings: UIStrings,
    csp_nonce: str,
    comparisons: tuple[VenueFeeComparison, ...],
) -> str:
    is_id = strings.lang == "id"
    bps_tip = (
        "100 bps = 1%. Jadi 4.00 bps = 0.04% (sekitar Rp400 per transaksi Rp1.000.000)."
        if is_id
        else "100 bps = 1%. So 4.00 bps = 0.04% (~$0.40 per $1,000 traded)."
    )
    rows = "".join(
        f"<tr><td>{escape(c.display_name)}</td>"
        f"<td>{'CEX' if c.is_cex else 'Benchmark'}</td>"
        f"<td>{c.entry_fee_rate * Decimal(100):.4f}%</td>"
        f"<td>{c.exit_fee_rate * Decimal(100):.4f}%</td>"
        f"<td>{c.round_trip_fee_bps:.2f} bps</td>"
        f"<td>{c.funding_interval_hours}h</td></tr>"
        for c in comparisons
    )
    heading = (
        "Perbandingan Biaya Maker-First Antar Platform"
        if is_id
        else "Maker-First Platform Fee Comparison"
    )
    note = (
        "Order limit (postOnly) memangkas biaya hingga 60-70% dibanding Market order. "
        "Diskon Bybit MNT tidak berlaku untuk API bot."
        if is_id
        else "Resting postOnly orders cut costs 60-70% vs Taker orders. "
        "Bybit MNT discounts do not apply to API orders."
    )
    th_t = "Tipe" if is_id else "Type"
    th_rt = f"Total Round-Trip {_tooltip(bps_tip)}"
    body = (
        f"<div class='card'><h2>{heading}</h2><p>{note}</p>"
        f"<div class='table-scroll'><table><thead><tr><th>Platform</th><th>{th_t}</th>"
        f"<th>Entry</th><th>Exit</th><th>{th_rt}</th><th>Funding</th></tr></thead>"
        f"<tbody>{rows}</tbody></table></div></div>"
    )
    return _render_layout(
        title=strings.nav_fees,
        strings=strings,
        current_path="/fees",
        csp_nonce=csp_nonce,
        body_html=body,
    )


def render_explore_page(
    *,
    strings: UIStrings,
    csp_nonce: str,
    venues: tuple[VenueCapabilityProfile, ...],
) -> str:
    is_id = strings.lang == "id"
    dev_lbl = "Detail Teknis (Untuk Developer)" if is_id else "Technical Details (For Developers)"
    intro_title = (
        "Apa itu Mode Jelajah? (Panduan Pemula)"
        if is_id
        else "What is Explore Mode? (Beginner Guide)"
    )
    intro_desc = (
        "Mode Jelajah adalah ruang aman untuk belajar dan mencoba Dandelion Trade Core "
        "tanpa memasukkan API key dan tanpa risiko kehilangan uang. Semua aturan berjalan "
        "dengan matematika deterministik — tanpa tebak-tebakan AI generatif."
        if is_id
        else "Explore Mode is a safe sandbox to learn Dandelion Trade Core with zero API keys "
        "and zero financial risk. Everything runs on explicit math — no generative AI."
    )
    m1_t = "Belajar & Simulasi" if is_id else "Learn & Simulate"
    m1_d = (
        "Tidak butuh API key. Uji kalkulator risiko & Backtest Lab."
        if is_id
        else "No key needed. Test risk calculator & Backtest Lab."
    )
    m2_t = "Simulasi Data Live" if is_id else "Live-Data Simulation"
    m2_d = (
        "Membaca harga nyata tanpa mengirim order uang sungguhan."
        if is_id
        else "Reads live prices without sending real-money orders."
    )
    m3_t = "Eksekusi Terproteksi" if is_id else "Protected Live Trading"
    m3_d = (
        "Order limit + Stop-Loss otomatis di server bursa & tombol darurat."
        if is_id
        else "Limit orders + exchange Stop-Loss & emergency kill-switch."
    )
    modes_html = (
        "<div class='grid'>"
        f"<div class='card'><span class='badge info'>1. EXPLORE</span>"
        f"<h4>{m1_t}</h4><p>{m1_d}</p></div>"
        f"<div class='card'><span class='badge warn'>2. SHADOW</span>"
        f"<h4>{m2_t}</h4><p>{m2_d}</p></div>"
        f"<div class='card'><span class='badge ok'>3. LIVE</span>"
        f"<h4>{m3_t}</h4><p>{m3_d}</p></div>"
        "</div>"
    )
    cards = "".join(
        f"<div class='card'><h4 style='margin-top:0'>{escape(v.display_name)}</h4>"
        f"<p>{'Mode wajib' if is_id else 'Required'}: <code>One-Way Mode</code> | "
        f"Auth: <code>{escape(v.recommended_auth_scheme.value)}</code></p>"
        "<ul style='margin-bottom:12px'>"
        f"{''.join(f'<li>{escape(c)}</li>' for c in v.onboarding_checklist[:2])}</ul>"
        f"<details class='dev-details'><summary>{dev_lbl}</summary>"
        f"<p>Cluster: <code>{escape(v.region_cluster)}</code></p>"
        f"<ul>{''.join(f'<li>{escape(n)}</li>' for n in v.api_quirk_notes)}</ul>"
        "</details></div>"
        for v in venues
    )
    body = (
        f"<div class='card'><h2>{intro_title}</h2><p>{intro_desc}</p>"
        f"<a class='btn btn-ok' href='/risk?lang={escape(strings.lang)}'>"
        f"{'Mulai Coba Kalkulator Risiko' if is_id else 'Try Risk Calculator'}</a></div>"
        f"{modes_html}<div class='grid'>{cards}</div>"
    )
    return _render_layout(
        title=strings.nav_explore,
        strings=strings,
        current_path="/explore",
        csp_nonce=csp_nonce,
        body_html=body,
    )
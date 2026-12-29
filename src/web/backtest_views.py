from decimal import Decimal
from html import escape

from pydantic import BaseModel, ConfigDict

from src.backtest.models import WFOResult
from src.fees.fee_registry import ExecutionRole, VenueFeeRegistry
from src.web.risk_presets import UIStrings
from src.web.templates import _render_layout, _tooltip


class SmartVenueHint(BaseModel):
    """Lowest-cost execution-enabled CEX venue recommendation for a wave."""

    model_config = ConfigDict(frozen=True)

    exchange_id: str
    display_name: str
    round_trip_fee_bps: Decimal
    funding_rate_bps: Decimal
    effective_cost_bps: Decimal
    reason_id: str
    reason_en: str


def compute_smart_venue_hint(
    fee_registry: VenueFeeRegistry,
    *,
    symbol: str | None = None,
    entry_role: ExecutionRole = ExecutionRole.MAKER,
    exit_role: ExecutionRole = ExecutionRole.MAKER,
    funding_rates_by_venue: dict[str, Decimal] | None = None,
) -> SmartVenueHint:
    """Rank execution-enabled CEX venues by maker/taker round-trip fee plus positive funding drag."""
    comparisons = fee_registry.compare_execution_venues(
        symbol=symbol,
        entry_role=entry_role,
        exit_role=exit_role,
        only_execution_enabled=True,
        is_api_order=True,
    )
    funding_map = funding_rates_by_venue or {}
    ranked: list[tuple[Decimal, str, str, Decimal, Decimal]] = []
    for item in comparisons:
        raw_fund = funding_map.get(item.exchange_id, Decimal(0))
        fund_bps = max(Decimal(0), raw_fund) * Decimal(10_000)
        eff_bps = item.round_trip_fee_bps + fund_bps
        ranked.append(
            (eff_bps, item.exchange_id, item.display_name, item.round_trip_fee_bps, fund_bps)
        )

    ranked.sort(key=lambda row: (row[0], row[1]))
    eff_bps, exch_id, display_name, fee_bps, fund_bps = ranked[0]
    return SmartVenueHint(
        exchange_id=exch_id,
        display_name=display_name,
        round_trip_fee_bps=fee_bps,
        funding_rate_bps=fund_bps,
        effective_cost_bps=eff_bps,
        reason_id=(
            f"Rekomendasi termurah: {display_name} "
            f"(fee {fee_bps:.2f} bps + funding drag {fund_bps:.2f} bps = {eff_bps:.2f} bps)."
        ),
        reason_en=(
            f"Lowest-cost venue: {display_name} "
            f"(fee {fee_bps:.2f} bps + funding drag {fund_bps:.2f} bps = {eff_bps:.2f} bps)."
        ),
    )


def render_backtest_page(
    *,
    strings: UIStrings,
    csrf_token: str,
    csp_nonce: str,
    venue_hint: SmartVenueHint,
    wfo_result: WFOResult | None = None,
    last_csv_text: str = "",
    flash_msg: str = "",
    flash_ok: bool = True,
) -> str:
    """Render XSS-safe Walk-Forward Backtest Lab and Smart Venue Hint view."""
    lang = escape(strings.lang)
    is_id = strings.lang == "id"
    flash = (
        f"<div class='flash {'ok' if flash_ok else 'danger'}'>{escape(flash_msg)}</div>"
        if flash_msg
        else ""
    )
    hint_text = venue_hint.reason_id if is_id else venue_hint.reason_en

    result_html = ""
    if wfo_result is not None:
        m = wfo_result.aggregated_oos_metrics
        verdict_cls = "danger" if wfo_result.is_overfit else "ok"
        verdict_lbl = (
            ("OVERFIT / DITOLAK" if is_id else "OVERFIT / REJECTED")
            if wfo_result.is_overfit
            else ("LULUS GERBANG ILMIAH" if is_id else "PASSED VALIDATION")
        )
        ladder_rows = "".join(
            f"<tr><td>{escape(t.tier_name)}</td><td>{t.round_trip_fee_bps} bps</td>"
            f"<td>{t.slippage_bps} bps</td><td>${t.net_profit_usdt:.2f}</td>"
            f"<td>{('YA' if is_id else 'YES') if t.profitable else ('TIDAK' if is_id else 'NO')}"
            "</td></tr>"
            for t in wfo_result.cost_stress_ladder
        )
        wfe_txt = "N/A" if wfo_result.mean_wfe is None else f"{wfo_result.mean_wfe:.2f}"
        dsr_txt = (
            "N/A"
            if wfo_result.deflated_sharpe_ratio is None
            else f"{wfo_result.deflated_sharpe_ratio:.4f}"
        )
        result_html = (
            f"<div class='card'><span class='badge {verdict_cls}'>{verdict_lbl}</span>"
            f"<p><strong>{escape(wfo_result.verdict_notes)}</strong></p>"
            f"<p>OOS Profit: <strong>${m.net_profit_usdt:.2f}</strong> | "
            f"Trades: <strong>{m.total_trades}</strong> | "
            f"Max DD: <strong>{m.max_drawdown_pct:.2f}%</strong> | "
            f"WFE: <strong>{wfe_txt}</strong> | DSR: <strong>{dsr_txt}</strong></p>"
            "<div class='table-scroll'><table><thead><tr><th>Tier</th><th>Fee RT</th>"
            f"<th>Slip</th><th>Net Profit</th><th>{'Untung?' if is_id else 'Profit?'}</th>"
            f"</tr></thead><tbody>{ladder_rows}</tbody></table></div></div>"
        )

    tip_train = (
        "Jumlah candle masa lalu untuk melatih/memilih aturan terbaik."
        if is_id
        else "Past bars used to optimize parameters."
    )
    tip_gap = (
        "Jeda pemisah agar data latih tidak bocor ke data uji."
        if is_id
        else "Isolation buffer preventing data leakage between train and test."
    )
    tip_test = (
        "Jumlah candle baru untuk menguji apakah strategi benar-benar bekerja."
        if is_id
        else "Out-of-sample bars used to evaluate real performance."
    )
    tip_seal = (
        "Data terbaru yang dikunci rapat untuk ujian akhir."
        if is_id
        else "Final holdout bars kept untouched until final verification."
    )
    heading = "Lab Backtest Walk-Forward (CSV)" if is_id else "Walk-Forward Backtest Lab (CSV)"
    guide_title = (
        "Apa itu CSV Backtest & Cara Mendapatkannya?"
        if is_id
        else "What is Backtest CSV & Where to Get It?"
    )
    guide_items = (
        "<li><strong>Paling Mudah:</strong> Klik tombol <em>Muat Data Contoh (120 bar 1H)</em> "
        "di bawah untuk langsung mencoba tanpa download apa pun.</li>"
        "<li><strong>Data Asli:</strong> Ekspor candle OHLCV dari Binance Data Vision / "
        "TradingView (Export Chart Data) / CCXT ke format kolom "
        "<code>timestamp,open,high,low,close,volume</code>.</li>"
        "<li><strong>Opsional:</strong> Tambahkan kolom <code>mark_price</code> dan "
        "<code>funding_rate</code> agar simulasi biaya Futures makin akurat.</li>"
        if is_id
        else "<li><strong>Quickest:</strong> Click <em>Load Sample CSV (120 1H bars)</em> below "
        "to try immediately without downloading anything.</li>"
        "<li><strong>Real Data:</strong> Export OHLCV candles from Binance Data Vision / "
        "TradingView / CCXT with columns <code>timestamp,open,high,low,close,volume</code>.</li>"
        "<li><strong>Optional:</strong> Add <code>mark_price</code> and <code>funding_rate</code> "
        "for more accurate perpetual futures simulation.</li>"
    )
    preset_lbl = "Preset Pengaturan Standar:" if is_id else "Standard Setting Presets:"
    sample_btn = "Muat Data Contoh (120 bar 1H)" if is_id else "Load Sample CSV (120 1H bars)"
    btn_txt = "Jalankan Evaluasi Backtest" if is_id else "Run Walk-Forward Evaluation"

    body = (
        "<div class='card'><h3>Smart Venue Hint</h3>"
        f"<div class='flash ok'>{escape(hint_text)}</div></div>"
        f"{result_html}"
        f"<div class='card'><h2>{heading}</h2>"
        f"<h4>{guide_title}</h4><ul>{guide_items}</ul>"
        f"<p><strong>{preset_lbl}</strong></p>"
        "<div class='quick-row'>"
        "<button type='button' class='btn-sm btn-ghost bt-preset-btn' "
        "data-train='60' data-gap='4' data-test='25' data-seal='15'>"
        "1H Cepat (120 bar)</button>"
        "<button type='button' class='btn-sm btn-ghost bt-preset-btn' "
        "data-train='360' data-gap='12' data-test='120' data-seal='120'>"
        "1H Seimbang (30 hari)</button>"
        "<button type='button' class='btn-sm btn-ghost bt-preset-btn' "
        "data-train='540' data-gap='12' data-test='180' data-seal='180'>"
        "4H Swing (6 bulan)</button>"
        "</div>"
        f"<form method='post' action='/backtest/run?lang={lang}'>"
        f"<input type='hidden' name='csrf_token' value='{escape(csrf_token)}'>"
        f"<label>{'Simbol Futures' if is_id else 'Futures Symbol'}</label>"
        "<input type='text' name='symbol' value='BTC/USDT:USDT' required>"
        f"<label>{'Bursa Acuan Fee' if is_id else 'Fee Reference Venue'}</label>"
        "<select name='exchange_id'>"
        "<option value='binanceusdm'>Binance USDS-M</option>"
        "<option value='okx'>OKX Perp</option>"
        "<option value='bybit'>Bybit Perp</option>"
        "<option value='gate'>Gate.io Perp</option>"
        "<option value='bitget'>Bitget Perp</option></select>"
        "<div class='grid-4'>"
        f"<div><label>Train Bars {_tooltip(tip_train)}</label>"
        "<input id='bt-train' type='number' name='initial_train_bars' "
        "value='60' min='10' required></div>"
        f"<div><label>Purge Gap {_tooltip(tip_gap)}</label>"
        "<input id='bt-gap' type='number' name='purge_gap_bars' "
        "value='4' min='0' required></div>"
        f"<div><label>Test Bars {_tooltip(tip_test)}</label>"
        "<input id='bt-test' type='number' name='test_bars' "
        "value='25' min='5' required></div>"
        f"<div><label>Sealed Holdout {_tooltip(tip_seal)}</label>"
        "<input id='bt-seal' type='number' name='sealed_holdout_bars' "
        "value='15' min='0' required></div>"
        "</div>"
        "<div style='display:flex;justify-content:space-between;align-items:center'>"
        f"<label>{'Data CSV' if is_id else 'CSV Data'}</label>"
        f"<button type='button' id='btn-load-sample-csv' class='btn-sm btn-ghost' "
        f"data-loaded='Sample CSV loaded!'>{sample_btn}</button></div>"
        "<textarea id='backtest-csv-input' name='csv_text' rows='7' required "
        f"placeholder='timestamp,open,high,low,close,volume'>{escape(last_csv_text)}</textarea>"
        f"<button type='submit' class='btn-ok'>{btn_txt}</button></form></div>"
    )
    return _render_layout(
        title=strings.nav_backtest,
        strings=strings,
        current_path="/backtest",
        csp_nonce=csp_nonce,
        body_html=body,
        flash_html=flash,
    )
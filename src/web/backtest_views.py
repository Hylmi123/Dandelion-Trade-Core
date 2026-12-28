from decimal import Decimal
from html import escape

from pydantic import BaseModel, ConfigDict

from src.backtest.models import WFOResult
from src.fees.fee_registry import ExecutionRole, VenueFeeRegistry
from src.web.risk_presets import UIStrings
from src.web.templates import _render_layout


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
        ranked.append((eff_bps, item.exchange_id, item.display_name, item.round_trip_fee_bps, fund_bps))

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
    venue_hint: SmartVenueHint,
    wfo_result: WFOResult | None = None,
    flash_msg: str = "",
    flash_ok: bool = True,
) -> str:
    """Render XSS-safe Walk-Forward Backtest Lab and Smart Venue Hint view."""
    lang = escape(strings.lang)
    flash = (
        f"<div class='flash {'ok' if flash_ok else 'danger'}'>{escape(flash_msg)}</div>"
        if flash_msg
        else ""
    )
    hint_text = venue_hint.reason_id if strings.lang == "id" else venue_hint.reason_en

    result_html = ""
    if wfo_result is not None:
        m = wfo_result.aggregated_oos_metrics
        verdict_cls = "danger" if wfo_result.is_overfit else "ok"
        verdict_lbl = "OVERFIT / DITOLAK" if wfo_result.is_overfit else "LULUS GERBANG ILMIAH"
        ladder_rows = "".join(
            f"<tr><td>{escape(t.tier_name)}</td><td>{t.round_trip_fee_bps} bps</td>"
            f"<td>{t.slippage_bps} bps</td><td>${t.net_profit_usdt:.2f}</td>"
            f"<td>{'YA' if t.profitable else 'TIDAK'}</td></tr>"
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
            "<table><thead><tr><th>Tier</th><th>Fee RT</th><th>Slip</th>"
            "<th>Net Profit</th><th>Profit?</th></tr></thead>"
            f"<tbody>{ladder_rows}</tbody></table></div>"
        )

    body = (
        f"<div class='card'><h3>Smart Venue Hint</h3>"
        f"<div class='flash ok'>{escape(hint_text)}</div></div>"
        f"{result_html}"
        "<div class='card'><h2>Lab Backtest Walk-Forward (CSV)</h2>"
        "<p>Tempel data OHLCV CSV (kolom wajib: "
        "<code>timestamp,open,high,low,close,volume</code>; opsional: "
        "<code>mark_price,funding_rate</code>).</p>"
        f"<form method='post' action='/backtest/run?lang={lang}'>"
        f"<input type='hidden' name='csrf_token' value='{escape(csrf_token)}'>"
        "<label>Simbol Futures</label>"
        "<input type='text' name='symbol' value='BTC/USDT:USDT' required>"
        "<label>Bursa Acuan Fee</label>"
        "<select name='exchange_id'>"
        "<option value='binanceusdm'>Binance USDS-M</option>"
        "<option value='okx'>OKX Perp</option>"
        "<option value='bybit'>Bybit Perp</option>"
        "<option value='gate'>Gate.io Perp</option>"
        "<option value='bitget'>Bitget Perp</option></select>"
        "<div class='grid'>"
        "<div><label>Train Bars</label>"
        "<input type='number' name='initial_train_bars' value='60' min='10' required></div>"
        "<div><label>Purge Gap</label>"
        "<input type='number' name='purge_gap_bars' value='4' min='0' required></div>"
        "<div><label>Test Bars</label>"
        "<input type='number' name='test_bars' value='25' min='5' required></div>"
        "<div><label>Sealed Holdout</label>"
        "<input type='number' name='sealed_holdout_bars' value='15' min='0' required></div>"
        "</div>"
        "<label>Data CSV</label>"
        "<textarea name='csv_text' rows='7' required "
        "placeholder='timestamp,open,high,low,close,volume'></textarea>"
        "<button type='submit' class='btn-ok'>Jalankan Walk-Forward Evaluator</button>"
        "</form></div>"
    )
    title = "Lab Backtest" if strings.lang == "id" else "Backtest Lab"
    return _render_layout(title=title, strings=strings, body_html=body, flash_html=flash)
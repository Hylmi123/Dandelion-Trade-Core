import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Literal, cast
from urllib.parse import parse_qs

from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from src.adapters.ccxt_futures import create_ccxt_futures_client
from src.adapters.futures_models import CCXTFuturesClientProtocol, InstrumentMetadata
from src.adapters.venue_drivers import (
    AuthScheme,
    UnknownVenueDriverError,
    diagnose_exchange_error,
    get_venue_capability,
    list_supported_venues,
)
from src.backtest.baseline_runner import run_default_baseline_wfo
from src.backtest.data_loader import load_backtest_bars_from_csv_text
from src.backtest.walk_forward import WFOConfig
from src.execution.circuit_breaker import CircuitBreaker
from src.fees.fee_registry import ExecutionRole, VenueFeeRegistry, build_default_fee_registry
from src.fundamentals.macro_sentiment import (
    MacroEventCalendar,
    build_default_macro_calendar,
)
from src.regime.mtf_regime import MarketRegime
from src.runtime.orchestrator import RuntimeMode
from src.runtime.session_runner import (
    SessionRunConfig,
    SessionRunnerManager,
    SessionStepSummary,
)
from src.security.key_formats import validate_exchange_api_secret_format
from src.security.vault import (
    CredentialVault,
    ExchangeApiPermissionSnapshot,
    VaultError,
)
from src.storage.repositories import AuditStorageProtocol
from src.storage.sqlite_store import SQLiteAuditStorage
from src.version import APP_VERSION
from src.web.backtest_views import compute_smart_venue_hint, render_backtest_page
from src.web.market_hud import (
    ChartOverlayLevels,
    PublicMarketDataCache,
    compute_hud_snapshot,
    estimate_regime_from_candles,
    normalize_chart_symbol,
    render_fgi_gauge_svg,
    render_market_chart_and_hud_html,
)
from src.web.risk_presets import (
    SUPPORTED_UI_LANGS,
    RiskPreviewResult,
    compute_human_risk_preview,
    get_ui_strings,
    list_risk_presets,
)
from src.web.session_security import (
    LocalSessionGuard,
    build_security_headers,
    is_allowed_local_host,
)
from src.web.templates import (
    render_dashboard_page,
    render_explore_page,
    render_fees_page,
    render_login_page,
    render_onboarding_page,
    render_risk_page,
)

logger = logging.getLogger(__name__)

ClockFn = Callable[[], datetime]
PublicIpProviderFn = Callable[[], str]
LiveKeyVerifierFn = Callable[[str, str, str, str | None], Awaitable[tuple[bool, str]]]

_SESSION_COOKIE_NAME = "dtc_local_session"
_LANG_COOKIE_NAME = "dtc_lang"
_ALLOWED_ENV_MODES = frozenset(("mainnet", "demo", "sandbox"))


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


class WebMode(str, Enum):
    """High-level user mode displayed in the Local Web UI."""

    EXPLORE = "EXPLORE"
    SHADOW = "SHADOW"
    LIVE = "LIVE"


class LocalWebConfig(BaseModel):
    """Configuration for the lightweight localhost-only Web UI."""

    model_config = ConfigDict(frozen=True)

    require_session_auth: bool = True
    default_lang: str = "id"
    usd_to_idr_rate: Decimal = Field(default=Decimal(16_000), gt=Decimal(0))


class LocalDashboardState(BaseModel):
    """Mutable runtime status container read by the Local Web UI."""

    mode: WebMode = WebMode.EXPLORE
    active_entry_orders: int = 0
    open_positions_count: int = 0
    entries_paused: bool = False
    paused_accounts: set[str] = Field(default_factory=set)
    open_positions: list[tuple[str, str, str, str, str]] = Field(default_factory=list)
    equity_usdt: Decimal = Decimal(100)
    risk_per_trade_pct: Decimal = Decimal("0.005")
    max_leverage: Decimal = Decimal(3)
    chart_symbol: str = "BTC/USDT:USDT"
    chart_exchange_id: str = "binanceusdm"
    chart_timeframe: str = "15m"
    fgi_value: int | None = None
    active_regime: MarketRegime = MarketRegime.WARMUP
    daily_drawdown_pct: Decimal = Decimal(0)
    max_daily_drawdown_pct: Decimal = Decimal("5.0")
    overlay_symbol: str | None = None
    overlay_entry_price: Decimal | None = None
    overlay_tp_price: Decimal | None = None
    overlay_sl_price: Decimal | None = None
    overlay_mark_price: Decimal | None = None


def _default_public_ip() -> str:
    return "127.0.0.1"


async def _default_live_key_verifier(
    exchange_id: str,
    api_key: str,
    api_secret: str,
    passphrase: str | None,
    *,
    env_mode: str = "mainnet",
) -> tuple[bool, str]:
    """Verify API credentials against real exchange (mainnet/demo/sandbox) without orders."""
    client: CCXTFuturesClientProtocol | None = None
    try:
        clean_key = api_key.strip()
        clean_secret = api_secret.strip()
        clean_pass = passphrase.strip() if passphrase is not None else None
        is_demo = env_mode == "demo"
        is_sandbox = env_mode == "sandbox"
        client = create_ccxt_futures_client(
            exchange_id,
            api_key=clean_key,
            secret=clean_secret,
            password=clean_pass,
            demo_trading=is_demo,
            sandbox=is_sandbox,
            timeout_ms=20_000,
        )
        load_td = getattr(client, "load_time_difference", None)
        if callable(load_td):
            try:
                await cast(Callable[[], Awaitable[object]], load_td)()
            except Exception as td_exc:
                logger.warning(
                    "Time difference sync skipped [exch=%s]: %s",
                    exchange_id,
                    type(td_exc).__name__,
                )
        fetch_bal = getattr(client, "fetch_balance", None)
        if not callable(fetch_bal):
            return True, "Verified (balance check skipped)"
        await cast(Callable[[], Awaitable[object]], fetch_bal)()
        return True, f"Kunci berhasil terverifikasi bursa ({env_mode})"
    except Exception as exc:
        cause_txt = str(exc.__cause__) if exc.__cause__ is not None else ""
        full_err = f"{exc} | {cause_txt}" if cause_txt else str(exc)
        logger.warning(
            "Live key verification failed [exch=%s, env=%s, err=%s]: %s",
            exchange_id,
            env_mode,
            type(exc).__name__,
            full_err[:200],
        )
        hint = diagnose_exchange_error(exchange_id, full_err)
        return (
            False,
            f"{hint.title}: {hint.action_hint} [{hint.error_code}/{type(exc).__name__}]",
        )
    finally:
        if client is not None:
            try:
                await client.close()
            except Exception as close_exc:
                logger.warning(
                    "Failed closing CCXT verification client: %s",
                    type(close_exc).__name__,
                )


async def _parse_urlencoded_body(request: Request) -> dict[str, str]:
    raw = (await request.body()).decode("utf-8", errors="replace")
    parsed = parse_qs(raw, keep_blank_values=True)
    return {key: vals[0] for key, vals in parsed.items() if vals}


def _wants_json(request: Request) -> bool:
    accept = request.headers.get("accept", "").lower()
    xhr = request.headers.get("x-requested-with", "").lower()
    return "application/json" in accept or xhr == "fetch"


def create_local_web_app(
    *,
    vault: CredentialVault,
    circuit_breaker: CircuitBreaker,
    storage: AuditStorageProtocol,
    session_guard: LocalSessionGuard | None = None,
    config: LocalWebConfig | None = None,
    fee_registry: VenueFeeRegistry | None = None,
    dashboard_state: LocalDashboardState | None = None,
    public_ip_provider: PublicIpProviderFn | None = None,
    live_key_verifier: LiveKeyVerifierFn | None = None,
    market_cache: PublicMarketDataCache | None = None,
    macro_calendar: MacroEventCalendar | None = None,
    clock: ClockFn | None = None,
) -> FastAPI:
    """Create a lightweight, zero-Node.js Local Web UI strictly locked to loopback hosts."""
    cfg = config or LocalWebConfig()
    guard = session_guard or LocalSessionGuard()
    fees = fee_registry or build_default_fee_registry()
    state = dashboard_state or LocalDashboardState()
    ip_provider = public_ip_provider or _default_public_ip
    verifier = live_key_verifier or _default_live_key_verifier
    time_source: ClockFn = clock or _utc_now
    candles_cache = market_cache or PublicMarketDataCache(clock=time_source)
    active_calendar = (
        macro_calendar if macro_calendar is not None else build_default_macro_calendar()
    )

    def _clear_live_overlays() -> None:
        state.overlay_symbol = None
        state.overlay_entry_price = None
        state.overlay_mark_price = None
        state.overlay_sl_price = None
        state.overlay_tp_price = None

    def _on_runner_step(step: SessionStepSummary) -> None:
        state.active_regime = step.regime
        state.chart_symbol = step.symbol
        state.open_positions = list(step.open_positions)
        state.open_positions_count = len(step.open_positions)
        state.active_entry_orders = step.active_entry_orders
        if step.open_positions:
            state.overlay_symbol = step.symbol
            state.overlay_entry_price = step.entry_price
            state.overlay_mark_price = step.mark_price
            state.overlay_sl_price = step.sl_price
            state.overlay_tp_price = step.tp_price
        else:
            _clear_live_overlays()

    runner_manager = SessionRunnerManager(
        vault=vault,
        storage=storage,
        circuit_breaker=circuit_breaker,
        fee_registry=fees,
        macro_calendar=active_calendar,
        on_step=_on_runner_step,
    )

    app = FastAPI(
        title="dandelion-trade-core Local Web UI",
        version=APP_VERSION,
        docs_url=None,
        redoc_url=None,
    )

    @app.middleware("http")
    async def localhost_security_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        host_hdr = request.headers.get("host")
        if not is_allowed_local_host(host_hdr):
            return HTMLResponse(
                content="<h1>403 Forbidden: Localhost access only.</h1>",
                status_code=403,
            )
        if request.method in ("POST", "PUT", "DELETE") and not guard.is_same_origin(
            request.headers.get("origin"),
            host_header=host_hdr,
            referer_header=request.headers.get("referer"),
        ):
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": "Invalid Origin."}, status_code=403)
            return HTMLResponse("<h1>403 Forbidden: Invalid Origin.</h1>", status_code=403)

        response = await call_next(request)
        for header_name, header_val in build_security_headers(
            script_nonce=guard.csp_nonce
        ).items():
            response.headers[header_name] = header_val
        return response

    def _is_authenticated(request: Request) -> bool:
        if not cfg.require_session_auth:
            return True
        cookie_tok = request.cookies.get(_SESSION_COOKIE_NAME)
        query_tok = request.query_params.get("token")
        header_tok = request.headers.get("X-Session-Token")
        return (
            guard.verify_session_token(cookie_tok)
            or guard.verify_session_token(query_tok)
            or guard.verify_session_token(header_tok)
        )

    def _resolve_lang(request: Request, query_lang: str | None) -> tuple[str, bool]:
        if query_lang is not None and query_lang.strip().lower() in SUPPORTED_UI_LANGS:
            return query_lang.strip().lower(), True
        cookie_lang = (request.cookies.get(_LANG_COOKIE_NAME) or "").strip().lower()
        if cookie_lang in SUPPORTED_UI_LANGS:
            return cookie_lang, False
        return cfg.default_lang, False

    def _apply_lang_cookie(resp: Response, lang: str, explicit: bool) -> Response:
        if explicit:
            resp.set_cookie(key=_LANG_COOKIE_NAME, value=lang, samesite="lax")
        return resp

    def _check_csrf(request: Request, form: dict[str, str]) -> bool:
        candidate = request.headers.get("X-CSRF-Token") or form.get("csrf_token")
        return guard.verify_csrf_token(candidate)

    def _current_risk_preview() -> RiskPreviewResult:
        return compute_human_risk_preview(
            equity_usdt=state.equity_usdt,
            risk_per_trade_pct=state.risk_per_trade_pct,
            max_leverage=state.max_leverage,
            usd_to_idr_rate=cfg.usd_to_idr_rate,
        )

    def _connected_accounts() -> tuple[tuple[str, str, str, bool], ...]:
        if isinstance(storage, SQLiteAuditStorage):
            rows: list[tuple[str, str, str, bool]] = []
            for r in storage.load_encrypted_credentials():
                if r.revoked:
                    continue
                composite = f"{r.exchange_id.lower()}:{r.account_id}"
                allowed_acc, _ = circuit_breaker.is_entry_allowed(r.account_id)
                is_paused = (composite in state.paused_accounts) or (not allowed_acc)
                rows.append((r.account_id, r.exchange_id, r.api_key_fingerprint, is_paused))
            return tuple(rows)
        return ()

    def _mode_label(strings_lang: str) -> str:
        s = get_ui_strings(strings_lang)
        if state.mode == WebMode.LIVE:
            return s.mode_live_label
        if state.mode == WebMode.SHADOW:
            return s.mode_shadow_label
        return s.mode_explore_label

    @app.get("/api/market/symbols")
    async def market_symbols_api(
        exchange_id: str = Query(default="binanceusdm"),
    ) -> JSONResponse:
        try:
            payload = await candles_cache.get_symbols(exchange_id=exchange_id)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse(payload.model_dump(mode="json"))

    @app.get("/api/market/candles")
    async def market_candles_api(
        symbol: str = Query(default="BTC/USDT:USDT"),
        exchange_id: str = Query(default="binanceusdm"),
        timeframe: str = Query(default="15m"),
        limit: int = Query(default=80, ge=20, le=200),
    ) -> JSONResponse:
        try:
            norm_sym = normalize_chart_symbol(symbol)
            payload = await candles_cache.get_candles(
                symbol=norm_sym,
                exchange_id=exchange_id,
                timeframe=timeframe,
                limit=limit,
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse(payload.model_dump(mode="json"))

    @app.get("/api/market/hud")
    async def market_hud_api(
        request: Request,
        symbol: str = Query(default="BTC/USDT:USDT"),
        exchange_id: str = Query(default="binanceusdm"),
        timeframe: str = Query(default="15m"),
        lang: str | None = Query(default=None),
    ) -> JSONResponse:
        active_lang, _ = _resolve_lang(request, lang)
        try:
            norm_sym = normalize_chart_symbol(symbol)
            candles_resp = await candles_cache.get_candles(
                symbol=norm_sym,
                exchange_id=exchange_id,
                timeframe=timeframe,
                limit=80,
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        fgi_val = state.fgi_value
        if fgi_val is None:
            fgi_val = await candles_cache.get_fgi_value()

        regime = (
            state.active_regime
            if state.active_regime != MarketRegime.WARMUP
            else estimate_regime_from_candles(candles_resp.candles)
        )
        hud_snap = compute_hud_snapshot(
            now_utc=time_source(),
            fgi_value=fgi_val,
            regime=regime,
            daily_drawdown_pct=state.daily_drawdown_pct,
            max_daily_drawdown_pct=state.max_daily_drawdown_pct,
            macro_calendar=active_calendar,
        )
        advice = hud_snap.advice_id if active_lang == "id" else hud_snap.advice_en
        gauge_svg = render_fgi_gauge_svg(hud_snap.fgi_value, hud_snap.sentiment_bucket)
        return JSONResponse(
            {
                "fgi_value": hud_snap.fgi_value,
                "sentiment_bucket": hud_snap.sentiment_bucket.value,
                "regime": hud_snap.regime.value,
                "advice": advice,
                "gauge_svg": gauge_svg,
            }
        )

    @app.get("/api/runner/status")
    async def runner_status_api(request: Request) -> JSONResponse:
        if not _is_authenticated(request):
            return JSONResponse({"ok": False, "error": "Unauthorized."}, status_code=401)
        return JSONResponse(runner_manager.status().model_dump(mode="json"))

    @app.post("/actions/runner/start", response_class=HTMLResponse)
    async def runner_start(
        request: Request,
        lang: str | None = Query(default=None),
    ) -> Response:
        active_lang, _ = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )
        form = await _parse_urlencoded_body(request)
        if not _check_csrf(request, form):
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": "Invalid CSRF token."}, status_code=403)
            return HTMLResponse("Forbidden: invalid CSRF token.", status_code=403)

        acc_ref = form.get("account_ref", "").strip()
        if ":" not in acc_ref:
            err = "Format akun tidak valid." if active_lang == "id" else "Invalid account reference."
            return JSONResponse({"ok": False, "error": err}, status_code=400)
        exch, acc_id = acc_ref.split(":", maxsplit=1)
        exch = exch.strip().lower()
        acc_id = acc_id.strip()
        if f"{exch}:{acc_id}" in state.paused_accounts:
            msg = (
                f"Akun {acc_id} ({exch}) sedang dijeda manual. Klik 'Aktifkan' di tabel akun dulu."
                if active_lang == "id"
                else f"Account {acc_id} ({exch}) is paused manually. Enable it first."
            )
            return JSONResponse({"ok": False, "error": msg}, status_code=400)

        symbol = form.get("symbol", "BTC/USDT:USDT").strip()
        timeframe = form.get("timeframe", "15m").strip()
        runner_mode = form.get("runner_mode", "shadow").strip().lower()
        confirm_mainnet = form.get("confirm_mainnet_live") == "1"

        stored_env = "mainnet"
        if isinstance(storage, SQLiteAuditStorage):
            env_row = storage.load_state_json(f"account_env:{exch}:{acc_id}")
            if env_row is not None and isinstance(env_row.get("env_mode"), str):
                stored_env = str(env_row["env_mode"]).strip().lower()

        env_lit: Literal["mainnet", "demo", "sandbox"] = (
            "demo" if stored_env == "demo" else ("sandbox" if stored_env == "sandbox" else "mainnet")
        )
        if runner_mode == "shadow":
            rt_mode = RuntimeMode.SHADOW_DRY_RUN
        elif runner_mode == "demo":
            if env_lit == "mainnet":
                msg = (
                    "Akun ini tersimpan sebagai Mainnet. Pilih mode Shadow/Live atau "
                    "daftarkan API key Demo Trading di Hubungkan Bursa."
                    if active_lang == "id"
                    else "This account is Mainnet; choose Shadow/Live or add a Demo key."
                )
                return JSONResponse({"ok": False, "error": msg}, status_code=400)
            rt_mode = RuntimeMode.LIVE
        elif runner_mode == "live":
            if env_lit in ("demo", "sandbox"):
                msg = (
                    f"Akun bertipe '{env_lit}' tidak boleh menjalankan LIVE MAINNET."
                    if active_lang == "id"
                    else f"'{env_lit}' account cannot execute LIVE MAINNET."
                )
                return JSONResponse({"ok": False, "error": msg}, status_code=400)
            if not confirm_mainnet:
                msg = (
                    "Centang konfirmasi sadar risiko untuk menjalankan LIVE MAINNET."
                    if active_lang == "id"
                    else "Check confirmation box for LIVE MAINNET execution."
                )
                return JSONResponse({"ok": False, "error": msg}, status_code=400)
            rt_mode = RuntimeMode.LIVE
        else:
            return JSONResponse({"ok": False, "error": "Unsupported runner_mode."}, status_code=400)

        try:
            run_cfg = SessionRunConfig(
                exchange_id=exch,
                account_id=acc_id,
                symbol=symbol,
                timeframe=timeframe,
                env_mode=env_lit,
                runtime_mode=rt_mode,
                equity_usdt=state.equity_usdt,
                risk_per_trade_pct=state.risk_per_trade_pct,
                max_leverage=state.max_leverage,
                allow_real_mainnet_live=confirm_mainnet,
            )
            await runner_manager.start(run_cfg)
        except (ValueError, RuntimeError) as exc:
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
            return HTMLResponse(str(exc), status_code=400)

        state.chart_exchange_id = exch
        state.chart_symbol = normalize_chart_symbol(symbol)
        state.chart_timeframe = timeframe
        state.open_positions = []
        state.open_positions_count = 0
        state.active_entry_orders = 0
        _clear_live_overlays()
        state.mode = (
            WebMode.LIVE if (rt_mode == RuntimeMode.LIVE and env_lit == "mainnet") else WebMode.SHADOW
        )
        ok_msg = (
            f"Runner dimulai ({runner_mode.upper()} / {state.chart_symbol})."
            if active_lang == "id"
            else f"Runner started ({runner_mode.upper()} / {state.chart_symbol})."
        )
        if _wants_json(request):
            return JSONResponse({"ok": True, "message": ok_msg, "reload": True})
        return RedirectResponse(url=f"/?lang={strings.lang}", status_code=303)

    @app.post("/actions/runner/stop", response_class=HTMLResponse)
    async def runner_stop(
        request: Request,
        lang: str | None = Query(default=None),
    ) -> Response:
        active_lang, _ = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )
        form = await _parse_urlencoded_body(request)
        if not _check_csrf(request, form):
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": "Invalid CSRF token."}, status_code=403)
            return HTMLResponse("Forbidden: invalid CSRF token.", status_code=403)

        await runner_manager.stop()
        state.active_entry_orders = 0
        if not state.open_positions:
            _clear_live_overlays()
        if state.mode == WebMode.LIVE:
            state.mode = WebMode.SHADOW
        msg = (
            "Runner dihentikan dengan aman (Safe-Close)."
            if active_lang == "id"
            else "Runner stopped safely (Safe-Close)."
        )
        if _wants_json(request):
            return JSONResponse({"ok": True, "message": msg, "reload": True})
        return RedirectResponse(url=f"/?lang={strings.lang}", status_code=303)

    @app.post("/session/unlock", response_class=HTMLResponse)
    async def unlock_session(request: Request) -> Response:
        lang, _ = _resolve_lang(request, request.query_params.get("lang"))
        form = await _parse_urlencoded_body(request)
        if not guard.verify_session_token(form.get("session_token")):
            strings = get_ui_strings(lang)
            return HTMLResponse(
                render_login_page(
                    strings=strings,
                    csp_nonce=guard.csp_nonce,
                    error_msg="Token sesi tidak cocok.",
                ),
                status_code=401,
            )
        redirect = RedirectResponse(url=f"/?lang={lang}", status_code=303)
        redirect.set_cookie(
            key=_SESSION_COOKIE_NAME,
            value=guard.session_token,
            httponly=True,
            samesite="strict",
        )
        return redirect

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, lang: str | None = Query(default=None)) -> Response:
        active_lang, explicit = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )

        allowed, _ = circuit_breaker.is_entry_allowed("__web_probe__")
        preview = _current_risk_preview()
        summary = preview.human_summary_id if strings.lang == "id" else preview.human_summary_en
        pos_tuple = tuple(state.open_positions)
        pos_count = max(state.open_positions_count, len(pos_tuple))
        hud_snap = compute_hud_snapshot(
            now_utc=time_source(),
            fgi_value=state.fgi_value,
            regime=state.active_regime,
            daily_drawdown_pct=state.daily_drawdown_pct,
            max_daily_drawdown_pct=state.max_daily_drawdown_pct,
            macro_calendar=active_calendar,
        )
        symbol_matches = (
            state.overlay_symbol is None or state.overlay_symbol == state.chart_symbol
        )
        overlays = ChartOverlayLevels(
            entry_price=state.overlay_entry_price if symbol_matches else None,
            tp_price=state.overlay_tp_price if symbol_matches else None,
            sl_price=state.overlay_sl_price if symbol_matches else None,
            mark_price=state.overlay_mark_price if symbol_matches else None,
        )
        hud_html = render_market_chart_and_hud_html(
            lang=strings.lang,
            symbol=state.chart_symbol,
            exchange_id=state.chart_exchange_id,
            timeframe=state.chart_timeframe,
            overlays=overlays,
            hud=hud_snap,
        )
        html = render_dashboard_page(
            strings=strings,
            csrf_token=guard.csrf_token,
            csp_nonce=guard.csp_nonce,
            mode_label=_mode_label(strings.lang),
            safe_to_close=state.active_entry_orders == 0,
            active_entry_orders=state.active_entry_orders,
            open_positions_count=pos_count,
            entries_paused=state.entries_paused,
            global_tripped=not allowed,
            connected_accounts=_connected_accounts(),
            audit_counts=storage.count_summary(),
            selected_risk_summary=summary,
            open_positions=pos_tuple,
            recent_trades=storage.list_execution_telemetry(limit=10),
            hud_html=hud_html,
            runner_status=runner_manager.status().model_dump(mode="json"),
        )
        resp = HTMLResponse(html)
        if guard.verify_session_token(request.query_params.get("token")):
            resp.set_cookie(
                key=_SESSION_COOKIE_NAME,
                value=guard.session_token,
                httponly=True,
                samesite="strict",
            )
        return _apply_lang_cookie(resp, active_lang, explicit)

    @app.post("/actions/pause", response_class=HTMLResponse)
    async def pause_entries(request: Request, lang: str | None = Query(default=None)) -> Response:
        active_lang, _ = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )
        form = await _parse_urlencoded_body(request)
        if not _check_csrf(request, form):
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": "Invalid CSRF token."}, status_code=403)
            return HTMLResponse("Forbidden: invalid CSRF token.", status_code=403)
        state.entries_paused = True
        if _wants_json(request):
            msg = "Entry baru dijeda." if active_lang == "id" else "New entries paused."
            return JSONResponse({"ok": True, "message": msg, "reload": True})
        return RedirectResponse(url=f"/?lang={strings.lang}", status_code=303)

    @app.post("/actions/resume", response_class=HTMLResponse)
    async def resume_entries(request: Request, lang: str | None = Query(default=None)) -> Response:
        active_lang, _ = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )
        form = await _parse_urlencoded_body(request)
        if not _check_csrf(request, form):
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": "Invalid CSRF token."}, status_code=403)
            return HTMLResponse("Forbidden: invalid CSRF token.", status_code=403)
        state.entries_paused = False
        if _wants_json(request):
            msg = "Entry dilanjutkan." if active_lang == "id" else "Entries resumed."
            return JSONResponse({"ok": True, "message": msg, "reload": True})
        return RedirectResponse(url=f"/?lang={strings.lang}", status_code=303)

    @app.post("/actions/accounts/{exchange_id}/{account_id}/toggle", response_class=HTMLResponse)
    async def toggle_account(
        exchange_id: str,
        account_id: str,
        request: Request,
        lang: str | None = Query(default=None),
    ) -> Response:
        active_lang, _ = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )
        form = await _parse_urlencoded_body(request)
        if not _check_csrf(request, form):
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": "Invalid CSRF token."}, status_code=403)
            return HTMLResponse("Forbidden: invalid CSRF token.", status_code=403)

        composite_key = f"{exchange_id.strip().lower()}:{account_id.strip()}"
        allowed_acc, _ = circuit_breaker.is_entry_allowed(account_id)
        if composite_key in state.paused_accounts or not allowed_acc:
            state.paused_accounts.discard(composite_key)
            circuit_breaker.reset_account(account_id)
            msg = (
                f"Akun {account_id} ({exchange_id}) diaktifkan kembali."
                if active_lang == "id"
                else f"Account {account_id} ({exchange_id}) enabled."
            )
        else:
            state.paused_accounts.add(composite_key)
            circuit_breaker.trip_account(
                account_id,
                f"Paused per-account via Local Web UI ({exchange_id})",
            )
            msg = (
                f"Akun {account_id} ({exchange_id}) dinonaktifkan sementara."
                if active_lang == "id"
                else f"Account {account_id} ({exchange_id}) paused."
            )
        if _wants_json(request):
            return JSONResponse({"ok": True, "message": msg, "reload": True})
        return RedirectResponse(url=f"/?lang={strings.lang}", status_code=303)

    @app.post("/actions/accounts/{exchange_id}/{account_id}/delete", response_class=HTMLResponse)
    async def delete_account(
        exchange_id: str,
        account_id: str,
        request: Request,
        lang: str | None = Query(default=None),
    ) -> Response:
        active_lang, _ = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )
        form = await _parse_urlencoded_body(request)
        if not _check_csrf(request, form):
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": "Invalid CSRF token."}, status_code=403)
            return HTMLResponse("Forbidden: invalid CSRF token.", status_code=403)

        exch = exchange_id.strip().lower()
        acc = account_id.strip()
        composite_key = f"{exch}:{acc}"
        state.paused_accounts.discard(composite_key)
        try:
            revoked = vault.revoke_credential(
                acc,
                exch,
                actor="local_web_ui",
                reason="Dihapus oleh pengguna via Web UI",
            )
            if isinstance(storage, SQLiteAuditStorage):
                storage.save_encrypted_credential(revoked)
        except (VaultError, KeyError, ValueError) as exc:
            logger.warning("Revocation note on delete [acc=%s, exch=%s]: %s", acc, exch, exc)

        circuit_breaker.reset_account(acc)
        active_left = _connected_accounts()
        if not active_left:
            state.mode = WebMode.EXPLORE

        msg = (
            f"Kredensial {acc} ({exch}) berhasil dicabut dan dihapus."
            if active_lang == "id"
            else f"Credentials for {acc} ({exch}) revoked and deleted."
        )
        if _wants_json(request):
            return JSONResponse({"ok": True, "message": msg, "reload": True})
        return RedirectResponse(url=f"/?lang={strings.lang}", status_code=303)

    @app.post("/actions/kill-switch", response_class=HTMLResponse)
    async def trigger_kill_switch(
        request: Request,
        lang: str | None = Query(default=None),
    ) -> Response:
        active_lang, _ = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )
        form = await _parse_urlencoded_body(request)
        if not _check_csrf(request, form):
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": "Invalid CSRF token."}, status_code=403)
            return HTMLResponse("Forbidden: invalid CSRF token.", status_code=403)
        if form.get("confirmation") != "CONFIRM_KILL":
            if _wants_json(request):
                return JSONResponse(
                    {"ok": False, "error": "Missing CONFIRM_KILL."}, status_code=400
                )
            return HTMLResponse("Missing explicit CONFIRM_KILL confirmation.", status_code=400)
        circuit_breaker.trip_global("Triggered manually via Local Web UI")
        state.entries_paused = True
        if _wants_json(request):
            msg = (
                "Kill-Switch aktif! Semua entry baru dihentikan."
                if active_lang == "id"
                else "Kill-Switch active! All new entries halted."
            )
            return JSONResponse({"ok": True, "message": msg, "reload": True})
        return RedirectResponse(url=f"/?lang={strings.lang}", status_code=303)

    @app.post("/actions/kill-switch/reset", response_class=HTMLResponse)
    async def reset_kill_switch(
        request: Request,
        lang: str | None = Query(default=None),
    ) -> Response:
        active_lang, _ = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )
        form = await _parse_urlencoded_body(request)
        if not _check_csrf(request, form):
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": "Invalid CSRF token."}, status_code=403)
            return HTMLResponse("Forbidden: invalid CSRF token.", status_code=403)
        if form.get("confirmation") != "CONFIRM_RESET":
            if _wants_json(request):
                return JSONResponse(
                    {"ok": False, "error": "Missing CONFIRM_RESET."}, status_code=400
                )
            return HTMLResponse("Missing explicit CONFIRM_RESET confirmation.", status_code=400)

        circuit_breaker.reset_global()
        state.entries_paused = False
        msg = (
            "Kill-Switch berhasil di-reset. Sistem kembali aktif."
            if active_lang == "id"
            else "Kill-Switch reset successfully. System active."
        )
        if _wants_json(request):
            return JSONResponse({"ok": True, "message": msg, "reload": True})
        return RedirectResponse(url=f"/?lang={strings.lang}", status_code=303)

    @app.post("/actions/explore-mode", response_class=HTMLResponse)
    async def switch_explore_mode(
        request: Request,
        lang: str | None = Query(default=None),
    ) -> Response:
        active_lang, _ = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )
        form = await _parse_urlencoded_body(request)
        if not _check_csrf(request, form):
            return HTMLResponse("Forbidden: invalid CSRF token.", status_code=403)
        state.mode = WebMode.EXPLORE
        return RedirectResponse(url=f"/explore?lang={strings.lang}", status_code=303)

    @app.get("/onboarding", response_class=HTMLResponse)
    def onboarding_page(
        request: Request,
        exchange: str = Query(default="binanceusdm"),
        lang: str | None = Query(default=None),
    ) -> Response:
        active_lang, explicit = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )
        selected = exchange.strip().lower()
        try:
            get_venue_capability(selected)
        except UnknownVenueDriverError:
            selected = "binanceusdm"
        resp = HTMLResponse(
            render_onboarding_page(
                strings=strings,
                csrf_token=guard.csrf_token,
                csp_nonce=guard.csp_nonce,
                venues=list_supported_venues(),
                selected_exchange=selected,
                public_ip=ip_provider(),
            )
        )
        return _apply_lang_cookie(resp, active_lang, explicit)

    @app.post("/onboarding/validate", response_class=HTMLResponse)
    async def onboarding_validate(
        request: Request,
        lang: str | None = Query(default=None),
    ) -> Response:
        active_lang, _ = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )
        form = await _parse_urlencoded_body(request)
        if not _check_csrf(request, form):
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": "Invalid CSRF token."}, status_code=403)
            return HTMLResponse("Forbidden: invalid CSRF token.", status_code=403)

        exch = form.get("exchange_id", "binanceusdm").strip().lower()
        env_mode = form.get("env_mode", "mainnet").strip().lower()
        acc_id = form.get("account_id", "").strip()
        api_key = form.get("api_key", "").strip()
        api_secret = form.get("api_secret", "").strip()
        passphrase = form.get("passphrase", "").strip() or None
        scheme_raw = form.get("auth_scheme", "HMAC_SHA256")
        verify_live = form.get("verify_live") == "1"
        venues = list_supported_venues()
        pub_ip = ip_provider()

        def _err_resp(msg: str, code: int) -> Response:
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": msg}, status_code=code)
            return HTMLResponse(
                render_onboarding_page(
                    strings=strings,
                    csrf_token=guard.csrf_token,
                    csp_nonce=guard.csp_nonce,
                    venues=venues,
                    selected_exchange=exch,
                    public_ip=pub_ip,
                    flash_msg=msg,
                    flash_ok=False,
                ),
                status_code=code,
            )

        if env_mode not in _ALLOWED_ENV_MODES:
            return _err_resp(f"Invalid env_mode '{env_mode}'.", 400)

        try:
            profile = get_venue_capability(exch)
            scheme = AuthScheme(scheme_raw)
        except (UnknownVenueDriverError, ValueError) as exc:
            return _err_resp(str(exc), 400)

        if profile.requires_passphrase and passphrase is None:
            return _err_resp(f"Passphrase wajib diisi untuk {profile.display_name}.", 400)

        fmt = validate_exchange_api_secret_format(scheme, api_secret)
        if not fmt.valid:
            return _err_resp(fmt.detail, 400)

        if verify_live:
            if verifier is _default_live_key_verifier:
                ok_live, err_detail = await _default_live_key_verifier(
                    exch,
                    api_key,
                    api_secret,
                    passphrase,
                    env_mode=env_mode,
                )
            else:
                ok_live, err_detail = await verifier(exch, api_key, api_secret, passphrase)
            if not ok_live:
                return _err_resp(f"Verifikasi bursa gagal: {err_detail}", 403)

        ip_ok = form.get("ip_restricted") == "1"
        perms = ExchangeApiPermissionSnapshot(
            exchange_id=exch,
            can_read=form.get("can_read") == "1",
            can_trade_futures=form.get("can_trade_futures") == "1",
            can_withdraw=form.get("can_withdraw") == "1",
            can_internal_transfer=False,
            ip_restricted=ip_ok,
            whitelisted_ips=(f"{pub_ip.split(' ', maxsplit=1)[0]}/32",) if ip_ok else (),
            verified_at=time_source(),
        )
        try:
            rec = vault.store_credential(
                account_id=acc_id,
                exchange_id=exch,
                api_key=api_key,
                api_secret=api_secret,
                passphrase=passphrase,
                permissions=perms,
                actor="local_web_ui",
            )
            if isinstance(storage, SQLiteAuditStorage):
                storage.save_encrypted_credential(rec)
                storage.save_state_json(
                    f"account_env:{exch}:{acc_id}",
                    {"env_mode": env_mode},
                )
            state.mode = WebMode.SHADOW
        except (VaultError, ValueError) as exc:
            return _err_resp(str(exc), 403)

        env_tag = f"/{env_mode.upper()}" if env_mode != "mainnet" else ""
        ok_msg = (
            f"Berhasil disimpan terenkripsi! Fingerprint: {rec.api_key_fingerprint} "
            f"(Mode SHADOW{env_tag})."
            if active_lang == "id"
            else f"Encrypted & saved! Fingerprint: {rec.api_key_fingerprint} "
            f"(SHADOW{env_tag} mode)."
        )
        if _wants_json(request):
            return JSONResponse(
                {"ok": True, "message": ok_msg, "redirect": f"/?lang={active_lang}"}
            )
        return HTMLResponse(
            render_onboarding_page(
                strings=strings,
                csrf_token=guard.csrf_token,
                csp_nonce=guard.csp_nonce,
                venues=venues,
                selected_exchange=exch,
                public_ip=pub_ip,
                flash_msg=ok_msg,
                flash_ok=True,
            )
        )

    @app.get("/risk", response_class=HTMLResponse)
    def risk_page(request: Request, lang: str | None = Query(default=None)) -> Response:
        active_lang, explicit = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )
        resp = HTMLResponse(
            render_risk_page(
                strings=strings,
                csrf_token=guard.csrf_token,
                csp_nonce=guard.csp_nonce,
                presets=list_risk_presets(),
                preview=_current_risk_preview(),
            )
        )
        return _apply_lang_cookie(resp, active_lang, explicit)

    @app.post("/risk/preview", response_class=HTMLResponse)
    async def risk_preview_submit(
        request: Request,
        lang: str | None = Query(default=None),
    ) -> Response:
        active_lang, _ = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )
        form = await _parse_urlencoded_body(request)
        if not _check_csrf(request, form):
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": "Invalid CSRF token."}, status_code=403)
            return HTMLResponse("Forbidden: invalid CSRF token.", status_code=403)

        try:
            equity = Decimal(form.get("equity_usdt", "100").strip())
            if "risk_pct_display" in form and form["risk_pct_display"].strip():
                risk_pct = Decimal(form["risk_pct_display"].strip()) / Decimal(100)
            else:
                risk_pct = Decimal(form.get("risk_pct", "0.005").strip())
            max_lev = Decimal(form.get("max_leverage", "3").strip())
            preview = compute_human_risk_preview(
                equity_usdt=equity,
                risk_per_trade_pct=risk_pct,
                max_leverage=max_lev,
                usd_to_idr_rate=cfg.usd_to_idr_rate,
            )
        except (InvalidOperation, ValueError) as exc:
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
            return HTMLResponse(
                render_risk_page(
                    strings=strings,
                    csrf_token=guard.csrf_token,
                    csp_nonce=guard.csp_nonce,
                    presets=list_risk_presets(),
                    preview=_current_risk_preview(),
                    flash_msg=str(exc),
                    flash_ok=False,
                ),
                status_code=400,
            )

        if preview.requires_explicit_confirmation and form.get("confirm_high_leverage") != "1":
            warn_msg = (
                "Centang konfirmasi sadar risiko untuk leverage > 5x atau risiko > 3%."
                if active_lang == "id"
                else "Check risk confirmation for leverage > 5x or risk > 3%."
            )
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": warn_msg}, status_code=400)
            return HTMLResponse(
                render_risk_page(
                    strings=strings,
                    csrf_token=guard.csrf_token,
                    csp_nonce=guard.csp_nonce,
                    presets=list_risk_presets(),
                    preview=preview,
                    flash_msg=warn_msg,
                    flash_ok=False,
                ),
                status_code=400,
            )

        state.equity_usdt = equity
        state.risk_per_trade_pct = risk_pct
        state.max_leverage = max_lev
        ok_msg = (
            "Pengaturan risiko diperbarui." if active_lang == "id" else "Risk settings updated."
        )
        summary = preview.human_summary_id if active_lang == "id" else preview.human_summary_en
        if _wants_json(request):
            return JSONResponse({"ok": True, "message": ok_msg, "summary_text": summary})
        return HTMLResponse(
            render_risk_page(
                strings=strings,
                csrf_token=guard.csrf_token,
                csp_nonce=guard.csp_nonce,
                presets=list_risk_presets(),
                preview=preview,
                flash_msg=ok_msg,
                flash_ok=True,
            )
        )

    @app.get("/fees", response_class=HTMLResponse)
    def fees_page(request: Request, lang: str | None = Query(default=None)) -> Response:
        active_lang, explicit = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )
        comparisons = fees.compare_execution_venues(
            entry_role=ExecutionRole.MAKER,
            exit_role=ExecutionRole.MAKER,
            only_execution_enabled=False,
        )
        resp = HTMLResponse(
            render_fees_page(strings=strings, csp_nonce=guard.csp_nonce, comparisons=comparisons)
        )
        return _apply_lang_cookie(resp, active_lang, explicit)

    @app.get("/backtest", response_class=HTMLResponse)
    def backtest_page(request: Request, lang: str | None = Query(default=None)) -> Response:
        active_lang, explicit = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )
        hint = compute_smart_venue_hint(fees)
        resp = HTMLResponse(
            render_backtest_page(
                strings=strings,
                csrf_token=guard.csrf_token,
                csp_nonce=guard.csp_nonce,
                venue_hint=hint,
            )
        )
        return _apply_lang_cookie(resp, active_lang, explicit)

    @app.post("/backtest/run", response_class=HTMLResponse)
    async def backtest_run(request: Request, lang: str | None = Query(default=None)) -> Response:
        active_lang, _ = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )
        form = await _parse_urlencoded_body(request)
        if not _check_csrf(request, form):
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": "Invalid CSRF token."}, status_code=403)
            return HTMLResponse("Forbidden: invalid CSRF token.", status_code=403)

        symbol = form.get("symbol", "BTC/USDT:USDT").strip().upper()
        exch_id = form.get("exchange_id", "binanceusdm").strip().lower()
        hint = compute_smart_venue_hint(fees, symbol=symbol)
        raw_csv = form.get("csv_text", "")
        try:
            bars = load_backtest_bars_from_csv_text(
                raw_csv,
                symbol=symbol,
                timeframe="1h",
            )
            fee_profile = fees.get_profile(exch_id, symbol=symbol)
            wfo_cfg = WFOConfig(
                initial_train_bars=int(form.get("initial_train_bars", "60")),
                purge_gap_bars=int(form.get("purge_gap_bars", "4")),
                test_bars=int(form.get("test_bars", "25")),
                sealed_holdout_bars=int(form.get("sealed_holdout_bars", "15")),
                min_train_trades=0,
            )
            base_asset = symbol.split("/", maxsplit=1)[0]
            meta = InstrumentMetadata(
                symbol=symbol,
                base=base_asset,
                quote="USDT",
                settle="USDT",
                contract_size=Decimal(1),
                quantity_step=Decimal("0.001"),
                price_tick=Decimal("0.1"),
                min_amount=Decimal("0.001"),
                min_notional_usdt=Decimal(5),
            )
            result = run_default_baseline_wfo(
                bars,
                metadata=meta,
                fee_profile=fee_profile,
                wfo_config=wfo_cfg,
                parameter_grid=(
                    {
                        "ker_period": 6,
                        "tsmom_period": 6,
                        "atr_period": 5,
                        "vol_lookback": 15,
                        "structure_half_window": 4,
                        "trend_enter_ker": 0.30,
                    },
                ),
            )
        except (ValueError, TypeError, KeyError) as exc:
            err_txt = f"Backtest error: {exc}"
            return HTMLResponse(
                render_backtest_page(
                    strings=strings,
                    csrf_token=guard.csrf_token,
                    csp_nonce=guard.csp_nonce,
                    venue_hint=hint,
                    last_csv_text=raw_csv,
                    flash_msg=err_txt,
                    flash_ok=False,
                ),
                status_code=400,
            )

        done_msg = (
            "Evaluasi Walk-Forward selesai."
            if active_lang == "id"
            else "Walk-Forward evaluation completed."
        )
        return HTMLResponse(
            render_backtest_page(
                strings=strings,
                csrf_token=guard.csrf_token,
                csp_nonce=guard.csp_nonce,
                venue_hint=hint,
                wfo_result=result,
                last_csv_text=raw_csv,
                flash_msg=done_msg,
                flash_ok=not result.is_overfit,
            )
        )

    @app.get("/explore", response_class=HTMLResponse)
    def explore_page(request: Request, lang: str | None = Query(default=None)) -> Response:
        active_lang, explicit = _resolve_lang(request, lang)
        strings = get_ui_strings(active_lang)
        if not _is_authenticated(request):
            return HTMLResponse(
                render_login_page(strings=strings, csp_nonce=guard.csp_nonce),
                status_code=401,
            )
        resp = HTMLResponse(
            render_explore_page(
                strings=strings,
                csp_nonce=guard.csp_nonce,
                venues=list_supported_venues(),
            )
        )
        return _apply_lang_cookie(resp, active_lang, explicit)

    return app
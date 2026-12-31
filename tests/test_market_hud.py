import secrets
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import src.web.market_hud as market_hud_mod
from src.execution.circuit_breaker import CircuitBreaker
from src.fundamentals.macro_sentiment import (
    EventImpactTier,
    MacroEventCalendar,
    MacroEventSpec,
    MacroEventType,
    SentimentBucket,
)
from src.regime.mtf_regime import MarketRegime
from src.security import CredentialVault, LocalEnvKeyProvider
from src.storage import SQLiteAuditStorage, StorageAuditSinkAdapter
from src.web import LocalDashboardState, LocalSessionGuard, create_local_web_app
from src.web.market_hud import (
    PublicMarketDataCache,
    compute_hud_snapshot,
    render_fgi_gauge_svg,
    validate_chart_query,
)

_T0 = datetime(2026, 12, 31, 9, 0, 0, tzinfo=UTC)


def _sample_ohlcv(count: int = 25) -> list[list[object]]:
    base_ms = int(_T0.timestamp() * 1000)
    rows: list[list[object]] = []
    for i in range(count):
        o = 50_000.0 + i * 25.0
        c = o + 15.0
        rows.append([base_ms + i * 900_000, o, c + 10.0, o - 10.0, c, 120.0])
    # Add malformed row that must be skipped safely
    rows.append([base_ms + count * 900_000, 100.0, 90.0, 110.0, 95.0, 10.0])
    return rows


def test_validate_chart_query_and_fgi_gauge_svg() -> None:
    sym, exch, tf, lim = validate_chart_query(
        symbol=" btc/usdt:usdt ",
        exchange_id=" BINANCEUSDM ",
        timeframe="15m",
        limit=500,
    )
    assert (sym, exch, tf, lim) == ("BTC/USDT:USDT", "binanceusdm", "15m", 200)

    with pytest.raises(ValueError, match="linear perpetual"):
        validate_chart_query(
            symbol="BTC/USDT",
            exchange_id="binanceusdm",
            timeframe="15m",
            limit=50,
        )
    with pytest.raises(ValueError, match="USDT-margined"):
        validate_chart_query(
            symbol="BTC/USD:BTC",
            exchange_id="binanceusdm",
            timeframe="15m",
            limit=50,
        )
    with pytest.raises(ValueError, match="Unsupported exchange_id"):
        validate_chart_query(
            symbol="BTC/USDT:USDT",
            exchange_id="hyperliquid",
            timeframe="15m",
            limit=50,
        )
    with pytest.raises(ValueError, match="Unsupported timeframe"):
        validate_chart_query(
            symbol="BTC/USDT:USDT",
            exchange_id="binanceusdm",
            timeframe="3m",
            limit=50,
        )

    svg_none = render_fgi_gauge_svg(None, SentimentBucket.UNAVAILABLE)
    assert "<svg " in svg_none and "N/A" in svg_none
    svg_fear = render_fgi_gauge_svg(15, SentimentBucket.EXTREME_FEAR)
    assert "EXTREME FEAR" in svg_fear and "15" in svg_fear
    svg_greed = render_fgi_gauge_svg(88, SentimentBucket.EXTREME_GREED)
    assert "EXTREME GREED" in svg_greed and "88" in svg_greed


async def test_public_market_cache_ttl_stale_fallback_and_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [_T0]
    calls = 0
    should_fail = False

    async def fake_fetcher(
        exch: str,
        sym: str,
        tf: str,
        lim: int,
    ) -> Sequence[Sequence[object]]:
        nonlocal calls
        calls += 1
        if should_fail:
            raise RuntimeError("temporary network outage")
        return _sample_ohlcv(22)

    cache = PublicMarketDataCache(
        ttl_seconds=10.0,
        fetcher=fake_fetcher,
        clock=lambda: now[0],
    )
    first = await cache.get_candles(symbol="BTC/USDT:USDT", exchange_id="binanceusdm")
    assert first.cached is False
    assert first.source == "public_ccxt"
    assert len(first.candles) == 22
    assert calls == 1

    # Within 10s -> cache hit
    now[0] = _T0 + timedelta(seconds=5)
    second = await cache.get_candles(symbol="BTC/USDT:USDT", exchange_id="binanceusdm")
    assert second.cached is True
    assert calls == 1

    # After 10s with upstream error -> returns stale_cache gracefully
    now[0] = _T0 + timedelta(seconds=12)
    should_fail = True
    stale = await cache.get_candles(symbol="BTC/USDT:USDT", exchange_id="binanceusdm")
    assert stale.cached is True
    assert stale.source == "stale_cache"
    assert stale.error == "RuntimeError"
    assert calls == 2

    # Uncached upstream failure -> returns unavailable without raising
    miss = await cache.get_candles(symbol="ETH/USDT:USDT", exchange_id="bybit")
    assert miss.source == "unavailable"
    assert miss.candles == ()

    # Default fetcher always closes client
    closed = 0

    class _FakePublicClient:
        async def fetch_ohlcv(
            self,
            symbol: str,
            timeframe: str = "15m",
            limit: int = 80,
        ) -> list[list[object]]:
            return _sample_ohlcv(20)

        async def close(self) -> None:
            nonlocal closed
            closed += 1

    monkeypatch.setattr(
        market_hud_mod,
        "create_ccxt_futures_client",
        lambda _exch: _FakePublicClient(),
    )
    default_cache = PublicMarketDataCache(clock=lambda: _T0)
    res_def = await default_cache.get_candles(symbol="BTC/USDT:USDT", exchange_id="binanceusdm")
    assert len(res_def.candles) == 20
    assert closed == 1


def test_compute_hud_snapshot_advice_drawdown_and_macro_countdown() -> None:
    calendar = MacroEventCalendar(
        [
            MacroEventSpec(
                event_id="halving_skip",
                event_type=MacroEventType.HALVING_EPOCH,
                scheduled_utc=_T0 + timedelta(minutes=10),
                impact_tier=EventImpactTier.HIGH,
            ),
            MacroEventSpec(
                event_id="fomc_next",
                event_type=MacroEventType.FOMC,
                scheduled_utc=_T0 + timedelta(hours=3, minutes=15),
                impact_tier=EventImpactTier.HIGH,
            ),
        ]
    )
    snap = compute_hud_snapshot(
        now_utc=_T0,
        fgi_value=18,
        regime=MarketRegime.TREND_UP,
        daily_drawdown_pct=Decimal("2.5"),
        max_daily_drawdown_pct=Decimal("5.0"),
        macro_calendar=calendar,
    )
    assert snap.sentiment_bucket == SentimentBucket.EXTREME_FEAR
    assert "wall of worry" in snap.advice_en.lower()
    assert snap.drawdown_ratio_pct == Decimal("50.0")
    assert snap.next_event_label == "FOMC"
    assert snap.seconds_to_next_event == 11_700
    assert snap.macro_window_active is False

    # Active window detection & clamped drawdown >= 100%
    active_snap = compute_hud_snapshot(
        now_utc=_T0 + timedelta(hours=3, minutes=10),
        fgi_value=85,
        regime=MarketRegime.STRESS_CROWDED,
        daily_drawdown_pct=Decimal("7.0"),
        max_daily_drawdown_pct=Decimal("5.0"),
        macro_calendar=calendar,
    )
    assert active_snap.macro_window_active is True
    assert active_snap.drawdown_ratio_pct == Decimal(100)
    assert "Extreme volatility" in active_snap.advice_en


def test_api_market_candles_and_dashboard_hud_rendering(tmp_path: Path) -> None:
    async def fake_fetcher(
        exch: str,
        sym: str,
        tf: str,
        lim: int,
    ) -> Sequence[Sequence[object]]:
        return _sample_ohlcv(25)

    store = SQLiteAuditStorage(tmp_path / "hud.db")
    kms = LocalEnvKeyProvider({"k1": secrets.token_bytes(32)}, active_key_version="k1")
    vault = CredentialVault(kms, audit_sink=StorageAuditSinkAdapter(store), clock=lambda: _T0)
    guard = LocalSessionGuard()
    state = LocalDashboardState(
        fgi_value=22,
        active_regime=MarketRegime.TREND_UP,
        daily_drawdown_pct=Decimal("1.5"),
        max_daily_drawdown_pct=Decimal("5.0"),
        overlay_entry_price=Decimal("50000.0"),
        overlay_tp_price=Decimal("51500.0"),
        overlay_sl_price=Decimal("49200.0"),
        overlay_mark_price=Decimal("50120.0"),
    )
    calendar = MacroEventCalendar(
        [
            MacroEventSpec(
                event_id="cpi_upcoming",
                event_type=MacroEventType.CPI,
                scheduled_utc=_T0 + timedelta(hours=2),
                impact_tier=EventImpactTier.HIGH,
            )
        ]
    )
    app = create_local_web_app(
        vault=vault,
        circuit_breaker=CircuitBreaker(clock=lambda: _T0),
        storage=store,
        session_guard=guard,
        dashboard_state=state,
        market_cache=PublicMarketDataCache(ttl_seconds=10.0, fetcher=fake_fetcher, clock=lambda: _T0),
        macro_calendar=calendar,
        clock=lambda: _T0,
    )
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    try:
        # Loopback host guard blocks non-local Host
        evil = client.get("/api/market/candles", headers={"Host": "evil.example"})
        assert evil.status_code == 403

        # Public endpoint works without API key or login cookie
        res_1 = client.get("/api/market/candles?symbol=BTC/USDT:USDT&timeframe=15m")
        assert res_1.status_code == 200
        body_1 = res_1.json()
        assert body_1["cached"] is False
        assert len(body_1["candles"]) == 25

        res_2 = client.get("/api/market/candles?symbol=BTC/USDT:USDT&timeframe=15m")
        assert res_2.status_code == 200
        assert res_2.json()["cached"] is True

        bad_ex = client.get("/api/market/candles?exchange_id=hyperliquid")
        assert bad_ex.status_code == 400

        # Dashboard renders chart canvas, overlay JSON, SVG gauge, drawdown bar, and countdown
        client.post("/session/unlock", data={"session_token": guard.session_token})
        dash = client.get("/?lang=id")
        assert dash.status_code == 200
        assert "dtc-candle-canvas" in dash.text
        assert "dtc-chart-overlay" in dash.text
        assert "50120.0" in dash.text
        assert "EXTREME FEAR" in dash.text
        assert "30.0%" in dash.text
        assert "dtc-macro-countdown" in dash.text
        assert "CPI" in dash.text
    finally:
        store.close()
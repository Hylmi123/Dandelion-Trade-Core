from datetime import UTC, datetime, timedelta

import pytest

from src.adapters import (
    AuthScheme,
    ClockOffsetSynchronizer,
    UnknownVenueDriverError,
    build_ccxt_client_options,
    build_open_order_trigger_params,
    diagnose_exchange_error,
    get_venue_capability,
    list_supported_venues,
)


class _FakeTimeClient:
    def __init__(self, server_ms: int) -> None:
        self._server_ms = server_ms

    async def fetch_time(self) -> int:
        return self._server_ms


def test_all_five_target_venues_registered_with_2026_quirks() -> None:
    venues = list_supported_venues()
    ids = {v.exchange_id for v in venues}
    assert ids == {"binanceusdm", "bybit", "coinbaseinternational", "krakenfutures", "okx"}

    binance = get_venue_capability("binanceusdm")
    assert binance.uses_algo_trigger_orders is True
    assert binance.demo_uses_enable_demo_trading is True
    assert build_open_order_trigger_params("binanceusdm") == {"trigger": True}
    assert binance.ws_market_url is not None and "/market/" in binance.ws_market_url

    bybit = get_venue_capability("bybit")
    assert bybit.deduplicate_ws_filled_events is True
    assert bybit.key_expiry_days_without_ip == 90

    okx = get_venue_capability("okx")
    assert okx.requires_passphrase is True
    assert okx.orderbook_qty_is_contracts is True
    assert okx.key_expiry_days_without_ip == 14
    assert okx.ws_public_url is not None and ":8443" not in okx.ws_public_url

    coinbase = get_venue_capability("coinbaseinternational")
    assert coinbase.recommended_auth_scheme == AuthScheme.CDP_JWT
    assert build_ccxt_client_options("coinbaseinternational") == {
        "defaultType": "swap",
        "route": "auto",
    }
    assert build_ccxt_client_options("coinbaseinternational", route="deribit") == {
        "defaultType": "swap",
        "route": "deribit",
    }

    kraken = get_venue_capability("krakenfutures")
    assert kraken.supports_dead_man_switch is True
    assert build_open_order_trigger_params("krakenfutures") == {}

    with pytest.raises(UnknownVenueDriverError):
        get_venue_capability("unknown_exchange")


async def test_clock_offset_sync_and_adjustment() -> None:
    sync = ClockOffsetSynchronizer(warn_skew_ms=1_500, critical_skew_ms=5_000)
    t0 = datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)

    state = sync.update_from_exchange_time(
        "binanceusdm",
        exchange_server_time_ms=10_000,
        local_before_ms=7_900,
        local_after_ms=8_100,
        synced_at_utc=t0,
    )
    assert state.rtt_ms == 200
    assert state.offset_ms == 2_000
    assert state.is_skew_warning is True
    assert state.is_skew_critical is False
    assert sync.adjusted_now_utc("binanceusdm", local_now_utc=t0) == t0 + timedelta(seconds=2)

    # Async client sync path
    now_ms = int(datetime.now(tz=UTC).timestamp() * 1000)
    live_state = await sync.sync_with_client("bybit", _FakeTimeClient(now_ms + 6_500))
    assert live_state.is_skew_critical is True

    with pytest.raises(ValueError, match="warn_skew_ms"):
        ClockOffsetSynchronizer(warn_skew_ms=5_000, critical_skew_ms=5_000)


def test_diagnose_exchange_error_returns_friendly_hints() -> None:
    assert diagnose_exchange_error("binanceusdm", "code -4120 algo order").error_code == (
        "ALGO_ORDER_ENDPOINT_REQUIRED"
    )
    assert diagnose_exchange_error("binanceusdm", "-2015 Invalid API-key, IP").error_code == (
        "IP_OR_PERMISSION_DENIED"
    )
    assert diagnose_exchange_error("binanceusdm", "-1021 Timestamp recvWindow").retryable is True
    assert diagnose_exchange_error("binanceusdm", "ReduceOnly Order in hedge mode").error_code == (
        "POSITION_MODE_MISMATCH"
    )
    assert diagnose_exchange_error("binanceusdm", "HTTP 429 rate limit").error_code == "RATE_LIMITED"
    assert diagnose_exchange_error("bybit", "Insufficient margin").error_code == (
        "INSUFFICIENT_MARGIN"
    )
    assert diagnose_exchange_error("okx", "API key expired").error_code == (
        "API_KEY_INVALID_OR_EXPIRED"
    )
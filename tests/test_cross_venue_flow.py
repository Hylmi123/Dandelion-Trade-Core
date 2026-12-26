from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal

from src.microstructure import (
    CrossVenueFlowAggregator,
    CrossVenueFlowConfig,
    LiquidationEvent,
    QuarterHourImbalanceTracker,
    SanitizedLiquidationMonitor,
    VenueTradeEvent,
)

_T0 = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)


def _trade(
    venue: str,
    sec: int,
    price: Decimal,
    qty: Decimal,
    side: Literal["BUY", "SELL"],
    contract_size: Decimal = Decimal(1),
) -> VenueTradeEvent:
    return VenueTradeEvent(
        exchange_id=venue,
        symbol="BTC/USDT:USDT",
        timestamp=_T0 + timedelta(seconds=sec),
        price=price,
        quantity=qty,
        contract_size=contract_size,
        aggressor_side=side,
    )


def test_cross_venue_flow_aggregates_ctval_and_excludes_stale_venues() -> None:
    agg = CrossVenueFlowAggregator(
        "BTC/USDT:USDT",
        CrossVenueFlowConfig(rolling_window_seconds=120, venue_stale_seconds=20),
    )
    # Binance fresh buy: 2 * 50,000 = 100,000 USDT
    agg.on_trade(_trade("binanceusdm", 50, Decimal(50_000), Decimal(2), "BUY"))
    # OKX fresh buy with ctVal=0.01: 100 * 0.01 * 50,000 = 50,000 USDT
    agg.on_trade(_trade("okx", 55, Decimal(50_000), Decimal(100), "BUY", Decimal("0.01")))
    # Kraken stale sell (timestamp 0 -> age 60s > 20s): MUST be excluded!
    agg.on_trade(_trade("krakenfutures", 0, Decimal(50_000), Decimal(10), "SELL"))

    snap = agg.snapshot(_T0 + timedelta(seconds=60))
    assert snap.active_venues == ("binanceusdm", "okx")
    assert snap.stale_venues == ("krakenfutures",)
    assert snap.total_buy_notional_usdt == Decimal(150_000)
    assert snap.total_sell_notional_usdt == Decimal(0)
    assert snap.world_delta_norm == Decimal(1)
    assert snap.venue_agreement_ratio == Decimal(1)
    assert snap.dominant_venue == "binanceusdm"


def test_quarter_hour_tracker_captures_only_opening_window() -> None:
    tracker = QuarterHourImbalanceTracker(
        "BTC/USDT:USDT",
        opening_window_seconds=60,
        bias_threshold=Decimal("0.20"),
    )
    # Inside opening window [12:00, 12:01): heavy buy
    assert tracker.on_trade(_trade("binanceusdm", 10, Decimal(50_000), Decimal(3), "BUY")) is None
    assert tracker.on_trade(_trade("bybit", 45, Decimal(50_000), Decimal(1), "SELL")) is None
    # Outside opening window (12:05): ignored even if huge sell
    assert tracker.on_trade(_trade("okx", 300, Decimal(50_000), Decimal(50), "SELL")) is None

    # Crossing into next boundary (12:15) emits finalized 12:00 signal -> BULLISH
    sig = tracker.on_trade(_trade("binanceusdm", 900, Decimal(50_100), Decimal(1), "BUY"))
    assert sig is not None
    assert sig.bucket_start_utc == _T0
    assert sig.buy_notional_usdt == Decimal(150_000)
    assert sig.sell_notional_usdt == Decimal(50_000)
    assert sig.imbalance_norm == Decimal("0.5")
    assert sig.venue_count == 2
    assert sig.horizon_bias == "BULLISH"


def test_sanitized_liquidation_monitor_drops_late_events_and_flags_burst() -> None:
    mon = SanitizedLiquidationMonitor(
        "BTC/USDT:USDT",
        max_event_delay_seconds=30,
        burst_window_seconds=60,
        burst_threshold_usdt=Decimal(200_000),
    )

    # Late OKX event arriving 2 hours late -> dropped safely
    late_okx = LiquidationEvent(
        exchange_id="okx",
        symbol="BTC/USDT:USDT",
        event_time_utc=_T0 - timedelta(hours=2),
        received_time_utc=_T0,
        liquidated_side="SHORT",
        price=Decimal(50_000),
        quantity=Decimal(1000),
        contract_size=Decimal("0.01"),
    )
    assert mon.on_liquidation(late_okx) is False

    # Fresh Bybit long liquidation burst: 5 * 50,000 = 250,000 >= 200,000
    fresh_bybit = LiquidationEvent(
        exchange_id="bybit",
        symbol="BTC/USDT:USDT",
        event_time_utc=_T0,
        received_time_utc=_T0 + timedelta(seconds=2),
        liquidated_side="LONG",
        price=Decimal(50_000),
        quantity=Decimal(5),
    )
    assert mon.on_liquidation(fresh_bybit) is True

    snap = mon.snapshot(_T0 + timedelta(seconds=10))
    assert snap.late_events_dropped == 1
    assert snap.contains_bankruptcy_prices is True
    assert snap.sampled_lower_bound_only is True
    assert snap.burst_alert is True
    assert snap.dominant_side == "LONG"
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from src.fundamentals import (
    CryptoFlowAnalyzer,
    CryptoFlowConfig,
    TimestampedMetricPoint,
    compute_coinbase_premium_pct,
    compute_oi_to_mcap_ratio,
    compute_spot_perp_basis_pct,
    compute_spot_to_perp_volume_ratio,
    select_point_in_time_series,
)

_NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)


def test_ratio_helpers_and_zero_guards() -> None:
    assert compute_oi_to_mcap_ratio(Decimal(100), Decimal(2000)) == Decimal("0.05")
    assert compute_oi_to_mcap_ratio(Decimal(100), Decimal(0)) is None
    assert compute_spot_perp_basis_pct(Decimal(50100), Decimal(50000)) == Decimal("0.002")
    assert compute_spot_to_perp_volume_ratio(Decimal(300), Decimal(1000)) == Decimal("0.3")
    assert compute_coinbase_premium_pct(Decimal(50050), Decimal(50000)) == Decimal("0.001")
    assert compute_coinbase_premium_pct(Decimal(50050), Decimal(0)) is None


def test_point_in_time_filter_prevents_lookahead_and_flags_stale_feeds() -> None:
    points = [
        TimestampedMetricPoint(
            observation_at_utc=_NOW - timedelta(days=2),
            available_at_utc=_NOW - timedelta(days=1, hours=20),
            value=Decimal(100),
        ),
        TimestampedMetricPoint(
            observation_at_utc=_NOW,
            available_at_utc=_NOW + timedelta(hours=6),  # future publication -> MUST be excluded!
            value=Decimal(999),
        ),
    ]
    visible, stale = select_point_in_time_series(points, as_of_utc=_NOW, ttl_seconds=86_400)
    assert len(visible) == 1
    assert visible[0].value == Decimal(100)
    assert stale is True


def test_crowded_leverage_institutional_headwind_and_altcoin_drain() -> None:
    cfg = CryptoFlowConfig(
        min_oi_mcap_samples=5,
        oi_crowding_z_threshold=1.5,
        persistent_funding_min_bars=3,
    )
    analyzer = CryptoFlowAnalyzer(cfg)

    oi_history = [Decimal("0.020"), Decimal("0.021"), Decimal("0.019"), Decimal("0.020"), Decimal("0.045")]
    etf_flows = [
        TimestampedMetricPoint(
            observation_at_utc=_NOW - timedelta(days=i),
            available_at_utc=_NOW - timedelta(hours=i * 12 + 2),
            value=Decimal(-150_000_000),
        )
        for i in range(3)
    ]
    snap = analyzer.evaluate(
        as_of_utc=_NOW,
        oi_to_mcap_history=oi_history,
        funding_history=[0.0001, 0.0004, 0.00045, 0.0005],
        perp_price=Decimal(50200),
        spot_price=Decimal(50000),
        spot_volume_usdt=Decimal(100_000_000),
        perp_volume_usdt=Decimal(900_000_000),
        coinbase_usd_price=Decimal(49950),
        offshore_usdt_price=Decimal(50000),
        etf_daily_flows_usdt=etf_flows,
        btc_dominance_roc_pct=Decimal("0.02"),
        alts_above_ema20_pct=Decimal("0.20"),
    )

    assert snap.leverage_crowded is True
    assert snap.institutional_headwind is True
    assert snap.altcoin_drain_active is True
    assert snap.allow_altcoin_longs is False
    assert snap.recommend_tighter_exits is True
    assert snap.flow_risk_multiplier == Decimal("0.5")
    assert snap.stale_feeds == ()


def test_stale_external_feed_degrades_gracefully() -> None:
    analyzer = CryptoFlowAnalyzer(CryptoFlowConfig(etf_flow_ttl_seconds=3600))
    old_etf = [
        TimestampedMetricPoint(
            observation_at_utc=_NOW - timedelta(days=5),
            available_at_utc=_NOW - timedelta(days=4),
            value=Decimal(50_000_000),
        )
    ]
    snap = analyzer.evaluate(as_of_utc=_NOW, etf_daily_flows_usdt=old_etf)
    assert snap.stale_feeds == ("etf_flows",)
    assert snap.etf_cumulative_5d_usdt is None
    assert snap.flow_risk_multiplier == Decimal("0.85")
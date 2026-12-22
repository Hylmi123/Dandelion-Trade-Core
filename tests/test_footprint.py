from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal

import pytest

from src.backtest.models import BacktestBar
from src.microstructure import (
    AdaptiveDollarBarBuilder,
    FootprintConfig,
    IncrementalFootprintAggregator,
    TickTrade,
    VPINTracker,
)
from src.models.schemas import Candle

_T0 = datetime(2026, 12, 22, 14, 0, 0, tzinfo=UTC)


def _tick(
    sec: int,
    price: Decimal,
    qty: Decimal,
    side: Literal["BUY", "SELL"],
) -> TickTrade:
    return TickTrade(
        symbol="BTC/USDT:USDT",
        timestamp=_T0 + timedelta(seconds=sec),
        price=price,
        quantity=qty,
        aggressor_side=side,
    )


def test_footprint_poc_value_area_stacked_imbalance_and_backtest_integration() -> None:
    cfg = FootprintConfig(
        bin_size=Decimal(10),
        value_area_pct=Decimal("0.70"),
        imbalance_ratio_threshold=Decimal("3.0"),
        min_level_volume=Decimal("1.0"),
        absorption_min_total_volume=Decimal(100),
        vpin_bucket_volume=Decimal(10),
        vpin_window_buckets=2,
    )
    agg = IncrementalFootprintAggregator("BTC/USDT:USDT", cfg)

    # Bins: 50000 (sell=1), 50010 (buy=5, sell=1), 50020 (buy=6, sell=1), 50030 (buy=10, sell=2)
    # Diagonal buy imbalances: 50010 vs 50000 (5 >= 3*1), 50020 vs 50010 (6 >= 3*1),
    # 50030 vs 50020 (10 >= 3*1) -> stacked buy imbalance = 3!
    trades = [
        _tick(0, Decimal(50002), Decimal(1), "SELL"),
        _tick(1, Decimal(50012), Decimal(5), "BUY"),
        _tick(2, Decimal(50014), Decimal(1), "SELL"),
        _tick(3, Decimal(50023), Decimal(6), "BUY"),
        _tick(4, Decimal(50025), Decimal(1), "SELL"),
        _tick(5, Decimal(50031), Decimal(10), "BUY"),
        _tick(6, Decimal(50038), Decimal(2), "SELL"),
    ]
    for trade in trades:
        agg.on_trade(trade)

    stats, diag = agg.finalize_bar()
    assert diag.poc_price == Decimal(50030)
    assert diag.total_volume == Decimal(26)
    assert diag.bar_delta == Decimal(16)
    assert stats.stacked_imbalance_buy_count == 3
    assert stats.val_price <= diag.poc_price <= stats.vah_price
    assert stats.absorption_detected is False
    assert diag.vpin is not None

    # Plugs straight into Enriched BacktestBar
    bar = BacktestBar(
        candle=Candle(
            symbol="BTC/USDT:USDT",
            timeframe="5m",
            timestamp=_T0,
            open=50002.0,
            high=50038.0,
            low=50002.0,
            close=50038.0,
            volume=26.0,
        ),
        mark_price=Decimal(50038),
        footprint=stats,
    )
    assert bar.footprint == stats

    with pytest.raises(ValueError, match="empty footprint"):
        agg.finalize_bar()


def test_absorption_and_cvd_divergence_detection() -> None:
    cfg = FootprintConfig(
        bin_size=Decimal(10),
        absorption_min_total_volume=Decimal(50),
        absorption_body_bins_max=Decimal("1.5"),
        cvd_lookback=4,
        cvd_divergence_z_threshold=1.0,
    )
    agg = IncrementalFootprintAggregator("BTC/USDT:USDT", cfg)

    # First 3 calm bars establish baseline
    for idx in range(3):
        agg.on_trade(_tick(idx * 10, Decimal(50000), Decimal(5), "BUY"))
        agg.on_trade(_tick(idx * 10 + 1, Decimal(50005), Decimal(4), "SELL"))
        agg.finalize_bar()

    # Bar 4: strong upward price jump BUT heavy net aggressive selling -> bullish divergence
    agg.on_trade(_tick(40, Decimal(50000), Decimal(1), "BUY"))
    agg.on_trade(_tick(41, Decimal(50100), Decimal(25), "SELL"))
    stats_div, _ = agg.finalize_bar()
    assert stats_div.cvd_divergence is True

    # Bar 5: massive volume (60) compressed inside narrow body (5 <= 15) -> absorption
    agg.on_trade(_tick(50, Decimal(50100), Decimal(30), "BUY"))
    agg.on_trade(_tick(51, Decimal(50105), Decimal(30), "SELL"))
    stats_abs, _ = agg.finalize_bar()
    assert stats_abs.absorption_detected is True


def test_vpin_tracker_and_adaptive_dollar_bar_builder() -> None:
    # Single large buy trade of 30 fills 3 buckets of size 10 -> VPIN = 1.0
    vpin_one_sided = VPINTracker(bucket_volume=Decimal(10), window_buckets=3)
    assert vpin_one_sided.current_vpin is None
    vpin_one_sided.on_trade(Decimal(30), "BUY")
    assert vpin_one_sided.buckets_completed == 3
    assert vpin_one_sided.current_vpin == Decimal(1)

    # Perfectly balanced buckets -> VPIN = 0.0
    vpin_bal = VPINTracker(bucket_volume=Decimal(10), window_buckets=2)
    for _ in range(2):
        vpin_bal.on_trade(Decimal(5), "BUY")
        vpin_bal.on_trade(Decimal(5), "SELL")
    assert vpin_bal.current_vpin == Decimal(0)

    # Dollar bar emits once cumulative notional >= 100,000 USDT
    builder = AdaptiveDollarBarBuilder(
        symbol="BTC/USDT:USDT",
        dollar_threshold_usdt=Decimal(100_000),
    )
    assert builder.on_trade(_tick(0, Decimal(50000), Decimal(1), "BUY")) is None
    completed = builder.on_trade(_tick(1, Decimal(50000), Decimal(1), "SELL"))
    assert completed is not None
    assert completed.total_notional_usdt == Decimal(100_000)
    assert completed.buy_volume == Decimal(1)
    assert completed.sell_volume == Decimal(1)
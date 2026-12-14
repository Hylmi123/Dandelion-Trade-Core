from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
import talib

from src.indicators import (
    OrderbookImbalanceResult,
    calculate_orderbook_imbalance,
    compute_indicator_payload,
)
from src.models.schemas import Candle, IndicatorPayload, OrderbookLevel, OrderbookSnapshot


def _make_candles(
    count: int,
    *,
    symbol: str = "BTC/USDT:USDT",
    timeframe: str = "1m",
    start_ts: datetime | None = None,
    step_seconds: int = 60,
    base_price: float = 50000.0,
) -> list[Candle]:
    base_time = start_ts or datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
    candles: list[Candle] = []
    for i in range(count):
        wave = math.sin(i * 0.15) * 250.0 + (i * 12.5)
        close_p = base_price + wave
        open_p = close_p - 4.0
        high_p = max(open_p, close_p) + 18.0 + (i % 5) * 2.0
        low_p = min(open_p, close_p) - 16.0 - (i % 4) * 1.5
        volume = 100.0 + (i % 20) * 5.0
        candles.append(
            Candle(
                symbol=symbol,
                timeframe=timeframe,
                timestamp=base_time + timedelta(seconds=i * step_seconds),
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=volume,
            )
        )
    return candles


def _make_orderbook(
    *,
    symbol: str = "BTC/USDT:USDT",
    timestamp: datetime | None = None,
    bids: tuple[tuple[float, float], ...],
    asks: tuple[tuple[float, float], ...],
) -> OrderbookSnapshot:
    ts = timestamp or datetime(2026, 12, 1, 0, 4, 10, tzinfo=timezone.utc)
    return OrderbookSnapshot(
        symbol=symbol,
        timestamp=ts,
        bids=tuple(OrderbookLevel(price=p, quantity=q) for p, q in bids),
        asks=tuple(OrderbookLevel(price=p, quantity=q) for p, q in asks),
    )


def test_normal_250_candles_matches_talib() -> None:
    candles = _make_candles(250)
    last_close = candles[-1].close
    ob = _make_orderbook(
        bids=((last_close - 5.0, 2.0), (last_close - 20.0, 1.5)),
        asks=((last_close + 5.0, 1.0), (last_close + 25.0, 2.5)),
    )

    payload = compute_indicator_payload(candles, orderbook=ob)

    assert isinstance(payload, IndicatorPayload)
    assert payload.symbol == "BTC/USDT:USDT"
    assert payload.timestamp == candles[-1].timestamp
    assert payload.candle_count == 250
    assert payload.close_price == pytest.approx(last_close)

    highs = np.array([c.high for c in candles], dtype=np.float64)
    lows = np.array([c.low for c in candles], dtype=np.float64)
    closes = np.array([c.close for c in candles], dtype=np.float64)

    expected_ema_50 = float(talib.EMA(closes, timeperiod=50)[-1])
    expected_ema_200 = float(talib.EMA(closes, timeperiod=200)[-1])
    expected_rsi_14 = float(talib.RSI(closes, timeperiod=14)[-1])
    expected_adx_14 = float(talib.ADX(highs, lows, closes, timeperiod=14)[-1])
    expected_atr_14 = float(talib.ATR(highs, lows, closes, timeperiod=14)[-1])

    assert payload.ema_50 is not None and math.isfinite(payload.ema_50)
    assert payload.ema_200 is not None and math.isfinite(payload.ema_200)
    assert payload.rsi_14 is not None and 0.0 <= payload.rsi_14 <= 100.0
    assert payload.adx_14 is not None and 0.0 <= payload.adx_14 <= 100.0
    assert payload.atr_14 is not None and payload.atr_14 > 0.0

    assert payload.ema_50 == pytest.approx(expected_ema_50)
    assert payload.ema_200 == pytest.approx(expected_ema_200)
    assert payload.rsi_14 == pytest.approx(expected_rsi_14)
    assert payload.adx_14 == pytest.approx(expected_adx_14)
    assert payload.atr_14 == pytest.approx(expected_atr_14)

    assert payload.available_bid_liquidity_usdt > 0.0
    assert payload.available_ask_liquidity_usdt > 0.0
    assert payload.orderbook_imbalance is not None and payload.orderbook_imbalance > 0.0


def test_minimum_candle_boundaries_14_50_199() -> None:
    candles_14 = _make_candles(14)
    p14 = compute_indicator_payload(candles_14)
    assert p14.candle_count == 14
    assert p14.ema_50 is None
    assert p14.ema_200 is None
    assert p14.rsi_14 is None
    assert p14.adx_14 is None
    assert p14.atr_14 is None

    candles_50 = _make_candles(50)
    p50 = compute_indicator_payload(candles_50)
    assert p50.candle_count == 50
    assert p50.ema_50 is not None
    assert p50.rsi_14 is not None
    assert p50.adx_14 is not None
    assert p50.atr_14 is not None
    assert p50.ema_200 is None

    candles_199 = _make_candles(199)
    p199 = compute_indicator_payload(candles_199)
    assert p199.candle_count == 199
    assert p199.ema_50 is not None
    assert p199.rsi_14 is not None
    assert p199.adx_14 is not None
    assert p199.atr_14 is not None
    assert p199.ema_200 is None


def test_orderbook_imbalance_and_spread_band_edges() -> None:
    # mid_price = (999.0 + 1001.0) / 2.0 = 1000.0
    # 0.5% spread band -> bid >= 995.0, ask <= 1005.0
    ob = _make_orderbook(
        bids=(
            (999.0, 2.0),   # in-band: 999 * 2 = 1998.0
            (995.0, 1.0),   # exact lower boundary in-band: 995 * 1 = 995.0
            (994.9, 10.0),  # out-of-band: excluded
        ),
        asks=(
            (1001.0, 1.0),  # in-band: 1001 * 1 = 1001.0
            (1005.0, 2.0),  # exact upper boundary in-band: 1005 * 2 = 2010.0
            (1005.1, 20.0), # out-of-band: excluded
        ),
    )

    res = calculate_orderbook_imbalance(ob, spread_band_pct=0.005)
    assert isinstance(res, OrderbookImbalanceResult)
    assert res.mid_price == pytest.approx(1000.0)
    expected_bid_liq = 999.0 * 2.0 + 995.0 * 1.0
    expected_ask_liq = 1001.0 * 1.0 + 1005.0 * 2.0
    assert res.available_bid_liquidity_usdt == pytest.approx(expected_bid_liq)
    assert res.available_ask_liquidity_usdt == pytest.approx(expected_ask_liq)
    assert res.orderbook_imbalance == pytest.approx(expected_bid_liq / expected_ask_liq)

    # Zero liquidity inside band on ask side -> imbalance must be None
    zero_ask_in_band_ob = _make_orderbook(
        bids=((999.0, 2.0),),
        asks=((1020.0, 5.0),),  # outside 0.5% band (max 1004.5)
    )
    zero_res = calculate_orderbook_imbalance(zero_ask_in_band_ob, spread_band_pct=0.005)
    assert zero_res.available_bid_liquidity_usdt == pytest.approx(1998.0)
    assert zero_res.available_ask_liquidity_usdt == pytest.approx(0.0)
    assert zero_res.orderbook_imbalance is None

    # orderbook=None on compute_indicator_payload
    candles = _make_candles(60)
    payload_no_ob = compute_indicator_payload(candles, orderbook=None)
    assert payload_no_ob.orderbook_imbalance is None
    assert payload_no_ob.available_bid_liquidity_usdt == 0.0
    assert payload_no_ob.available_ask_liquidity_usdt == 0.0


def test_validation_errors() -> None:
    # Empty candles
    with pytest.raises(ValueError):
        compute_indicator_payload([])

    # Duplicate / non-increasing timestamps
    candles = _make_candles(20)
    dup_ts_candles = list(candles)
    dup_ts_candles[-1] = Candle(
        symbol=candles[-2].symbol,
        timeframe=candles[-2].timeframe,
        timestamp=candles[-2].timestamp,
        open=candles[-1].open,
        high=candles[-1].high,
        low=candles[-1].low,
        close=candles[-1].close,
        volume=candles[-1].volume,
    )
    with pytest.raises(ValueError):
        compute_indicator_payload(dup_ts_candles)

    back_ts_candles = list(candles)
    back_ts_candles[-1] = Candle(
        symbol=candles[-2].symbol,
        timeframe=candles[-2].timeframe,
        timestamp=candles[-2].timestamp - timedelta(seconds=1),
        open=candles[-1].open,
        high=candles[-1].high,
        low=candles[-1].low,
        close=candles[-1].close,
        volume=candles[-1].volume,
    )
    with pytest.raises(ValueError):
        compute_indicator_payload(back_ts_candles)

    # Symbol mismatch between candle and orderbook
    mismatched_ob = _make_orderbook(
        symbol="ETH/USDT:USDT",
        timestamp=candles[-1].timestamp,
        bids=((50000.0, 1.0),),
        asks=((50010.0, 1.0),),
    )
    with pytest.raises(ValueError):
        compute_indicator_payload(candles, orderbook=mismatched_ob)

    # Symbol mismatch across candles
    mismatched_candles = list(candles)
    mismatched_candles[-1] = Candle(
        symbol="ETH/USDT:USDT",
        timeframe=candles[-1].timeframe,
        timestamp=candles[-1].timestamp,
        open=candles[-1].open,
        high=candles[-1].high,
        low=candles[-1].low,
        close=candles[-1].close,
        volume=candles[-1].volume,
    )
    with pytest.raises(ValueError):
        compute_indicator_payload(mismatched_candles)

    # NaN price in candle
    nan_candles = list(candles)
    nan_candles[-1] = Candle(
        symbol=candles[-1].symbol,
        timeframe=candles[-1].timeframe,
        timestamp=candles[-1].timestamp,
        open=candles[-1].open,
        high=candles[-1].high,
        low=candles[-1].low,
        close=float("nan"),
        volume=candles[-1].volume,
    )
    with pytest.raises(ValueError):
        compute_indicator_payload(nan_candles)

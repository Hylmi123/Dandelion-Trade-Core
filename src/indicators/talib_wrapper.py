from __future__ import annotations

import math
from collections.abc import Sequence
from decimal import Decimal

import numpy as np
import talib
from pydantic import BaseModel, ConfigDict

from src.models.schemas import Candle, IndicatorPayload, OrderbookSnapshot


class OrderbookImbalanceResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    mid_price: float
    available_bid_liquidity_usdt: float
    available_ask_liquidity_usdt: float
    orderbook_imbalance: float | None


def _is_valid_positive_finite(value: float) -> bool:
    return math.isfinite(value) and value > 0.0


def _validate_candles(candles: Sequence[Candle]) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    if len(candles) == 0:
        raise ValueError("Candles sequence must not be empty.")

    expected_symbol = candles[0].symbol
    opens: list[float] = []
    highs: list[float] = []
    lows: list[float] = []
    closes: list[float] = []

    for idx, candle in enumerate(candles):
        if candle.symbol != expected_symbol:
            raise ValueError(
                f"Inconsistent candle symbol at index {idx}: expected '{expected_symbol}', got '{candle.symbol}'."
            )

        if idx > 0 and candle.timestamp <= candles[idx - 1].timestamp:
            raise ValueError(
                f"Candle timestamps must be strictly increasing: index {idx - 1} ({candles[idx - 1].timestamp}) "
                f">= index {idx} ({candle.timestamp})."
            )

        for field_name, val in (
            ("open", candle.open),
            ("high", candle.high),
            ("low", candle.low),
            ("close", candle.close),
        ):
            if not _is_valid_positive_finite(val):
                raise ValueError(f"Invalid {field_name} price at index {idx}: {val!r}.")

        opens.append(float(candle.open))
        highs.append(float(candle.high))
        lows.append(float(candle.low))
        closes.append(float(candle.close))

    return (
        np.asarray(opens, dtype=np.float64),
        np.asarray(highs, dtype=np.float64),
        np.asarray(lows, dtype=np.float64),
        np.asarray(closes, dtype=np.float64),
    )


def _extract_last_finite_float(series: np.ndarray, clamp_min: float | None = None, clamp_max: float | None = None) -> float | None:
    if series.size == 0:
        return None
    last_val = float(series[-1])
    if not math.isfinite(last_val):
        return None
    if clamp_min is not None:
        last_val = max(clamp_min, last_val)
    if clamp_max is not None:
        last_val = min(clamp_max, last_val)
    return last_val


def calculate_orderbook_imbalance(
    orderbook: OrderbookSnapshot,
    spread_band_pct: float = 0.005,
) -> OrderbookImbalanceResult:
    if not math.isfinite(spread_band_pct) or spread_band_pct < 0.0:
        raise ValueError(
            f"spread_band_pct must be a finite non-negative float, got {spread_band_pct!r}."
        )

    if len(orderbook.bids) == 0 or len(orderbook.asks) == 0:
        raise ValueError("Orderbook must contain at least one bid and one ask level.")

    best_bid = max(level.price for level in orderbook.bids)
    best_ask = min(level.price for level in orderbook.asks)

    if not (_is_valid_positive_finite(best_bid) and _is_valid_positive_finite(best_ask)):
        raise ValueError(
            f"Invalid best bid/ask prices: best_bid={best_bid!r}, best_ask={best_ask!r}."
        )

    if best_ask < best_bid:
        raise ValueError(f"Crossed orderbook: best_ask ({best_ask}) < best_bid ({best_bid}).")

    best_bid_d = Decimal(str(best_bid))
    best_ask_d = Decimal(str(best_ask))
    band_d = Decimal(str(spread_band_pct))
    mid_price_d = (best_bid_d + best_ask_d) / Decimal(2)
    min_bid_price_d = mid_price_d * (Decimal(1) - band_d)
    max_ask_price_d = mid_price_d * (Decimal(1) + band_d)

    bid_liquidity_d = Decimal(0)
    for level in orderbook.bids:
        if not (math.isfinite(level.price) and math.isfinite(level.quantity)):
            raise ValueError("Orderbook bid contains non-finite price or quantity.")
        price_d = Decimal(str(level.price))
        if price_d >= min_bid_price_d:
            bid_liquidity_d += price_d * Decimal(str(level.quantity))

    ask_liquidity_d = Decimal(0)
    for level in orderbook.asks:
        if not (math.isfinite(level.price) and math.isfinite(level.quantity)):
            raise ValueError("Orderbook ask contains non-finite price or quantity.")
        price_d = Decimal(str(level.price))
        if price_d <= max_ask_price_d:
            ask_liquidity_d += price_d * Decimal(str(level.quantity))

    if bid_liquidity_d == Decimal(0) or ask_liquidity_d == Decimal(0):
        imbalance: float | None = None
    else:
        imbalance = float(bid_liquidity_d / ask_liquidity_d)

    return OrderbookImbalanceResult(
        mid_price=float(mid_price_d),
        available_bid_liquidity_usdt=float(bid_liquidity_d),
        available_ask_liquidity_usdt=float(ask_liquidity_d),
        orderbook_imbalance=imbalance,
    )


def compute_indicator_payload(
    candles: Sequence[Candle],
    orderbook: OrderbookSnapshot | None = None,
    *,
    ema_fast: int = 50,
    ema_slow: int = 200,
    rsi_period: int = 14,
    adx_period: int = 14,
    atr_period: int = 14,
    spread_band_pct: float = 0.005,
) -> IndicatorPayload:
    if ema_fast <= 0 or ema_slow <= 0 or rsi_period <= 0 or adx_period <= 0 or atr_period <= 0:
        raise ValueError("All indicator periods must be positive integers.")

    _, highs, lows, closes = _validate_candles(candles)
    candle_count = len(candles)
    last_candle = candles[-1]

    if orderbook is not None and orderbook.symbol != last_candle.symbol:
        raise ValueError(
            f"Orderbook symbol '{orderbook.symbol}' does not match latest candle symbol '{last_candle.symbol}'."
        )

    if candle_count >= ema_fast:
        ema_fast_series = talib.EMA(closes, timeperiod=ema_fast)
        ema_fast_val = _extract_last_finite_float(ema_fast_series)
    else:
        ema_fast_val = None

    if candle_count >= ema_slow:
        ema_slow_series = talib.EMA(closes, timeperiod=ema_slow)
        ema_slow_val = _extract_last_finite_float(ema_slow_series)
    else:
        ema_slow_val = None

    if candle_count >= rsi_period + 1:
        rsi_series = talib.RSI(closes, timeperiod=rsi_period)
        rsi_val = _extract_last_finite_float(rsi_series, clamp_min=0.0, clamp_max=100.0)
    else:
        rsi_val = None

    if candle_count >= adx_period * 2:
        adx_series = talib.ADX(highs, lows, closes, timeperiod=adx_period)
        adx_val = _extract_last_finite_float(adx_series, clamp_min=0.0, clamp_max=100.0)
    else:
        adx_val = None

    if candle_count >= atr_period + 1:
        atr_series = talib.ATR(highs, lows, closes, timeperiod=atr_period)
        atr_val = _extract_last_finite_float(atr_series)
        if atr_val is not None and atr_val <= 0.0:
            atr_val = None
    else:
        atr_val = None

    if orderbook is not None:
        ob_result = calculate_orderbook_imbalance(orderbook, spread_band_pct=spread_band_pct)
        orderbook_imbalance = ob_result.orderbook_imbalance
        available_bid_liquidity_usdt = ob_result.available_bid_liquidity_usdt
        available_ask_liquidity_usdt = ob_result.available_ask_liquidity_usdt
    else:
        orderbook_imbalance = None
        available_bid_liquidity_usdt = 0.0
        available_ask_liquidity_usdt = 0.0

    return IndicatorPayload(
        symbol=last_candle.symbol,
        timestamp=last_candle.timestamp,
        candle_count=candle_count,
        close_price=float(last_candle.close),
        ema_50=ema_fast_val,
        ema_200=ema_slow_val,
        rsi_14=rsi_val,
        adx_14=adx_val,
        atr_14=atr_val,
        orderbook_imbalance=orderbook_imbalance,
        available_ask_liquidity_usdt=available_ask_liquidity_usdt,
        available_bid_liquidity_usdt=available_bid_liquidity_usdt,
    )

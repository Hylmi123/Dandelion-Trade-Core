import math
from collections import deque
from datetime import UTC, datetime
from decimal import ROUND_FLOOR, Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.backtest.models import FootprintBarStats


def _ensure_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be a timezone-aware UTC datetime, got {value!r}.")
    return value.astimezone(UTC)


def _floor_to_bin(price: Decimal, bin_size: Decimal) -> Decimal:
    return (price / bin_size).to_integral_value(rounding=ROUND_FLOOR) * bin_size


def _safe_zscore(values: deque[float], min_samples: int) -> float | None:
    if len(values) < min_samples:
        return None
    min_v = min(values)
    max_v = max(values)
    if min_v == max_v or math.isclose(min_v, max_v, rel_tol=1e-9, abs_tol=1e-12):
        return None
    n = float(len(values))
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / n
    if var <= 1e-15:
        return None
    return (values[-1] - mean) / math.sqrt(var)


class TickTrade(BaseModel):
    """Normalized aggressor-tagged tick trade (from ccxt trades/aggTrades stream)."""

    model_config = ConfigDict(frozen=True)

    symbol: str = Field(..., min_length=3)
    timestamp: datetime
    price: Decimal = Field(..., gt=Decimal(0))
    quantity: Decimal = Field(..., gt=Decimal(0))
    aggressor_side: Literal["BUY", "SELL"]

    @field_validator("timestamp")
    @classmethod
    def _validate_utc(cls, value: datetime) -> datetime:
        return _ensure_utc(value, "TickTrade.timestamp")


class FootprintConfig(BaseModel):
    """Configuration for incremental price-binned footprint stats and VPIN toxicity."""

    model_config = ConfigDict(frozen=True)

    bin_size: Decimal = Field(..., gt=Decimal(0))
    value_area_pct: Decimal = Field(default=Decimal("0.70"), gt=Decimal(0), le=Decimal(1))
    imbalance_ratio_threshold: Decimal = Field(default=Decimal("3.0"), gt=Decimal(1))
    min_level_volume: Decimal = Field(default=Decimal("0.1"), gt=Decimal(0))
    absorption_min_total_volume: Decimal = Field(default=Decimal(50), gt=Decimal(0))
    absorption_body_bins_max: Decimal = Field(default=Decimal("1.5"), gt=Decimal(0))
    cvd_lookback: int = Field(default=20, ge=4)
    cvd_divergence_z_threshold: float = Field(default=1.5, gt=0.0)
    vpin_bucket_volume: Decimal = Field(default=Decimal(50), gt=Decimal(0))
    vpin_window_buckets: int = Field(default=20, ge=2)


class FootprintDiagnostics(BaseModel):
    """Extended order-flow telemetry accompanying FootprintBarStats."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    open_price: Decimal | None
    high_price: Decimal | None
    low_price: Decimal | None
    close_price: Decimal | None
    poc_price: Decimal | None
    total_volume: Decimal
    total_buy_volume: Decimal
    total_sell_volume: Decimal
    bar_delta: Decimal
    cvd: Decimal
    vpin: Decimal | None
    absorption_ratio: Decimal
    trade_count: int


class DollarBarRecord(BaseModel):
    """Completed information-driven dollar bar sampled when cumulative notional hits target."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    open_timestamp: datetime
    close_timestamp: datetime
    open_price: Decimal
    high_price: Decimal
    low_price: Decimal
    close_price: Decimal
    total_volume: Decimal
    total_notional_usdt: Decimal
    buy_volume: Decimal
    sell_volume: Decimal
    trade_count: int


class VPINTracker:
    """O(1) streaming Volume-Synchronized Probability of Informed Trading tracker."""

    def __init__(self, *, bucket_volume: Decimal, window_buckets: int) -> None:
        if bucket_volume <= Decimal(0):
            raise ValueError("bucket_volume must be > 0.")
        if window_buckets < 2:
            raise ValueError("window_buckets must be >= 2.")
        self._bucket_volume = bucket_volume
        self._window_buckets = window_buckets
        self._curr_buy = Decimal(0)
        self._curr_sell = Decimal(0)
        self._bucket_imbalances: deque[Decimal] = deque(maxlen=window_buckets)

    def on_trade(self, quantity: Decimal, aggressor_side: Literal["BUY", "SELL"]) -> None:
        remaining = quantity
        while remaining > Decimal(0):
            filled = self._curr_buy + self._curr_sell
            space = self._bucket_volume - filled
            take = min(remaining, space)
            if aggressor_side == "BUY":
                self._curr_buy += take
            else:
                self._curr_sell += take
            remaining -= take

            if self._curr_buy + self._curr_sell >= self._bucket_volume:
                self._bucket_imbalances.append(abs(self._curr_buy - self._curr_sell))
                self._curr_buy = Decimal(0)
                self._curr_sell = Decimal(0)

    @property
    def buckets_completed(self) -> int:
        return len(self._bucket_imbalances)

    @property
    def current_vpin(self) -> Decimal | None:
        if len(self._bucket_imbalances) < self._window_buckets:
            return None
        total_imb = sum(self._bucket_imbalances, Decimal(0))
        denom = self._bucket_volume * Decimal(self._window_buckets)
        vpin = total_imb / denom
        return min(Decimal(1), max(Decimal(0), vpin))


class AdaptiveDollarBarBuilder:
    """Information-driven bar builder sampling when cumulative notional clears threshold."""

    def __init__(self, *, symbol: str, dollar_threshold_usdt: Decimal) -> None:
        if dollar_threshold_usdt <= Decimal(0):
            raise ValueError("dollar_threshold_usdt must be > 0.")
        self._symbol = symbol
        self._threshold = dollar_threshold_usdt
        self._reset()

    def _reset(self) -> None:
        self._open_ts: datetime | None = None
        self._open_p: Decimal | None = None
        self._high_p: Decimal | None = None
        self._low_p: Decimal | None = None
        self._close_p: Decimal | None = None
        self._vol = Decimal(0)
        self._notional = Decimal(0)
        self._buy_vol = Decimal(0)
        self._sell_vol = Decimal(0)
        self._count = 0

    def update_threshold(self, new_threshold_usdt: Decimal) -> None:
        if new_threshold_usdt <= Decimal(0):
            raise ValueError("new_threshold_usdt must be > 0.")
        self._threshold = new_threshold_usdt

    def on_trade(self, trade: TickTrade) -> DollarBarRecord | None:
        if trade.symbol != self._symbol:
            raise ValueError(f"Symbol mismatch: expected '{self._symbol}', got '{trade.symbol}'.")

        notional = trade.price * trade.quantity
        if self._open_p is None:
            self._open_ts = trade.timestamp
            self._open_p = trade.price
            self._high_p = trade.price
            self._low_p = trade.price
        else:
            self._high_p = max(self._high_p or trade.price, trade.price)
            self._low_p = min(self._low_p or trade.price, trade.price)

        self._close_p = trade.price
        self._vol += trade.quantity
        self._notional += notional
        if trade.aggressor_side == "BUY":
            self._buy_vol += trade.quantity
        else:
            self._sell_vol += trade.quantity
        self._count += 1

        if self._notional >= self._threshold:
            assert (
                self._open_ts is not None
                and self._open_p is not None
                and self._high_p is not None
                and self._low_p is not None
                and self._close_p is not None
            )
            bar = DollarBarRecord(
                symbol=self._symbol,
                open_timestamp=self._open_ts,
                close_timestamp=trade.timestamp,
                open_price=self._open_p,
                high_price=self._high_p,
                low_price=self._low_p,
                close_price=self._close_p,
                total_volume=self._vol,
                total_notional_usdt=self._notional,
                buy_volume=self._buy_vol,
                sell_volume=self._sell_vol,
                trade_count=self._count,
            )
            self._reset()
            return bar
        return None


def _compute_value_area(
    sorted_prices: list[Decimal],
    bins: dict[Decimal, tuple[Decimal, Decimal]],
    poc_price: Decimal,
    total_volume: Decimal,
    value_area_pct: Decimal,
) -> tuple[Decimal, Decimal]:
    target = total_volume * value_area_pct
    poc_idx = sorted_prices.index(poc_price)
    low_idx = poc_idx
    high_idx = poc_idx
    poc_buy, poc_sell = bins[poc_price]
    cum_vol = poc_buy + poc_sell

    while cum_vol < target and (low_idx > 0 or high_idx < len(sorted_prices) - 1):
        upper_vol = (
            bins[sorted_prices[high_idx + 1]][0] + bins[sorted_prices[high_idx + 1]][1]
            if high_idx + 1 < len(sorted_prices)
            else Decimal(-1)
        )
        lower_vol = (
            bins[sorted_prices[low_idx - 1]][0] + bins[sorted_prices[low_idx - 1]][1]
            if low_idx - 1 >= 0
            else Decimal(-1)
        )
        if upper_vol >= lower_vol and high_idx + 1 < len(sorted_prices):
            high_idx += 1
            cum_vol += upper_vol
        elif low_idx - 1 >= 0:
            low_idx -= 1
            cum_vol += lower_vol
        else:
            break

    return sorted_prices[low_idx], sorted_prices[high_idx]


def _compute_stacked_imbalances(
    sorted_prices: list[Decimal],
    bins: dict[Decimal, tuple[Decimal, Decimal]],
    *,
    bin_size: Decimal,
    ratio_threshold: Decimal,
    min_level_volume: Decimal,
) -> tuple[int, int]:
    curr_buy_stack = 0
    max_buy_stack = 0
    curr_sell_stack = 0
    max_sell_stack = 0

    for i in range(1, len(sorted_prices)):
        prev_p = sorted_prices[i - 1]
        curr_p = sorted_prices[i]
        if curr_p - prev_p != bin_size:
            curr_buy_stack = 0
            curr_sell_stack = 0
            continue

        _prev_buy, prev_sell = bins[prev_p]
        curr_buy, _curr_sell = bins[curr_p]

        buy_imb = curr_buy >= min_level_volume and (
            prev_sell == Decimal(0) or curr_buy >= prev_sell * ratio_threshold
        )
        sell_imb = prev_sell >= min_level_volume and (
            curr_buy == Decimal(0) or prev_sell >= curr_buy * ratio_threshold
        )

        curr_buy_stack = curr_buy_stack + 1 if buy_imb else 0
        curr_sell_stack = curr_sell_stack + 1 if sell_imb else 0
        max_buy_stack = max(max_buy_stack, curr_buy_stack)
        max_sell_stack = max(max_sell_stack, curr_sell_stack)

    return max_buy_stack, max_sell_stack


class IncrementalFootprintAggregator:
    """O(1)-per-tick causal footprint aggregator producing BacktestBar.footprint stats."""

    def __init__(self, symbol: str, config: FootprintConfig) -> None:
        self._symbol = symbol
        self._config = config
        self._vpin = VPINTracker(
            bucket_volume=config.vpin_bucket_volume,
            window_buckets=config.vpin_window_buckets,
        )
        self._cvd = Decimal(0)
        self._price_ret_history: deque[float] = deque(maxlen=config.cvd_lookback)
        self._bar_delta_history: deque[float] = deque(maxlen=config.cvd_lookback)
        self._reset_bar()

    def _reset_bar(self) -> None:
        self._bins: dict[Decimal, tuple[Decimal, Decimal]] = {}
        self._open_p: Decimal | None = None
        self._high_p: Decimal | None = None
        self._low_p: Decimal | None = None
        self._close_p: Decimal | None = None
        self._total_buy = Decimal(0)
        self._total_sell = Decimal(0)
        self._trade_count = 0

    @property
    def current_cvd(self) -> Decimal:
        return self._cvd

    @property
    def current_vpin(self) -> Decimal | None:
        return self._vpin.current_vpin

    def on_trade(self, trade: TickTrade) -> None:
        """Ingest one tick trade in O(1) time without retaining raw tick arrays."""
        if trade.symbol != self._symbol:
            raise ValueError(f"Symbol mismatch: expected '{self._symbol}', got '{trade.symbol}'.")

        bin_price = _floor_to_bin(trade.price, self._config.bin_size)
        prev_buy, prev_sell = self._bins.get(bin_price, (Decimal(0), Decimal(0)))
        if trade.aggressor_side == "BUY":
            self._bins[bin_price] = (prev_buy + trade.quantity, prev_sell)
            self._total_buy += trade.quantity
        else:
            self._bins[bin_price] = (prev_buy, prev_sell + trade.quantity)
            self._total_sell += trade.quantity

        if self._open_p is None:
            self._open_p = trade.price
            self._high_p = trade.price
            self._low_p = trade.price
        else:
            self._high_p = max(self._high_p or trade.price, trade.price)
            self._low_p = min(self._low_p or trade.price, trade.price)

        self._close_p = trade.price
        self._trade_count += 1
        self._vpin.on_trade(trade.quantity, trade.aggressor_side)

    def finalize_bar(self) -> tuple[FootprintBarStats, FootprintDiagnostics]:
        """Finalize current bar into FootprintBarStats and reset bar accumulators."""
        if (
            not self._bins
            or self._open_p is None
            or self._high_p is None
            or self._low_p is None
            or self._close_p is None
        ):
            raise ValueError("Cannot finalize an empty footprint bar with zero trades.")

        total_vol = self._total_buy + self._total_sell
        bar_delta = self._total_buy - self._total_sell
        delta_norm = (
            min(Decimal(1), max(Decimal(-1), bar_delta / total_vol))
            if total_vol > Decimal(0)
            else Decimal(0)
        )
        self._cvd += bar_delta

        sorted_prices = sorted(self._bins.keys())
        poc_price = sorted_prices[0]
        poc_vol = Decimal(-1)
        for p in sorted_prices:
            level_vol = self._bins[p][0] + self._bins[p][1]
            if level_vol > poc_vol:
                poc_vol = level_vol
                poc_price = p

        price_range = self._high_p - self._low_p
        relative_poc = (
            min(Decimal(1), max(Decimal(0), (poc_price - self._low_p) / price_range))
            if price_range > Decimal(0)
            else Decimal("0.5")
        )
        val_price, vah_price = _compute_value_area(
            sorted_prices,
            self._bins,
            poc_price,
            total_vol,
            self._config.value_area_pct,
        )
        max_buy_stack, max_sell_stack = _compute_stacked_imbalances(
            sorted_prices,
            self._bins,
            bin_size=self._config.bin_size,
            ratio_threshold=self._config.imbalance_ratio_threshold,
            min_level_volume=self._config.min_level_volume,
        )

        body = abs(self._close_p - self._open_p)
        denom_body = max(body, self._config.bin_size)
        absorption_ratio = total_vol / denom_body
        absorption_detected = (
            total_vol >= self._config.absorption_min_total_volume
            and body <= self._config.bin_size * self._config.absorption_body_bins_max
        )

        bar_ret = float((self._close_p - self._open_p) / self._open_p)
        self._price_ret_history.append(bar_ret)
        self._bar_delta_history.append(float(bar_delta))
        price_z = _safe_zscore(self._price_ret_history, self._config.cvd_lookback)
        delta_z = _safe_zscore(self._bar_delta_history, self._config.cvd_lookback)
        thresh = self._config.cvd_divergence_z_threshold
        cvd_divergence = False
        if price_z is not None and delta_z is not None:
            bearish_div = price_z >= thresh and delta_z <= -thresh
            bullish_div = price_z <= -thresh and delta_z >= thresh
            cvd_divergence = bearish_div or bullish_div

        stats = FootprintBarStats(
            delta_norm=delta_norm,
            cvd_divergence=cvd_divergence,
            relative_poc=relative_poc,
            vah_price=vah_price,
            val_price=val_price,
            stacked_imbalance_buy_count=max_buy_stack,
            stacked_imbalance_sell_count=max_sell_stack,
            absorption_detected=absorption_detected,
        )
        diagnostics = FootprintDiagnostics(
            symbol=self._symbol,
            open_price=self._open_p,
            high_price=self._high_p,
            low_price=self._low_p,
            close_price=self._close_p,
            poc_price=poc_price,
            total_volume=total_vol,
            total_buy_volume=self._total_buy,
            total_sell_volume=self._total_sell,
            bar_delta=bar_delta,
            cvd=self._cvd,
            vpin=self._vpin.current_vpin,
            absorption_ratio=absorption_ratio,
            trade_count=self._trade_count,
        )
        self._reset_bar()
        return stats, diagnostics
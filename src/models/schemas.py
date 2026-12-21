from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _ensure_utc_datetime(value: datetime, field_name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be a timezone-aware UTC datetime, got {value!r}.")
    return value.astimezone(UTC)


class MarketType(str, Enum):
    """Supported isolated market architectures."""

    CEX_PERPETUAL_FUTURES = "cex_perpetual_futures"


class SignalAction(str, Enum):
    """Deterministic trade decision outputs."""

    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"


class OrderSide(str, Enum):
    """Order execution direction."""

    LONG = "LONG"
    SHORT = "SHORT"


class OrderStatus(str, Enum):
    """Lifecycle status of a simulated or live order."""

    OPEN = "OPEN"
    FILLED = "FILLED"
    CLOSED_TP = "CLOSED_TP"
    CLOSED_SL = "CLOSED_SL"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"


class StrategyRegime(str, Enum):
    """Mutually exclusive strategy regimes to prevent contradictory rule combinations."""

    TREND_PULLBACK = "trend_pullback"
    MOMENTUM_BREAKOUT = "momentum_breakout"
    MEAN_REVERSION = "mean_reversion"


class RuleOperator(str, Enum):
    """Mathematical comparison operators for rule evaluation."""

    GT = "gt"
    GTE = "gte"
    LT = "lt"
    LTE = "lte"
    BETWEEN = "between"


class Candle(BaseModel):
    """Single OHLCV candlestick bar for CEX Perpetual Futures."""

    model_config = ConfigDict(frozen=True)

    symbol: str = Field(..., min_length=3, description="Unified CCXT symbol, e.g., BTC/USDT:USDT")
    timeframe: str = Field(..., min_length=2, description="Candle timeframe, e.g., 15m, 1h")
    timestamp: datetime = Field(..., description="UTC candle open timestamp")
    open: float = Field(..., gt=0.0)
    high: float = Field(..., gt=0.0)
    low: float = Field(..., gt=0.0)
    close: float = Field(..., gt=0.0)
    volume: float = Field(..., ge=0.0)

    @field_validator("timestamp")
    @classmethod
    def validate_utc_timestamp(cls, value: datetime) -> datetime:
        return _ensure_utc_datetime(value, "Candle.timestamp")

    @model_validator(mode="after")
    def validate_ohlc_bounds(self) -> Candle:
        if self.high < max(self.open, self.close, self.low):
            raise ValueError("Candle high cannot be lower than open, close, or low.")
        if self.low > min(self.open, self.close, self.high):
            raise ValueError("Candle low cannot be higher than open, close, or high.")
        return self


class OrderbookLevel(BaseModel):
    """Single price-quantity level in a centralized orderbook."""

    model_config = ConfigDict(frozen=True)

    price: float = Field(..., gt=0.0)
    quantity: float = Field(..., gt=0.0, description="Base asset quantity at this price level")


class OrderbookSnapshot(BaseModel):
    """L2 orderbook snapshot for liquidity depth and imbalance calculations."""

    model_config = ConfigDict(frozen=True)

    symbol: str = Field(..., min_length=3)
    timestamp: datetime
    bids: tuple[OrderbookLevel, ...] = Field(..., min_length=1)
    asks: tuple[OrderbookLevel, ...] = Field(..., min_length=1)

    @field_validator("timestamp")
    @classmethod
    def validate_utc_timestamp(cls, value: datetime) -> datetime:
        return _ensure_utc_datetime(value, "OrderbookSnapshot.timestamp")

    @model_validator(mode="after")
    def validate_spread_and_ordering(self) -> OrderbookSnapshot:
        for idx in range(1, len(self.bids)):
            if self.bids[idx].price > self.bids[idx - 1].price:
                raise ValueError(
                    f"Orderbook bids must be sorted descending: index {idx - 1} "
                    f"({self.bids[idx - 1].price}) < index {idx} ({self.bids[idx].price})."
                )
        for idx in range(1, len(self.asks)):
            if self.asks[idx].price < self.asks[idx - 1].price:
                raise ValueError(
                    f"Orderbook asks must be sorted ascending: index {idx - 1} "
                    f"({self.asks[idx - 1].price}) > index {idx} ({self.asks[idx].price})."
                )

        best_bid = self.bids[0].price
        best_ask = self.asks[0].price
        if best_bid >= best_ask:
            raise ValueError(
                f"Crossed or locked orderbook detected: best_bid ({best_bid}) >= "
                f"best_ask ({best_ask})."
            )
        return self


class IndicatorPayload(BaseModel):
    """Standardized output from the TA-Lib indicator pipeline and orderbook analyzer."""

    model_config = ConfigDict(frozen=True)

    symbol: str = Field(..., min_length=3)
    timestamp: datetime
    candle_count: int = Field(..., ge=0)
    close_price: float = Field(..., gt=0.0)
    ema_50: float | None = Field(default=None, description="None if candle_count < 50")
    ema_200: float | None = Field(default=None, description="None if candle_count < 200")
    rsi_14: float | None = Field(default=None, ge=0.0, le=100.0)
    adx_14: float | None = Field(default=None, ge=0.0, le=100.0)
    atr_14: float | None = Field(default=None, gt=0.0)
    orderbook_imbalance: float | None = Field(
        default=None,
        gt=0.0,
        description="Bid/Ask notional liquidity ratio within 0.5% spread",
    )
    available_ask_liquidity_usdt: float = Field(..., ge=0.0)
    available_bid_liquidity_usdt: float = Field(..., ge=0.0)

    @field_validator("timestamp")
    @classmethod
    def validate_utc_timestamp(cls, value: datetime) -> datetime:
        return _ensure_utc_datetime(value, "IndicatorPayload.timestamp")


class ScoringRule(BaseModel):
    """User-configured deterministic rule contributing to the 0-100 confluence score."""

    model_config = ConfigDict(frozen=True)

    rule_id: str = Field(..., min_length=2)
    description: str = Field(..., min_length=3)
    regime: StrategyRegime
    direction: Literal["LONG", "SHORT"]
    metric: Literal[
        "price_vs_ema200_pct",
        "price_vs_ema50_pct",
        "rsi_14",
        "adx_14",
        "orderbook_imbalance",
    ]
    operator: RuleOperator
    threshold_min: float
    threshold_max: float | None = None
    weight: float = Field(..., gt=0.0, le=100.0)

    @model_validator(mode="after")
    def validate_range_threshold(self) -> ScoringRule:
        if self.operator == RuleOperator.BETWEEN:
            if self.threshold_max is None:
                raise ValueError("threshold_max is required when operator is 'between'.")
            if self.threshold_min >= self.threshold_max:
                raise ValueError("threshold_min must be strictly less than threshold_max.")
        return self


class RuleEvaluationDetail(BaseModel):
    """Audit trail for a single rule's evaluation result."""

    model_config = ConfigDict(frozen=True)

    rule_id: str
    passed: bool
    observed_value: float | None
    points_awarded: float = Field(..., ge=0.0)
    max_points: float = Field(..., gt=0.0)
    reason: str


class SignalDecision(BaseModel):
    """Final deterministic decision emitted by the Weighted Confluence Scoring Engine."""

    model_config = ConfigDict(frozen=True)

    decision_id: UUID = Field(default_factory=uuid4)
    market_type: MarketType = MarketType.CEX_PERPETUAL_FUTURES
    symbol: str
    timestamp: datetime
    regime: StrategyRegime
    action: SignalAction
    total_score: float = Field(..., ge=0.0, le=100.0)
    activation_threshold: float = Field(..., gt=0.0, le=100.0)
    breakdown: tuple[RuleEvaluationDetail, ...]
    rejection_reason: str | None = None

    @field_validator("timestamp")
    @classmethod
    def validate_utc_timestamp(cls, value: datetime) -> datetime:
        return _ensure_utc_datetime(value, "SignalDecision.timestamp")


class PositionSizingResult(BaseModel):
    """Output of the liquidity-aware ATR position sizer."""

    model_config = ConfigDict(frozen=True)

    approved: bool
    side: OrderSide
    entry_price: float = Field(..., gt=0.0)
    stop_loss_price: float = Field(..., gt=0.0)
    take_profit_price: float = Field(..., gt=0.0)
    requested_notional_usdt: float = Field(..., ge=0.0)
    approved_notional_usdt: float = Field(..., ge=0.0)
    approved_quantity: float = Field(..., ge=0.0)
    liquidity_cap_usdt: float = Field(..., ge=0.0)
    capped_by_liquidity: bool
    rejection_reason: str | None = None


class PaperOrder(BaseModel):
    """Simulated order record for event-driven paper trading."""

    model_config = ConfigDict(frozen=True)

    order_id: UUID = Field(default_factory=uuid4)
    decision_id: UUID
    symbol: str
    side: OrderSide
    status: OrderStatus
    entry_timestamp: datetime
    entry_price: float = Field(..., gt=0.0)
    stop_loss_price: float = Field(..., gt=0.0)
    take_profit_price: float = Field(..., gt=0.0)
    quantity: float = Field(..., gt=0.0)
    notional_usdt: float = Field(..., gt=0.0)
    entry_fee_usdt: float = Field(..., ge=0.0)
    exit_timestamp: datetime | None = None
    exit_price: float | None = Field(default=None, gt=0.0)
    exit_fee_usdt: float = Field(default=0.0, ge=0.0)
    realized_pnl_usdt: float = Field(default=0.0)

    @field_validator("entry_timestamp")
    @classmethod
    def validate_entry_utc(cls, value: datetime) -> datetime:
        return _ensure_utc_datetime(value, "PaperOrder.entry_timestamp")

    @field_validator("exit_timestamp")
    @classmethod
    def validate_exit_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return _ensure_utc_datetime(value, "PaperOrder.exit_timestamp")
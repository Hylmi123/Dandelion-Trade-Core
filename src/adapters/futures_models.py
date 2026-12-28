from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from decimal import (
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    Decimal,
    InvalidOperation,
)
from enum import IntEnum
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.models.schemas import MarketType, OrderbookSnapshot

ClockFn = Callable[[], datetime]
SleepFn = Callable[[float], Awaitable[None]]
PriceRoundingMode = Literal["down", "up", "nearest"]


class CCXTPrecisionMode(IntEnum):
    """CCXT precisionMode enum values mirrored for strict typing."""

    DECIMAL_PLACES = 2
    SIGNIFICANT_DIGITS = 3
    TICK_SIZE = 4


class FuturesAdapterError(Exception):
    """Base exception for all CEX perpetual futures adapter failures."""


class MarketIsolationError(FuturesAdapterError):
    """Raised when a market/symbol violates CEX linear perpetual futures isolation."""


class DataIntegrityError(FuturesAdapterError):
    """Raised when market data fails validation (staleness, ordering, OHLC, NaN)."""


class ExchangeRetryableError(FuturesAdapterError):
    """Raised for transient exchange/network/rate-limit errors after retries."""


class ExchangeFatalError(FuturesAdapterError):
    """Raised for non-retryable exchange API errors."""


class CCXTFuturesClientProtocol(Protocol):
    """Minimal async interface required from a ccxt.async_support exchange client."""

    precisionMode: int

    async def load_markets(self, reload: bool = False) -> Mapping[str, Mapping[str, object]]: ...

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str = "1m",
        since: int | None = None,
        limit: int | None = None,
    ) -> Sequence[Sequence[object]]: ...

    async def fetch_order_book(
        self,
        symbol: str,
        limit: int | None = None,
    ) -> Mapping[str, object]: ...

    async def fetch_funding_rate(self, symbol: str) -> Mapping[str, object]: ...

    async def fetch_mark_price(self, symbol: str) -> Mapping[str, object]: ...

    async def close(self) -> None: ...


def quantize_to_step(value: Decimal, step: Decimal, rounding_mode: str) -> Decimal:
    """Round value to an exact multiple of any positive step/tick size."""
    try:
        steps = (value / step).to_integral_value(rounding=rounding_mode)
        return steps * step
    except InvalidOperation as exc:
        raise ValueError(
            f"Decimal precision overflow while rounding {value} to step {step}."
        ) from exc


class FuturesAdapterConfig(BaseModel):
    """Validated runtime configuration for CCXTFuturesAdapter."""

    model_config = ConfigDict(frozen=True)

    exchange_id: str = Field(..., min_length=2)
    allowed_settle_currencies: tuple[str, ...] = Field(default=("USDT",), min_length=1)
    max_orderbook_age_ms: int = Field(default=5_000, gt=0)
    max_future_skew_ms: int = Field(default=2_000, ge=0)
    require_exchange_timestamp: bool = Field(default=True)
    orderbook_qty_is_contracts: bool = Field(default=False)
    max_spread_pct: Decimal | None = Field(default=Decimal("0.02"), gt=Decimal(0))
    max_retries: int = Field(default=3, ge=0, le=10)
    base_backoff_ms: int = Field(default=200, gt=0)
    max_backoff_ms: int = Field(default=5_000, gt=0)

    @model_validator(mode="after")
    def _validate_bounds(self) -> "FuturesAdapterConfig":
        if self.max_backoff_ms < self.base_backoff_ms:
            raise ValueError("max_backoff_ms must be >= base_backoff_ms.")
        normalized = tuple(c.upper().strip() for c in self.allowed_settle_currencies if c.strip())
        if len(normalized) == 0:
            raise ValueError("allowed_settle_currencies must contain at least one valid currency.")
        return self


class InstrumentMetadata(BaseModel):
    """Exact Decimal instrument specification for a linear CEX perpetual futures contract."""

    model_config = ConfigDict(frozen=True)

    market_type: MarketType = MarketType.CEX_PERPETUAL_FUTURES
    symbol: str = Field(..., min_length=3)
    base: str = Field(..., min_length=1)
    quote: str = Field(..., min_length=1)
    settle: str = Field(..., min_length=1)
    contract_size: Decimal = Field(..., gt=Decimal(0))
    quantity_step: Decimal = Field(..., gt=Decimal(0))
    price_tick: Decimal = Field(..., gt=Decimal(0))
    min_amount: Decimal | None = Field(default=None, gt=Decimal(0))
    max_amount: Decimal | None = Field(default=None, gt=Decimal(0))
    min_notional_usdt: Decimal | None = Field(default=None, ge=Decimal(0))
    maker_fee: Decimal | None = Field(default=None)
    taker_fee: Decimal | None = Field(default=None)
    max_leverage: Decimal | None = Field(default=None, gt=Decimal(0))
    is_linear: Literal[True] = True
    is_swap: Literal[True] = True

    def round_quantity_floor(self, quantity: Decimal) -> Decimal:
        """Floor quantity down to an exact multiple of quantity_step."""
        if not quantity.is_finite() or quantity <= Decimal(0):
            return Decimal(0)
        return quantize_to_step(quantity, self.quantity_step, ROUND_DOWN)

    def round_price_to_tick(
        self,
        price: Decimal,
        *,
        rounding: PriceRoundingMode = "nearest",
    ) -> Decimal:
        """Round price to an exact multiple of price_tick for any tick size."""
        if not price.is_finite() or price <= Decimal(0):
            raise ValueError(f"Price must be finite and > 0, got {price!r}.")
        rounding_map = {
            "down": ROUND_FLOOR,
            "up": ROUND_CEILING,
            "nearest": ROUND_HALF_EVEN,
        }
        rounded = quantize_to_step(price, self.price_tick, rounding_map[rounding])
        if rounded <= Decimal(0):
            raise ValueError(
                f"Rounded price ({rounded}) is non-positive for "
                f"price={price}, tick={self.price_tick}."
            )
        return rounded

    def normalize_orderbook_base_qty(
        self,
        raw_quantity: Decimal,
        *,
        qty_is_contracts: bool,
    ) -> Decimal:
        """Convert exchange orderbook level size into base-asset quantity."""
        if not raw_quantity.is_finite() or raw_quantity <= Decimal(0):
            raise DataIntegrityError(f"Invalid orderbook quantity: {raw_quantity!r}.")
        return raw_quantity * self.contract_size if qty_is_contracts else raw_quantity


class ValidatedOrderbook(BaseModel):
    """Phase 1 OrderbookSnapshot paired with exact Decimal microstructure diagnostics."""

    model_config = ConfigDict(frozen=True)

    snapshot: OrderbookSnapshot
    best_bid: Decimal = Field(..., gt=Decimal(0))
    best_ask: Decimal = Field(..., gt=Decimal(0))
    mid_price: Decimal = Field(..., gt=Decimal(0))
    spread_pct: Decimal = Field(..., gt=Decimal(0))
    age_ms: int
    raw_timestamp_ms: int | None = None


class FundingRateInfo(BaseModel):
    """Perpetual futures funding rate snapshot."""

    model_config = ConfigDict(frozen=True)

    symbol: str = Field(..., min_length=3)
    timestamp: datetime
    funding_rate: Decimal
    mark_price: Decimal | None = Field(default=None, gt=Decimal(0))
    index_price: Decimal | None = Field(default=None, gt=Decimal(0))
    next_funding_timestamp: datetime | None = None


class MarkPriceInfo(BaseModel):
    """Perpetual futures mark/index price snapshot."""

    model_config = ConfigDict(frozen=True)

    symbol: str = Field(..., min_length=3)
    timestamp: datetime
    mark_price: Decimal = Field(..., gt=Decimal(0))
    index_price: Decimal | None = Field(default=None, gt=Decimal(0))
    basis_pct: Decimal | None = None


class FuturesMarketState(BaseModel):
    """Combined validated market state snapshot for downstream execution."""

    model_config = ConfigDict(frozen=True)

    metadata: InstrumentMetadata
    orderbook: ValidatedOrderbook
    mark_price: MarkPriceInfo
    funding_rate: FundingRateInfo
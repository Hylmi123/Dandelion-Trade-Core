from __future__ import annotations

import asyncio
import importlib
import logging
import math
import random
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import (
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    Decimal,
    InvalidOperation,
)
from enum import IntEnum
from typing import Literal, Protocol, Self, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.models.schemas import (
    Candle,
    MarketType,
    OrderbookLevel,
    OrderbookSnapshot,
)

logger = logging.getLogger(__name__)

ClockFn = Callable[[], datetime]
SleepFn = Callable[[float], Awaitable[None]]
PriceRoundingMode = Literal["down", "up", "nearest"]

_TIMEFRAME_PATTERN = re.compile(r"^([1-9]\d*)([mhdwM])$")
_DECIMAL_ZERO = Decimal(0)
_DECIMAL_ONE = Decimal(1)

_RETRYABLE_ERROR_NAMES = frozenset(
    {
        "NetworkError",
        "RequestTimeout",
        "ExchangeNotAvailable",
        "RateLimitExceeded",
        "DDoSProtection",
        "OnMaintenance",
    }
)
_FATAL_ERROR_NAMES = frozenset(
    {
        "AuthenticationError",
        "PermissionDenied",
        "AccountSuspended",
        "BadSymbol",
        "BadRequest",
        "InvalidOrder",
        "InsufficientFunds",
        "NotSupported",
    }
)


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


class FuturesAdapterConfig(BaseModel):
    """Validated runtime configuration for CCXTFuturesAdapter."""

    model_config = ConfigDict(frozen=True)

    exchange_id: str = Field(..., min_length=2)
    allowed_settle_currencies: tuple[str, ...] = Field(default=("USDT",), min_length=1)
    max_orderbook_age_ms: int = Field(default=5_000, gt=0)
    max_future_skew_ms: int = Field(default=2_000, ge=0)
    require_exchange_timestamp: bool = Field(default=True)
    orderbook_qty_is_contracts: bool = Field(default=False)
    max_spread_pct: Decimal | None = Field(default=Decimal("0.02"), gt=_DECIMAL_ZERO)
    max_retries: int = Field(default=3, ge=0, le=10)
    base_backoff_ms: int = Field(default=200, gt=0)
    max_backoff_ms: int = Field(default=5_000, gt=0)

    @model_validator(mode="after")
    def _validate_bounds(self) -> FuturesAdapterConfig:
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
    contract_size: Decimal = Field(..., gt=_DECIMAL_ZERO)
    quantity_step: Decimal = Field(..., gt=_DECIMAL_ZERO)
    price_tick: Decimal = Field(..., gt=_DECIMAL_ZERO)
    min_amount: Decimal | None = Field(default=None, gt=_DECIMAL_ZERO)
    max_amount: Decimal | None = Field(default=None, gt=_DECIMAL_ZERO)
    min_notional_usdt: Decimal | None = Field(default=None, ge=_DECIMAL_ZERO)
    maker_fee: Decimal | None = Field(default=None)
    taker_fee: Decimal | None = Field(default=None)
    max_leverage: Decimal | None = Field(default=None, gt=_DECIMAL_ZERO)
    is_linear: Literal[True] = True
    is_swap: Literal[True] = True

    def round_quantity_floor(self, quantity: Decimal) -> Decimal:
        """Floor quantity down to an exact multiple of quantity_step."""
        if not quantity.is_finite() or quantity <= _DECIMAL_ZERO:
            return _DECIMAL_ZERO
        return _quantize_to_step(quantity, self.quantity_step, ROUND_DOWN)

    def round_price_to_tick(
        self,
        price: Decimal,
        *,
        rounding: PriceRoundingMode = "nearest",
    ) -> Decimal:
        """Round price to an exact multiple of price_tick for any tick size."""
        if not price.is_finite() or price <= _DECIMAL_ZERO:
            raise ValueError(f"Price must be finite and > 0, got {price!r}.")
        rounding_map = {
            "down": ROUND_FLOOR,
            "up": ROUND_CEILING,
            "nearest": ROUND_HALF_EVEN,
        }
        rounded = _quantize_to_step(price, self.price_tick, rounding_map[rounding])
        if rounded <= _DECIMAL_ZERO:
            raise ValueError(
                f"Rounded price ({rounded}) is non-positive for price={price}, tick={self.price_tick}."
            )
        return rounded

    def normalize_orderbook_base_qty(
        self,
        raw_quantity: Decimal,
        *,
        qty_is_contracts: bool,
    ) -> Decimal:
        """Convert exchange orderbook level size into base-asset quantity."""
        if not raw_quantity.is_finite() or raw_quantity <= _DECIMAL_ZERO:
            raise DataIntegrityError(f"Invalid orderbook quantity: {raw_quantity!r}.")
        return raw_quantity * self.contract_size if qty_is_contracts else raw_quantity


class ValidatedOrderbook(BaseModel):
    """Phase 1 OrderbookSnapshot paired with exact Decimal microstructure diagnostics."""

    model_config = ConfigDict(frozen=True)

    snapshot: OrderbookSnapshot
    best_bid: Decimal = Field(..., gt=_DECIMAL_ZERO)
    best_ask: Decimal = Field(..., gt=_DECIMAL_ZERO)
    mid_price: Decimal = Field(..., gt=_DECIMAL_ZERO)
    spread_pct: Decimal = Field(..., gt=_DECIMAL_ZERO)
    age_ms: int
    raw_timestamp_ms: int | None = None


class FundingRateInfo(BaseModel):
    """Perpetual futures funding rate snapshot."""

    model_config = ConfigDict(frozen=True)

    symbol: str = Field(..., min_length=3)
    timestamp: datetime
    funding_rate: Decimal
    mark_price: Decimal | None = Field(default=None, gt=_DECIMAL_ZERO)
    index_price: Decimal | None = Field(default=None, gt=_DECIMAL_ZERO)
    next_funding_timestamp: datetime | None = None


class MarkPriceInfo(BaseModel):
    """Perpetual futures mark/index price snapshot."""

    model_config = ConfigDict(frozen=True)

    symbol: str = Field(..., min_length=3)
    timestamp: datetime
    mark_price: Decimal = Field(..., gt=_DECIMAL_ZERO)
    index_price: Decimal | None = Field(default=None, gt=_DECIMAL_ZERO)
    basis_pct: Decimal | None = None


class FuturesMarketState(BaseModel):
    """Combined validated market state snapshot for downstream Phase 2B/2C execution."""

    model_config = ConfigDict(frozen=True)

    metadata: InstrumentMetadata
    orderbook: ValidatedOrderbook
    mark_price: MarkPriceInfo
    funding_rate: FundingRateInfo


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _ensure_utc(dt: datetime, label: str) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise DataIntegrityError(f"{label} must be timezone-aware UTC datetime, got {dt!r}.")
    return dt.astimezone(UTC)


def _ms_to_utc(timestamp_ms: int) -> datetime:
    return datetime.fromtimestamp(timestamp_ms / 1000.0, tz=UTC)


def _to_decimal(value: object, field_name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise DataIntegrityError(f"Field '{field_name}' cannot be converted to Decimal: {value!r}.")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise DataIntegrityError(f"Field '{field_name}' is non-finite float: {value!r}.")
        dec = Decimal(str(value))
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise DataIntegrityError(f"Field '{field_name}' is an empty string.")
        try:
            dec = Decimal(stripped)
        except InvalidOperation as exc:
            raise DataIntegrityError(
                f"Field '{field_name}' is not a valid decimal string: {value!r}."
            ) from exc
    else:
        raise DataIntegrityError(
            f"Unsupported type for Decimal field '{field_name}': {type(value).__name__}."
        )

    if not dec.is_finite():
        raise DataIntegrityError(f"Field '{field_name}' must be finite Decimal, got {dec!r}.")
    return dec


def _to_optional_decimal(value: object, field_name: str) -> Decimal | None:
    if value is None:
        return None
    return _to_decimal(value, field_name)


def _to_int_ms(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DataIntegrityError(f"Field '{field_name}' must be numeric timestamp ms, got {value!r}.")
    if isinstance(value, float) and not math.isfinite(value):
        raise DataIntegrityError(f"Field '{field_name}' is non-finite timestamp: {value!r}.")
    return int(value)


def _quantize_to_step(value: Decimal, step: Decimal, rounding_mode: str) -> Decimal:
    try:
        steps = (value / step).to_integral_value(rounding=rounding_mode)
        return steps * step
    except InvalidOperation as exc:
        raise ValueError(
            f"Decimal precision overflow while rounding {value} to step {step}."
        ) from exc


def _resolve_precision_step(
    raw_value: object,
    precision_mode: int,
    field_name: str,
) -> Decimal:
    if raw_value is None:
        raise DataIntegrityError(f"Missing required market precision field '{field_name}'.")

    if precision_mode == CCXTPrecisionMode.TICK_SIZE:
        step = _to_decimal(raw_value, field_name)
        if step <= _DECIMAL_ZERO:
            raise DataIntegrityError(f"Precision '{field_name}' must be > 0, got {step}.")
        return step

    if precision_mode == CCXTPrecisionMode.DECIMAL_PLACES:
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
            raise DataIntegrityError(
                f"DECIMAL_PLACES precision '{field_name}' must be numeric integer, got {raw_value!r}."
            )
        if isinstance(raw_value, float) and (not math.isfinite(raw_value) or not raw_value.is_integer()):
            raise DataIntegrityError(
                f"DECIMAL_PLACES precision '{field_name}' must be an exact integer, got {raw_value!r}."
            )
        places = int(raw_value)
        if places < 0 or places > 18:
            raise DataIntegrityError(
                f"DECIMAL_PLACES precision '{field_name}' out of range [0, 18]: {places}."
            )
        return _DECIMAL_ONE.scaleb(-places)

    raise MarketIsolationError(
        f"Unsupported ccxt precisionMode ({precision_mode}) for '{field_name}'. "
        "Only TICK_SIZE (4) and DECIMAL_PLACES (2) are supported."
    )


def _parse_timeframe_duration(timeframe: str) -> timedelta:
    match = _TIMEFRAME_PATTERN.match(timeframe.strip())
    if match is None:
        raise ValueError(f"Invalid candle timeframe format: {timeframe!r}.")
    amount = int(match.group(1))
    unit = match.group(2)
    if unit == "m":
        return timedelta(minutes=amount)
    if unit == "h":
        return timedelta(hours=amount)
    if unit == "d":
        return timedelta(days=amount)
    if unit == "w":
        return timedelta(weeks=amount)
    # Approximate calendar month conservatively (31 days) to avoid treating forming bar as closed.
    return timedelta(days=31 * amount)


def _get_nested_mapping(parent: Mapping[str, object], key: str) -> Mapping[str, object]:
    val = parent.get(key)
    if isinstance(val, Mapping):
        return cast(Mapping[str, object], val)
    return {}


def _classify_exception(exc: Exception) -> FuturesAdapterError:
    if isinstance(exc, FuturesAdapterError):
        return exc

    class_names = {cls.__name__ for cls in type(exc).__mro__}
    if class_names & _RETRYABLE_ERROR_NAMES or isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return ExchangeRetryableError(f"Retryable exchange error ({type(exc).__name__}): {exc}")
    if class_names & _FATAL_ERROR_NAMES:
        return ExchangeFatalError(f"Fatal exchange error ({type(exc).__name__}): {exc}")
    return ExchangeFatalError(f"Unexpected exchange error ({type(exc).__name__}): {exc}")


class CCXTFuturesAdapter:
    """Async deterministic adapter strictly isolated to CEX linear perpetual futures."""

    def __init__(
        self,
        client: CCXTFuturesClientProtocol,
        config: FuturesAdapterConfig,
        *,
        clock: ClockFn | None = None,
        sleep: SleepFn | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._client: CCXTFuturesClientProtocol = client
        self._config: FuturesAdapterConfig = config
        self._clock: ClockFn = clock or _utc_now
        self._sleep: SleepFn = sleep or asyncio.sleep
        self._rng: random.Random = rng or random.Random()
        self._allowed_settle: frozenset[str] = frozenset(
            c.upper().strip() for c in config.allowed_settle_currencies
        )
        self._metadata_cache: dict[str, InstrumentMetadata] = {}

    @property
    def config(self) -> FuturesAdapterConfig:
        return self._config

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.close()

    async def close(self) -> None:
        await self._client.close()

    async def _call_with_retry(
        self,
        operation_name: str,
        fn: Callable[[], Awaitable[object]],
    ) -> object:
        max_attempts = self._config.max_retries + 1
        last_error: ExchangeRetryableError | None = None

        for attempt in range(max_attempts):
            try:
                return await fn()
            except Exception as exc:
                classified = _classify_exception(exc)
                if not isinstance(classified, ExchangeRetryableError):
                    raise classified from exc
                last_error = classified
                if attempt >= self._config.max_retries:
                    break
                raw_delay_ms = min(
                    self._config.max_backoff_ms,
                    self._config.base_backoff_ms * (2**attempt),
                )
                jitter_factor = 0.8 + (self._rng.random() * 0.4)
                delay_seconds = (raw_delay_ms * jitter_factor) / 1000.0
                logger.warning(
                    "Retrying exchange call",
                    extra={
                        "exchange_id": self._config.exchange_id,
                        "operation": operation_name,
                        "attempt": attempt + 1,
                        "max_attempts": max_attempts,
                        "delay_s": round(delay_seconds, 4),
                    },
                )
                await self._sleep(delay_seconds)

        assert last_error is not None
        raise ExchangeRetryableError(
            f"{operation_name} failed after {max_attempts} attempts: {last_error}"
        ) from last_error

    def _validate_symbol_format(self, symbol: str) -> None:
        clean = symbol.strip()
        if not clean or "/" not in clean or ":" not in clean:
            raise MarketIsolationError(
                f"Symbol '{symbol}' rejected: expected unified perpetual futures format "
                "'BASE/QUOTE:SETTLE' (e.g., 'BTC/USDT:USDT')."
            )

    def _parse_instrument_metadata(
        self,
        symbol: str,
        market: Mapping[str, object],
    ) -> InstrumentMetadata:
        self._validate_symbol_format(symbol)

        if market.get("active") is False:
            raise MarketIsolationError(f"Market '{symbol}' is inactive.")
        if market.get("spot") is True:
            raise MarketIsolationError(f"Market '{symbol}' rejected: spot markets are prohibited.")
        if market.get("option") is True:
            raise MarketIsolationError(f"Market '{symbol}' rejected: option markets are prohibited.")
        if market.get("swap") is not True:
            raise MarketIsolationError(
                f"Market '{symbol}' rejected: only perpetual swap contracts are permitted."
            )
        if market.get("linear") is not True or market.get("inverse") is True:
            raise MarketIsolationError(
                f"Market '{symbol}' rejected: only linear perpetual contracts are supported."
            )

        base = str(market.get("base") or "").strip().upper()
        quote = str(market.get("quote") or "").strip().upper()
        settle = str(market.get("settle") or "").strip().upper()
        if not base or not quote or not settle:
            raise MarketIsolationError(
                f"Market '{symbol}' missing base/quote/settle metadata."
            )
        if settle not in self._allowed_settle:
            raise MarketIsolationError(
                f"Market '{symbol}' settle currency '{settle}' not in allowed "
                f"{sorted(self._allowed_settle)}."
            )

        contract_size_raw = market.get("contractSize")
        contract_size = (
            _DECIMAL_ONE
            if contract_size_raw is None
            else _to_decimal(contract_size_raw, "contractSize")
        )
        if contract_size <= _DECIMAL_ZERO:
            raise DataIntegrityError(
                f"Market '{symbol}' contractSize must be > 0, got {contract_size}."
            )

        precision = _get_nested_mapping(market, "precision")
        precision_mode = int(self._client.precisionMode)
        quantity_step = _resolve_precision_step(
            precision.get("amount"),
            precision_mode,
            "precision.amount",
        )
        price_tick = _resolve_precision_step(
            precision.get("price"),
            precision_mode,
            "precision.price",
        )

        limits = _get_nested_mapping(market, "limits")
        amount_limits = _get_nested_mapping(limits, "amount")
        cost_limits = _get_nested_mapping(limits, "cost")
        leverage_limits = _get_nested_mapping(limits, "leverage")

        min_amount = _to_optional_decimal(amount_limits.get("min"), "limits.amount.min")
        max_amount = _to_optional_decimal(amount_limits.get("max"), "limits.amount.max")
        min_notional = _to_optional_decimal(cost_limits.get("min"), "limits.cost.min")
        max_leverage = _to_optional_decimal(leverage_limits.get("max"), "limits.leverage.max")

        if min_amount is not None and min_amount <= _DECIMAL_ZERO:
            min_amount = None
        if max_amount is not None and max_amount <= _DECIMAL_ZERO:
            max_amount = None
        if max_leverage is not None and max_leverage <= _DECIMAL_ZERO:
            max_leverage = None

        maker_fee = _to_optional_decimal(market.get("maker"), "maker")
        taker_fee = _to_optional_decimal(market.get("taker"), "taker")

        return InstrumentMetadata(
            market_type=MarketType.CEX_PERPETUAL_FUTURES,
            symbol=symbol,
            base=base,
            quote=quote,
            settle=settle,
            contract_size=contract_size,
            quantity_step=quantity_step,
            price_tick=price_tick,
            min_amount=min_amount,
            max_amount=max_amount,
            min_notional_usdt=min_notional,
            maker_fee=maker_fee,
            taker_fee=taker_fee,
            max_leverage=max_leverage,
        )

    async def load_instrument_metadata(
        self,
        symbol: str,
        *,
        reload: bool = False,
    ) -> InstrumentMetadata:
        self._validate_symbol_format(symbol)
        if not reload and symbol in self._metadata_cache:
            return self._metadata_cache[symbol]

        raw_markets = await self._call_with_retry(
            "load_markets",
            lambda: self._client.load_markets(reload=reload),
        )
        if not isinstance(raw_markets, Mapping):
            raise DataIntegrityError("load_markets() returned a non-mapping response.")
        market_obj = raw_markets.get(symbol)
        if not isinstance(market_obj, Mapping):
            raise MarketIsolationError(
                f"Symbol '{symbol}' not found on exchange '{self._config.exchange_id}'."
            )

        metadata = self._parse_instrument_metadata(
            symbol,
            cast(Mapping[str, object], market_obj),
        )
        self._metadata_cache[symbol] = metadata
        return metadata

    async def fetch_candles(
        self,
        symbol: str,
        timeframe: str = "1m",
        *,
        since_ms: int | None = None,
        limit: int = 250,
        exclude_unclosed: bool = True,
    ) -> tuple[Candle, ...]:
        self._validate_symbol_format(symbol)
        if limit <= 0:
            raise ValueError(f"limit must be >= 1, got {limit}.")
        tf_duration = _parse_timeframe_duration(timeframe)
        now_utc = _ensure_utc(self._clock(), "clock()")

        raw_rows = await self._call_with_retry(
            "fetch_ohlcv",
            lambda: self._client.fetch_ohlcv(
                symbol,
                timeframe=timeframe,
                since=since_ms,
                limit=limit,
            ),
        )
        if not isinstance(raw_rows, Sequence) or isinstance(raw_rows, (str, bytes)):
            raise DataIntegrityError("fetch_ohlcv() returned an invalid sequence.")

        by_timestamp: dict[datetime, Candle] = {}
        for row in raw_rows:
            if not isinstance(row, Sequence) or len(row) < 6:
                raise DataIntegrityError(f"Malformed OHLCV row for '{symbol}': {row!r}.")
            ts_ms = _to_int_ms(row[0], "ohlcv.timestamp")
            open_dt = _ms_to_utc(ts_ms)
            if exclude_unclosed and (open_dt + tf_duration) > now_utc:
                continue

            open_p = _to_decimal(row[1], "ohlcv.open")
            high_p = _to_decimal(row[2], "ohlcv.high")
            low_p = _to_decimal(row[3], "ohlcv.low")
            close_p = _to_decimal(row[4], "ohlcv.close")
            volume = _to_decimal(row[5], "ohlcv.volume")

            if min(open_p, high_p, low_p, close_p) <= _DECIMAL_ZERO or volume < _DECIMAL_ZERO:
                raise DataIntegrityError(
                    f"Non-positive OHLC or negative volume for '{symbol}' at {open_dt.isoformat()}."
                )
            if high_p < max(open_p, close_p, low_p) or low_p > min(open_p, close_p, high_p):
                raise DataIntegrityError(
                    f"Invalid OHLC bounds for '{symbol}' at {open_dt.isoformat()}: "
                    f"O={open_p}, H={high_p}, L={low_p}, C={close_p}."
                )

            by_timestamp[open_dt] = Candle(
                symbol=symbol,
                timeframe=timeframe,
                timestamp=open_dt,
                open=float(open_p),
                high=float(high_p),
                low=float(low_p),
                close=float(close_p),
                volume=float(volume),
            )

        return tuple(by_timestamp[ts] for ts in sorted(by_timestamp))

    def _aggregate_side_levels(
        self,
        raw_levels: object,
        *,
        side_name: str,
        metadata: InstrumentMetadata,
        descending: bool,
    ) -> list[tuple[Decimal, Decimal]]:
        if not isinstance(raw_levels, Sequence) or isinstance(raw_levels, (str, bytes)):
            raise DataIntegrityError(f"Orderbook '{side_name}' must be a sequence.")

        aggregated: dict[Decimal, Decimal] = {}
        for entry in raw_levels:
            if not isinstance(entry, Sequence) or len(entry) < 2:
                raise DataIntegrityError(f"Malformed orderbook {side_name} level: {entry!r}.")
            price = _to_decimal(entry[0], f"{side_name}.price")
            raw_qty = _to_decimal(entry[1], f"{side_name}.quantity")
            if price <= _DECIMAL_ZERO or raw_qty <= _DECIMAL_ZERO:
                raise DataIntegrityError(
                    f"Orderbook {side_name} level must have positive price and quantity: "
                    f"price={price}, qty={raw_qty}."
                )
            base_qty = metadata.normalize_orderbook_base_qty(
                raw_qty,
                qty_is_contracts=self._config.orderbook_qty_is_contracts,
            )
            aggregated[price] = aggregated.get(price, _DECIMAL_ZERO) + base_qty

        if not aggregated:
            raise DataIntegrityError(f"Orderbook '{side_name}' is empty.")

        sorted_prices = sorted(aggregated.keys(), reverse=descending)
        return [(price, aggregated[price]) for price in sorted_prices]

    async def fetch_orderbook_snapshot(
        self,
        symbol: str,
        *,
        limit: int = 50,
        metadata: InstrumentMetadata | None = None,
    ) -> ValidatedOrderbook:
        if limit <= 0:
            raise ValueError(f"limit must be >= 1, got {limit}.")
        inst = metadata or await self.load_instrument_metadata(symbol)
        if inst.symbol != symbol:
            raise ValueError(
                f"InstrumentMetadata symbol '{inst.symbol}' does not match requested '{symbol}'."
            )

        raw_book = await self._call_with_retry(
            "fetch_order_book",
            lambda: self._client.fetch_order_book(symbol, limit=limit),
        )
        if not isinstance(raw_book, Mapping):
            raise DataIntegrityError("fetch_order_book() returned a non-mapping response.")

        now_utc = _ensure_utc(self._clock(), "clock()")
        raw_ts_obj = raw_book.get("timestamp")
        if raw_ts_obj is None:
            if self._config.require_exchange_timestamp:
                raise DataIntegrityError(
                    f"Orderbook for '{symbol}' missing required exchange timestamp."
                )
            ob_timestamp = now_utc
            raw_timestamp_ms: int | None = None
            age_ms = 0
        else:
            raw_timestamp_ms = _to_int_ms(raw_ts_obj, "orderbook.timestamp")
            ob_timestamp = _ms_to_utc(raw_timestamp_ms)
            age_ms = int((now_utc - ob_timestamp).total_seconds() * 1000.0)
            if age_ms > self._config.max_orderbook_age_ms:
                raise DataIntegrityError(
                    f"Stale orderbook for '{symbol}': age={age_ms}ms > "
                    f"max_orderbook_age_ms={self._config.max_orderbook_age_ms}ms."
                )
            if age_ms < -self._config.max_future_skew_ms:
                raise DataIntegrityError(
                    f"Orderbook timestamp for '{symbol}' is in the future beyond skew limit: "
                    f"age={age_ms}ms < -{self._config.max_future_skew_ms}ms."
                )

        bids_dec = self._aggregate_side_levels(
            raw_book.get("bids"),
            side_name="bids",
            metadata=inst,
            descending=True,
        )
        asks_dec = self._aggregate_side_levels(
            raw_book.get("asks"),
            side_name="asks",
            metadata=inst,
            descending=False,
        )

        best_bid = bids_dec[0][0]
        best_ask = asks_dec[0][0]
        if best_bid >= best_ask:
            raise DataIntegrityError(
                f"Crossed or locked orderbook for '{symbol}': "
                f"best_bid={best_bid} >= best_ask={best_ask}."
            )

        mid_price = (best_bid + best_ask) / Decimal(2)
        spread_pct = (best_ask - best_bid) / mid_price
        if self._config.max_spread_pct is not None and spread_pct > self._config.max_spread_pct:
            raise DataIntegrityError(
                f"Abnormal spread for '{symbol}': spread_pct={spread_pct:.6f} > "
                f"max_spread_pct={self._config.max_spread_pct}."
            )

        snapshot = OrderbookSnapshot(
            symbol=symbol,
            timestamp=ob_timestamp,
            bids=tuple(OrderbookLevel(price=float(p), quantity=float(q)) for p, q in bids_dec),
            asks=tuple(OrderbookLevel(price=float(p), quantity=float(q)) for p, q in asks_dec),
        )
        return ValidatedOrderbook(
            snapshot=snapshot,
            best_bid=best_bid,
            best_ask=best_ask,
            mid_price=mid_price,
            spread_pct=spread_pct,
            age_ms=age_ms,
            raw_timestamp_ms=raw_timestamp_ms,
        )

    async def fetch_funding_rate(self, symbol: str) -> FundingRateInfo:
        self._validate_symbol_format(symbol)
        raw = await self._call_with_retry(
            "fetch_funding_rate",
            lambda: self._client.fetch_funding_rate(symbol),
        )
        if not isinstance(raw, Mapping):
            raise DataIntegrityError("fetch_funding_rate() returned a non-mapping response.")

        rate_raw = raw.get("fundingRate")
        if rate_raw is None:
            raise DataIntegrityError(f"Funding rate missing for '{symbol}'.")
        funding_rate = _to_decimal(rate_raw, "fundingRate")

        ts_obj = raw.get("timestamp")
        timestamp = (
            _ensure_utc(self._clock(), "clock()")
            if ts_obj is None
            else _ms_to_utc(_to_int_ms(ts_obj, "fundingRate.timestamp"))
        )
        next_ts_obj = raw.get("nextFundingTimestamp")
        next_funding_ts = (
            None
            if next_ts_obj is None
            else _ms_to_utc(_to_int_ms(next_ts_obj, "nextFundingTimestamp"))
        )
        mark_price = _to_optional_decimal(raw.get("markPrice"), "fundingRate.markPrice")
        index_price = _to_optional_decimal(raw.get("indexPrice"), "fundingRate.indexPrice")

        return FundingRateInfo(
            symbol=symbol,
            timestamp=timestamp,
            funding_rate=funding_rate,
            mark_price=mark_price,
            index_price=index_price,
            next_funding_timestamp=next_funding_ts,
        )

    async def fetch_mark_price(self, symbol: str) -> MarkPriceInfo:
        self._validate_symbol_format(symbol)
        raw = await self._call_with_retry(
            "fetch_mark_price",
            lambda: self._client.fetch_mark_price(symbol),
        )
        if not isinstance(raw, Mapping):
            raise DataIntegrityError("fetch_mark_price() returned a non-mapping response.")

        mark_raw = raw.get("markPrice")
        if mark_raw is None:
            raise DataIntegrityError(f"Mark price missing for '{symbol}'.")
        mark_price = _to_decimal(mark_raw, "markPrice")
        if mark_price <= _DECIMAL_ZERO:
            raise DataIntegrityError(f"Mark price must be > 0 for '{symbol}', got {mark_price}.")

        index_price = _to_optional_decimal(raw.get("indexPrice"), "indexPrice")
        if index_price is not None and index_price <= _DECIMAL_ZERO:
            raise DataIntegrityError(f"Index price must be > 0 for '{symbol}', got {index_price}.")

        basis_pct: Decimal | None = None
        if index_price is not None:
            basis_pct = (mark_price - index_price) / index_price

        ts_obj = raw.get("timestamp")
        timestamp = (
            _ensure_utc(self._clock(), "clock()")
            if ts_obj is None
            else _ms_to_utc(_to_int_ms(ts_obj, "markPrice.timestamp"))
        )
        return MarkPriceInfo(
            symbol=symbol,
            timestamp=timestamp,
            mark_price=mark_price,
            index_price=index_price,
            basis_pct=basis_pct,
        )

    async def fetch_futures_market_state(
        self,
        symbol: str,
        *,
        orderbook_limit: int = 50,
    ) -> FuturesMarketState:
        metadata = await self.load_instrument_metadata(symbol)
        orderbook = await self.fetch_orderbook_snapshot(
            symbol,
            limit=orderbook_limit,
            metadata=metadata,
        )
        mark_price = await self.fetch_mark_price(symbol)
        funding_rate = await self.fetch_funding_rate(symbol)
        return FuturesMarketState(
            metadata=metadata,
            orderbook=orderbook,
            mark_price=mark_price,
            funding_rate=funding_rate,
        )


def create_ccxt_futures_client(
    exchange_id: str,
    *,
    api_key: str | None = None,
    secret: str | None = None,
    password: str | None = None,
    sandbox: bool = False,
    timeout_ms: int = 10_000,
) -> CCXTFuturesClientProtocol:
    """Instantiate a ccxt.async_support client hard-locked to defaultType='swap'."""
    ccxt_async = importlib.import_module("ccxt.async_support")
    exchange_cls = getattr(ccxt_async, exchange_id, None)
    if exchange_cls is None:
        raise MarketIsolationError(f"Unsupported ccxt exchange_id: '{exchange_id}'.")

    params: dict[str, object] = {
        "enableRateLimit": True,
        "timeout": timeout_ms,
        "options": {"defaultType": "swap"},
    }
    if api_key is not None:
        params["apiKey"] = api_key
    if secret is not None:
        params["secret"] = secret
    if password is not None:
        params["password"] = password

    client = exchange_cls(params)
    if sandbox:
        client.set_sandbox_mode(True)
    return cast(CCXTFuturesClientProtocol, client)
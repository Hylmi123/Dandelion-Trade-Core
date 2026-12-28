import math
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import cast

from src.adapters.futures_models import (
    CCXTPrecisionMode,
    DataIntegrityError,
    ExchangeFatalError,
    ExchangeRetryableError,
    FuturesAdapterError,
    InstrumentMetadata,
    MarketIsolationError,
)
from src.models.schemas import MarketType

_TIMEFRAME_PATTERN = re.compile(r"^([1-9]\d*)([mhdwM])$")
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


def utc_now() -> datetime:
    return datetime.now(tz=UTC)


def ensure_utc(dt: datetime, label: str) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise DataIntegrityError(f"{label} must be timezone-aware UTC datetime, got {dt!r}.")
    return dt.astimezone(UTC)


def ms_to_utc(timestamp_ms: int) -> datetime:
    return datetime.fromtimestamp(timestamp_ms / 1000.0, tz=UTC)


def to_decimal(value: object, field_name: str) -> Decimal:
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


def to_optional_decimal(value: object, field_name: str) -> Decimal | None:
    if value is None:
        return None
    return to_decimal(value, field_name)


def to_int_ms(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DataIntegrityError(
            f"Field '{field_name}' must be numeric timestamp ms, got {value!r}."
        )
    if isinstance(value, float) and not math.isfinite(value):
        raise DataIntegrityError(f"Field '{field_name}' is non-finite timestamp: {value!r}.")
    return int(value)


def resolve_precision_step(raw_value: object, precision_mode: int, field_name: str) -> Decimal:
    if raw_value is None:
        raise DataIntegrityError(f"Missing required market precision field '{field_name}'.")

    if precision_mode == CCXTPrecisionMode.TICK_SIZE:
        step = to_decimal(raw_value, field_name)
        if step <= Decimal(0):
            raise DataIntegrityError(f"Precision '{field_name}' must be > 0, got {step}.")
        return step

    if precision_mode == CCXTPrecisionMode.DECIMAL_PLACES:
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
            raise DataIntegrityError(
                f"DECIMAL_PLACES precision '{field_name}' must be numeric integer, "
                f"got {raw_value!r}."
            )
        if isinstance(raw_value, float) and (
            not math.isfinite(raw_value) or not raw_value.is_integer()
        ):
            raise DataIntegrityError(
                f"DECIMAL_PLACES precision '{field_name}' must be an exact integer, "
                f"got {raw_value!r}."
            )
        places = int(raw_value)
        if places < 0 or places > 18:
            raise DataIntegrityError(
                f"DECIMAL_PLACES precision '{field_name}' out of range [0, 18]: {places}."
            )
        return Decimal(1).scaleb(-places)

    raise MarketIsolationError(
        f"Unsupported ccxt precisionMode ({precision_mode}) for '{field_name}'. "
        "Only TICK_SIZE (4) and DECIMAL_PLACES (2) are supported."
    )


def parse_timeframe_duration(timeframe: str) -> timedelta:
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
    return timedelta(days=31 * amount)


def get_nested_mapping(parent: Mapping[str, object], key: str) -> Mapping[str, object]:
    val = parent.get(key)
    if isinstance(val, Mapping):
        return cast(Mapping[str, object], val)
    return {}


def classify_exchange_exception(exc: Exception) -> FuturesAdapterError:
    if isinstance(exc, FuturesAdapterError):
        return exc
    class_names = {cls.__name__ for cls in type(exc).__mro__}
    if bool(class_names & _RETRYABLE_ERROR_NAMES) or isinstance(
        exc, (TimeoutError, ConnectionError, OSError)
    ):
        return ExchangeRetryableError(f"Retryable exchange error ({type(exc).__name__}): {exc}")
    if bool(class_names & _FATAL_ERROR_NAMES):
        return ExchangeFatalError(f"Fatal exchange error ({type(exc).__name__}): {exc}")
    return ExchangeFatalError(f"Unexpected exchange error ({type(exc).__name__}): {exc}")


def validate_symbol_format(symbol: str) -> None:
    clean = symbol.strip()
    if not clean or "/" not in clean or ":" not in clean:
        raise MarketIsolationError(
            f"Symbol '{symbol}' rejected: expected unified perpetual futures format "
            "'BASE/QUOTE:SETTLE' (e.g., 'BTC/USDT:USDT')."
        )


def parse_instrument_metadata(
    symbol: str,
    market: Mapping[str, object],
    *,
    precision_mode: int,
    allowed_settle: frozenset[str],
) -> InstrumentMetadata:
    validate_symbol_format(symbol)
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
        raise MarketIsolationError(f"Market '{symbol}' missing base/quote/settle metadata.")
    if settle not in allowed_settle:
        raise MarketIsolationError(
            f"Market '{symbol}' settle currency '{settle}' not in allowed {sorted(allowed_settle)}."
        )

    contract_size_raw = market.get("contractSize")
    contract_size = (
        Decimal(1) if contract_size_raw is None else to_decimal(contract_size_raw, "contractSize")
    )
    if contract_size <= Decimal(0):
        raise DataIntegrityError(
            f"Market '{symbol}' contractSize must be > 0, got {contract_size}."
        )

    precision = get_nested_mapping(market, "precision")
    quantity_step = resolve_precision_step(
        precision.get("amount"), precision_mode, "precision.amount"
    )
    price_tick = resolve_precision_step(precision.get("price"), precision_mode, "precision.price")

    limits = get_nested_mapping(market, "limits")
    amount_limits = get_nested_mapping(limits, "amount")
    cost_limits = get_nested_mapping(limits, "cost")
    leverage_limits = get_nested_mapping(limits, "leverage")

    min_amount = to_optional_decimal(amount_limits.get("min"), "limits.amount.min")
    max_amount = to_optional_decimal(amount_limits.get("max"), "limits.amount.max")
    min_notional = to_optional_decimal(cost_limits.get("min"), "limits.cost.min")
    max_leverage = to_optional_decimal(leverage_limits.get("max"), "limits.leverage.max")

    if min_amount is not None and min_amount <= Decimal(0):
        min_amount = None
    if max_amount is not None and max_amount <= Decimal(0):
        max_amount = None
    if max_leverage is not None and max_leverage <= Decimal(0):
        max_leverage = None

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
        maker_fee=to_optional_decimal(market.get("maker"), "maker"),
        taker_fee=to_optional_decimal(market.get("taker"), "taker"),
        max_leverage=max_leverage,
    )


def aggregate_orderbook_side_levels(
    raw_levels: object,
    *,
    side_name: str,
    metadata: InstrumentMetadata,
    qty_is_contracts: bool,
    descending: bool,
) -> list[tuple[Decimal, Decimal]]:
    if not isinstance(raw_levels, Sequence) or isinstance(raw_levels, (str, bytes)):
        raise DataIntegrityError(f"Orderbook '{side_name}' must be a sequence.")

    aggregated: dict[Decimal, Decimal] = {}
    for entry in raw_levels:
        if not isinstance(entry, Sequence) or len(entry) < 2:
            raise DataIntegrityError(f"Malformed orderbook {side_name} level: {entry!r}.")
        price = to_decimal(entry[0], f"{side_name}.price")
        raw_qty = to_decimal(entry[1], f"{side_name}.quantity")
        if price <= Decimal(0) or raw_qty <= Decimal(0):
            raise DataIntegrityError(
                f"Orderbook {side_name} level must have positive price and quantity: "
                f"price={price}, qty={raw_qty}."
            )
        base_qty = metadata.normalize_orderbook_base_qty(
            raw_qty,
            qty_is_contracts=qty_is_contracts,
        )
        aggregated[price] = aggregated.get(price, Decimal(0)) + base_qty

    if not aggregated:
        raise DataIntegrityError(f"Orderbook '{side_name}' is empty.")

    return [(price, aggregated[price]) for price in sorted(aggregated.keys(), reverse=descending)]
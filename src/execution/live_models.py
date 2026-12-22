import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.execution.multi_account_allocator import StrategySleeve
from src.fees.fee_registry import ExecutionRole
from src.models.schemas import OrderSide

ClockFn = Callable[[], datetime]
SleepFn = Callable[[float], Awaitable[None]]
TriggerPriceType = Literal["mark_price", "last_price"]


def utc_now() -> datetime:
    return datetime.now(tz=UTC)


def ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"Clock must return timezone-aware UTC datetime, got {dt!r}.")
    return dt.astimezone(UTC)


def to_decimal_safe(value: object, default: Decimal = Decimal(0)) -> Decimal:
    if value is None or isinstance(value, bool):
        return default
    try:
        if isinstance(value, Decimal):
            dec = value
        elif isinstance(value, int):
            dec = Decimal(value)
        elif isinstance(value, float):
            if not math.isfinite(value):
                return default
            dec = Decimal(str(value))
        elif isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return default
            dec = Decimal(stripped)
        else:
            return default
    except InvalidOperation:
        return default
    return dec if dec.is_finite() else default


def to_optional_decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    dec = to_decimal_safe(value, default=Decimal("NaN"))
    return dec if dec.is_finite() else None


class LiveExecutorError(Exception):
    """Base exception for live execution failures."""


class LiveOrderClientProtocol(Protocol):
    """Minimal async ccxt-compatible interface required for live perpetual order execution."""

    async def create_order(
        self,
        symbol: str,
        order_type: str,
        side: str,
        amount: float,
        price: float | None = None,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]: ...

    async def fetch_order(
        self,
        order_id: str,
        symbol: str,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]: ...

    async def cancel_order(
        self,
        order_id: str,
        symbol: str,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]: ...

    async def fetch_open_orders(
        self,
        symbol: str | None = None,
    ) -> Sequence[Mapping[str, object]]: ...

    async def fetch_positions(
        self,
        symbols: Sequence[str] | None = None,
    ) -> Sequence[Mapping[str, object]]: ...


class ExecutionOutcome(str, Enum):
    """Terminal execution classification emitted into telemetry logs."""

    FILLED = "FILLED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    TIMED_OUT_UNFILLED = "TIMED_OUT_UNFILLED"
    POST_ONLY_REJECTED = "POST_ONLY_REJECTED"
    BLOCKED_CIRCUIT_BREAKER = "BLOCKED_CIRCUIT_BREAKER"
    DUPLICATE_IGNORED = "DUPLICATE_IGNORED"
    FAILED = "FAILED"
    EMERGENCY_CLOSED = "EMERGENCY_CLOSED"
    UNPROTECTED_CRITICAL = "UNPROTECTED_CRITICAL"


class LiveExecutorConfig(BaseModel):
    """Execution, timeout, protection, and fail-safe configuration."""

    model_config = ConfigDict(frozen=True)

    post_only: bool = Field(default=True)
    post_only_offset_ticks: int = Field(default=0, ge=0, le=20)
    limit_order_timeout_ms: int = Field(default=3_000, gt=0)
    poll_interval_ms: int = Field(default=250, gt=0)
    sl_trigger_price_type: TriggerPriceType = Field(default="mark_price")
    tp_as_post_only_limit: bool = Field(default=True)
    max_sl_retries: int = Field(default=2, ge=0, le=5)
    sl_retry_backoff_ms: int = Field(default=150, gt=0)
    emergency_close_on_sl_failure: bool = Field(default=True)
    cancel_orphan_protection_orders: bool = Field(default=True)
    max_consecutive_errors: int = Field(default=3, ge=1, le=50)
    max_daily_drawdown_pct: Decimal = Field(default=Decimal("0.05"), gt=Decimal(0))

    @model_validator(mode="after")
    def _validate_bounds(self) -> "LiveExecutorConfig":
        if self.poll_interval_ms > self.limit_order_timeout_ms:
            raise ValueError("poll_interval_ms must be <= limit_order_timeout_ms.")
        if not self.max_daily_drawdown_pct.is_finite() or self.max_daily_drawdown_pct > Decimal(1):
            raise ValueError("max_daily_drawdown_pct must be finite and within (0, 1].")
        return self


class ExecutionTelemetry(BaseModel):
    """Immutable rich execution record feeding Tri-Layer V3.5 & TimescaleDB audit logs."""

    model_config = ConfigDict(frozen=True)

    wave_id: str
    client_order_id: str
    account_id: str
    sleeve: StrategySleeve
    symbol: str
    side: OrderSide
    outcome: ExecutionOutcome
    exchange_order_id: str | None = None
    requested_quantity: Decimal
    filled_quantity: Decimal
    fill_ratio: Decimal
    intended_price: Decimal
    avg_fill_price: Decimal | None = None
    mark_price_at_entry: Decimal | None = None
    funding_rate_at_entry: Decimal | None = None
    spread_pct_at_submit: Decimal
    realized_slippage_bps: Decimal | None = None
    entry_role: ExecutionRole
    maker_assumed: bool
    estimated_fee_usdt: Decimal = Field(default=Decimal(0))
    submit_to_terminal_ms: int = Field(..., ge=0)
    sl_order_id: str | None = None
    tp_order_id: str | None = None
    sl_protected: bool = False
    emergency_close_order_id: str | None = None
    note: str = ""
    recorded_at: datetime


class ManagedPositionSnapshot(BaseModel):
    """Summary of an open exchange position parsed during reconciliation."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    side: OrderSide
    quantity: Decimal = Field(..., gt=Decimal(0))
    entry_price: Decimal | None = None


class ReconciliationFindingType(str, Enum):
    """Classification of discrepancies found during state reconciliation."""

    UNPROTECTED_POSITION = "UNPROTECTED_POSITION"
    PROTECTION_QTY_MISMATCH = "PROTECTION_QTY_MISMATCH"
    ORPHAN_PROTECTION_ORDER = "ORPHAN_PROTECTION_ORDER"


class ReconciliationFinding(BaseModel):
    """Single actionable anomaly emitted by reconcile_account_state()."""

    model_config = ConfigDict(frozen=True)

    account_id: str
    symbol: str
    finding_type: ReconciliationFindingType
    position_quantity: Decimal
    protection_quantity: Decimal
    order_id: str | None = None
    action_taken: str


class ReconciliationReport(BaseModel):
    """Aggregate result of reconciling an account against exchange state."""

    model_config = ConfigDict(frozen=True)

    account_id: str
    checked_at: datetime
    positions_checked: int
    open_orders_checked: int
    orphan_orders_canceled: int
    unprotected_positions: int
    circuit_breaker_tripped: bool
    findings: tuple[ReconciliationFinding, ...]
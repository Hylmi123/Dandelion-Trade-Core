from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.adapters.ccxt_futures import InstrumentMetadata, ValidatedOrderbook
from src.execution.multi_account_allocator import (
    ScheduledBatchOrder,
    StrategySleeve,
    build_deterministic_client_order_id,
)
from src.fees.fee_registry import ExecutionRole, VenueFeeProfile
from src.models.schemas import OrderSide

logger = logging.getLogger(__name__)

ClockFn = Callable[[], datetime]
SleepFn = Callable[[float], Awaitable[None]]
TriggerPriceType = Literal["mark_price", "last_price"]

_DECIMAL_ZERO = Decimal(0)
_DECIMAL_ONE = Decimal(1)
_BPS_MULTIPLIER = Decimal(10000)

_AMBIGUOUS_ERROR_NAMES = frozenset(
    {
        "RequestTimeout",
        "NetworkError",
        "ExchangeNotAvailable",
        "TimeoutError",
    }
)
_POST_ONLY_ERROR_KEYWORDS = ("post only", "post-only", "postonly", "immediately fillable", "-5022")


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
    max_daily_drawdown_pct: Decimal = Field(default=Decimal("0.05"), gt=_DECIMAL_ZERO)

    @model_validator(mode="after")
    def _validate_bounds(self) -> LiveExecutorConfig:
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
    estimated_fee_usdt: Decimal = Field(default=_DECIMAL_ZERO)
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
    quantity: Decimal = Field(..., gt=_DECIMAL_ZERO)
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


class CircuitBreakerState(BaseModel):
    """Snapshot of global or per-account breaker status."""

    model_config = ConfigDict(frozen=True)

    scope: str
    tripped: bool
    reason: str | None = None
    consecutive_errors: int
    daily_drawdown_pct: Decimal
    trading_day_utc: date


class CircuitBreaker:
    """Non-discretionary breaker blocking new entries while still permitting cancel/reduce-only."""

    def __init__(
        self,
        *,
        max_consecutive_errors: int = 3,
        max_daily_drawdown_pct: Decimal = Decimal("0.05"),
        clock: ClockFn | None = None,
    ) -> None:
        self._max_consecutive_errors = max_consecutive_errors
        self._max_daily_drawdown_pct = max_daily_drawdown_pct
        self._clock: ClockFn = clock or _utc_now

        today = _ensure_utc(self._clock()).date()
        self._global_tripped = False
        self._global_reason: str | None = None
        self._global_errors = 0

        self._account_tripped: dict[str, str] = {}
        self._account_errors: dict[str, int] = {}
        self._day_start_equity: dict[str, Decimal] = {}
        self._account_drawdown: dict[str, Decimal] = {}
        self._trading_day: dict[str, date] = {}
        self._global_day: date = today

    def _roll_day_if_needed(self, account_id: str, current_equity: Decimal | None = None) -> None:
        today = _ensure_utc(self._clock()).date()
        if self._trading_day.get(account_id) != today:
            self._trading_day[account_id] = today
            self._account_drawdown[account_id] = _DECIMAL_ZERO
            if current_equity is not None and current_equity > _DECIMAL_ZERO:
                self._day_start_equity[account_id] = current_equity
        if self._global_day != today:
            self._global_day = today
            self._global_errors = 0

    def is_entry_allowed(self, account_id: str) -> tuple[bool, str | None]:
        if self._global_tripped:
            return False, f"GLOBAL circuit breaker tripped: {self._global_reason}"
        acc_reason = self._account_tripped.get(account_id)
        if acc_reason is not None:
            return False, f"Account '{account_id}' circuit breaker tripped: {acc_reason}"
        return True, None

    def trip_global(self, reason: str) -> None:
        self._global_tripped = True
        self._global_reason = reason
        logger.critical("Global circuit breaker tripped: %s", reason)

    def trip_account(self, account_id: str, reason: str) -> None:
        self._account_tripped[account_id] = reason
        logger.critical("Account circuit breaker tripped [account=%s]: %s", account_id, reason)

    def record_success(self, account_id: str) -> None:
        self._account_errors[account_id] = 0
        self._global_errors = 0

    def record_error(self, account_id: str, reason: str) -> None:
        self._roll_day_if_needed(account_id)
        acc_err = self._account_errors.get(account_id, 0) + 1
        self._account_errors[account_id] = acc_err
        self._global_errors += 1

        if acc_err >= self._max_consecutive_errors:
            self.trip_account(
                account_id,
                f"Reached {acc_err} consecutive execution errors (last: {reason}).",
            )
        if self._global_errors >= self._max_consecutive_errors * 2:
            self.trip_global(
                f"Reached {self._global_errors} global consecutive errors (last: {reason})."
            )

    def record_equity(self, account_id: str, current_equity: Decimal) -> None:
        if not current_equity.is_finite() or current_equity <= _DECIMAL_ZERO:
            raise ValueError(f"current_equity must be finite and > 0, got {current_equity!r}.")
        self._roll_day_if_needed(account_id, current_equity)
        start_eq = self._day_start_equity.setdefault(account_id, current_equity)
        drawdown = max(_DECIMAL_ZERO, (start_eq - current_equity) / start_eq)
        self._account_drawdown[account_id] = drawdown
        if drawdown >= self._max_daily_drawdown_pct:
            self.trip_account(
                account_id,
                f"Daily drawdown {drawdown:.4%} >= limit {self._max_daily_drawdown_pct:.4%}.",
            )

    def reset_account(self, account_id: str) -> None:
        self._account_tripped.pop(account_id, None)
        self._account_errors[account_id] = 0

    def reset_global(self) -> None:
        self._global_tripped = False
        self._global_reason = None
        self._global_errors = 0

    def get_account_state(self, account_id: str) -> CircuitBreakerState:
        today = _ensure_utc(self._clock()).date()
        reason = self._account_tripped.get(account_id)
        return CircuitBreakerState(
            scope=account_id,
            tripped=reason is not None,
            reason=reason,
            consecutive_errors=self._account_errors.get(account_id, 0),
            daily_drawdown_pct=self._account_drawdown.get(account_id, _DECIMAL_ZERO),
            trading_day_utc=self._trading_day.get(account_id, today),
        )


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"Clock must return timezone-aware UTC datetime, got {dt!r}.")
    return dt.astimezone(UTC)


def _to_decimal_safe(value: object, default: Decimal = _DECIMAL_ZERO) -> Decimal:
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


def _to_optional_decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    dec = _to_decimal_safe(value, default=Decimal("NaN"))
    return dec if dec.is_finite() else None


def _ccxt_side(side: OrderSide, *, closing: bool = False) -> str:
    if side == OrderSide.LONG:
        return "sell" if closing else "buy"
    return "buy" if closing else "sell"


def _normalize_status(raw_status: object) -> str:
    if not isinstance(raw_status, str):
        return "unknown"
    status = raw_status.strip().lower()
    return "canceled" if status == "cancelled" else status


def _extract_client_oid(order: Mapping[str, object]) -> str | None:
    direct = order.get("clientOrderId")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    info = order.get("info")
    if isinstance(info, Mapping):
        for key in ("clientOrderId", "origClientOrderId", "orderLinkId", "clOrdId"):
            val = info.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _is_reduce_only_order(order: Mapping[str, object]) -> bool:
    if order.get("reduceOnly") is True:
        return True
    info = order.get("info")
    if isinstance(info, Mapping):
        val = info.get("reduceOnly")
        if val is True or (isinstance(val, str) and val.strip().lower() == "true"):
            return True
    return False


def _is_stop_protection_order(order: Mapping[str, object]) -> bool:
    order_type = str(order.get("type") or "").strip().lower()
    if "stop" in order_type:
        return True
    return order.get("stopPrice") is not None


def _is_ambiguous_network_error(exc: Exception) -> bool:
    class_names = {cls.__name__ for cls in type(exc).__mro__}
    return bool(class_names & _AMBIGUOUS_ERROR_NAMES) or isinstance(
        exc, (TimeoutError, ConnectionError)
    )


def _is_post_only_rejection(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(keyword in msg for keyword in _POST_ONLY_ERROR_KEYWORDS)


def _compute_realized_slippage_bps(
    *,
    side: OrderSide,
    intended_price: Decimal,
    avg_fill_price: Decimal,
) -> Decimal:
    if intended_price <= _DECIMAL_ZERO:
        return _DECIMAL_ZERO
    diff = (
        avg_fill_price - intended_price
        if side == OrderSide.LONG
        else intended_price - avg_fill_price
    )
    return (diff / intended_price) * _BPS_MULTIPLIER


class LiveOrderExecutor:
    """Deterministic live perpetual futures executor with timeout, SL fail-safe & telemetry."""

    def __init__(
        self,
        config: LiveExecutorConfig | None = None,
        *,
        circuit_breaker: CircuitBreaker | None = None,
        clock: ClockFn | None = None,
        sleep: SleepFn | None = None,
    ) -> None:
        self._config: LiveExecutorConfig = config or LiveExecutorConfig()
        self._clock: ClockFn = clock or _utc_now
        self._sleep: SleepFn = sleep or asyncio.sleep
        self._breaker: CircuitBreaker = circuit_breaker or CircuitBreaker(
            max_consecutive_errors=self._config.max_consecutive_errors,
            max_daily_drawdown_pct=self._config.max_daily_drawdown_pct,
            clock=self._clock,
        )
        self._seen_client_order_ids: set[str] = set()
        self._telemetry: list[ExecutionTelemetry] = []

    @property
    def config(self) -> LiveExecutorConfig:
        return self._config

    @property
    def circuit_breaker(self) -> CircuitBreaker:
        return self._breaker

    def get_telemetry(self) -> tuple[ExecutionTelemetry, ...]:
        return tuple(self._telemetry)

    def _compute_entry_limit_price(
        self,
        *,
        side: OrderSide,
        orderbook: ValidatedOrderbook,
        metadata: InstrumentMetadata,
    ) -> Decimal:
        offset = metadata.price_tick * Decimal(self._config.post_only_offset_ticks)
        if side == OrderSide.LONG:
            raw_price = orderbook.best_bid - offset
            return metadata.round_price_to_tick(raw_price, rounding="down")
        raw_price = orderbook.best_ask + offset
        return metadata.round_price_to_tick(raw_price, rounding="up")

    async def _find_order_by_client_oid(
        self,
        client: LiveOrderClientProtocol,
        *,
        symbol: str,
        client_order_id: str,
    ) -> Mapping[str, object] | None:
        open_orders = await client.fetch_open_orders(symbol)
        for existing in open_orders:
            if _extract_client_oid(existing) == client_order_id:
                return existing
        return None

    async def _place_stop_loss_with_retry(
        self,
        client: LiveOrderClientProtocol,
        *,
        batch: ScheduledBatchOrder,
        metadata: InstrumentMetadata,
        filled_qty: Decimal,
        stop_loss_price: Decimal,
    ) -> tuple[str | None, str | None]:
        sl_price_rounded = metadata.round_price_to_tick(
            stop_loss_price,
            rounding="down" if batch.side == OrderSide.LONG else "up",
        )
        sl_client_oid = build_deterministic_client_order_id(
            wave_id=batch.wave_id,
            account_id=batch.account_id,
            batch_index=batch.batch_index,
            leg="S",
        )
        sl_params: dict[str, object] = {
            "reduceOnly": True,
            "stopPrice": float(sl_price_rounded),
            "triggerPrice": float(sl_price_rounded),
            "workingType": (
                "MARK_PRICE"
                if self._config.sl_trigger_price_type == "mark_price"
                else "CONTRACT_PRICE"
            ),
            "clientOrderId": sl_client_oid,
        }
        closing_side = _ccxt_side(batch.side, closing=True)
        last_err: str | None = None

        for attempt in range(self._config.max_sl_retries + 1):
            try:
                resp = await client.create_order(
                    batch.symbol,
                    "stop_market",
                    closing_side,
                    float(filled_qty),
                    None,
                    sl_params,
                )
                oid = resp.get("id")
                return (str(oid) if oid is not None else sl_client_oid), None
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                if _is_ambiguous_network_error(exc):
                    try:
                        found = await self._find_order_by_client_oid(
                            client,
                            symbol=batch.symbol,
                            client_order_id=sl_client_oid,
                        )
                        if found is not None and found.get("id") is not None:
                            return str(found["id"]), None
                    except Exception as lookup_exc:
                        logger.warning(
                            "SL lookup after ambiguous timeout failed [client_order_id=%s]: %s",
                            sl_client_oid,
                            lookup_exc,
                        )
                if attempt < self._config.max_sl_retries:
                    delay_s = (self._config.sl_retry_backoff_ms * (2**attempt)) / 1000.0
                    await self._sleep(delay_s)

        return None, last_err

    async def _place_take_profit(
        self,
        client: LiveOrderClientProtocol,
        *,
        batch: ScheduledBatchOrder,
        metadata: InstrumentMetadata,
        filled_qty: Decimal,
        take_profit_price: Decimal,
    ) -> str | None:
        tp_price_rounded = metadata.round_price_to_tick(
            take_profit_price,
            rounding="up" if batch.side == OrderSide.LONG else "down",
        )
        tp_client_oid = build_deterministic_client_order_id(
            wave_id=batch.wave_id,
            account_id=batch.account_id,
            batch_index=batch.batch_index,
            leg="T",
        )
        tp_params: dict[str, object] = {
            "reduceOnly": True,
            "clientOrderId": tp_client_oid,
        }
        if self._config.tp_as_post_only_limit:
            tp_params["postOnly"] = True

        closing_side = _ccxt_side(batch.side, closing=True)
        try:
            resp = await client.create_order(
                batch.symbol,
                "limit",
                closing_side,
                float(filled_qty),
                float(tp_price_rounded),
                tp_params,
            )
            oid = resp.get("id")
            return str(oid) if oid is not None else tp_client_oid
        except Exception as exc:
            logger.warning(
                "Take-profit placement failed (SL remains primary protection) "
                "[wave=%s, account=%s]: %s",
                batch.wave_id,
                batch.account_id,
                exc,
            )
            return None

    async def _emergency_close_position(
        self,
        client: LiveOrderClientProtocol,
        *,
        batch: ScheduledBatchOrder,
        filled_qty: Decimal,
    ) -> str | None:
        closing_side = _ccxt_side(batch.side, closing=True)
        close_cid = build_deterministic_client_order_id(
            wave_id=f"{batch.wave_id}x",
            account_id=batch.account_id,
            batch_index=batch.batch_index,
            leg="E",
        )
        try:
            resp = await client.create_order(
                batch.symbol,
                "market",
                closing_side,
                float(filled_qty),
                None,
                {"reduceOnly": True, "clientOrderId": close_cid},
            )
            oid = resp.get("id")
            return str(oid) if oid is not None else close_cid
        except Exception as exc:
            logger.critical(
                "EMERGENCY CLOSE FAILED [wave=%s, account=%s, symbol=%s, qty=%s]: %s",
                batch.wave_id,
                batch.account_id,
                batch.symbol,
                filled_qty,
                exc,
            )
            return None

    def _record_telemetry(self, entry: ExecutionTelemetry) -> ExecutionTelemetry:
        self._telemetry.append(entry)
        return entry

    async def execute_batch(
        self,
        client: LiveOrderClientProtocol,
        batch: ScheduledBatchOrder,
        *,
        metadata: InstrumentMetadata,
        orderbook: ValidatedOrderbook,
        stop_loss_price: Decimal,
        take_profit_price: Decimal | None = None,
        fee_profile: VenueFeeProfile | None = None,
        mark_price: Decimal | None = None,
        funding_rate: Decimal | None = None,
    ) -> ExecutionTelemetry:
        """Execute a single scheduled batch with timeout, cancel-fill race guard, and SL/TP."""
        started_at = _ensure_utc(self._clock())
        intended_price = (
            self._compute_entry_limit_price(
                side=batch.side,
                orderbook=orderbook,
                metadata=metadata,
            )
            if batch.entry_role == ExecutionRole.MAKER
            else metadata.round_price_to_tick(
                orderbook.best_ask if batch.side == OrderSide.LONG else orderbook.best_bid,
                rounding="up" if batch.side == OrderSide.LONG else "down",
            )
        )
        qty_rounded = metadata.round_quantity_floor(batch.quantity)

        if qty_rounded <= _DECIMAL_ZERO:
            raise ValueError(f"Batch quantity rounds to 0 for step {metadata.quantity_step}.")

        if batch.side == OrderSide.LONG and stop_loss_price >= intended_price:
            raise ValueError(
                f"LONG stop_loss_price ({stop_loss_price}) must be < entry ({intended_price})."
            )
        if batch.side == OrderSide.SHORT and stop_loss_price <= intended_price:
            raise ValueError(
                f"SHORT stop_loss_price ({stop_loss_price}) must be > entry ({intended_price})."
            )

        def _elapsed_ms() -> int:
            now = _ensure_utc(self._clock())
            return max(0, int((now - started_at).total_seconds() * 1000.0))

        # Idempotency check
        if batch.client_order_id in self._seen_client_order_ids:
            return self._record_telemetry(
                ExecutionTelemetry(
                    wave_id=batch.wave_id,
                    client_order_id=batch.client_order_id,
                    account_id=batch.account_id,
                    sleeve=batch.sleeve,
                    symbol=batch.symbol,
                    side=batch.side,
                    outcome=ExecutionOutcome.DUPLICATE_IGNORED,
                    requested_quantity=qty_rounded,
                    filled_quantity=_DECIMAL_ZERO,
                    fill_ratio=_DECIMAL_ZERO,
                    intended_price=intended_price,
                    mark_price_at_entry=mark_price,
                    funding_rate_at_entry=funding_rate,
                    spread_pct_at_submit=orderbook.spread_pct,
                    entry_role=batch.entry_role,
                    maker_assumed=batch.entry_role == ExecutionRole.MAKER,
                    submit_to_terminal_ms=_elapsed_ms(),
                    note="Duplicate client_order_id ignored.",
                    recorded_at=_ensure_utc(self._clock()),
                )
            )

        # Circuit breaker check (blocks new entries only)
        allowed, block_reason = self._breaker.is_entry_allowed(batch.account_id)
        if not allowed:
            return self._record_telemetry(
                ExecutionTelemetry(
                    wave_id=batch.wave_id,
                    client_order_id=batch.client_order_id,
                    account_id=batch.account_id,
                    sleeve=batch.sleeve,
                    symbol=batch.symbol,
                    side=batch.side,
                    outcome=ExecutionOutcome.BLOCKED_CIRCUIT_BREAKER,
                    requested_quantity=qty_rounded,
                    filled_quantity=_DECIMAL_ZERO,
                    fill_ratio=_DECIMAL_ZERO,
                    intended_price=intended_price,
                    mark_price_at_entry=mark_price,
                    funding_rate_at_entry=funding_rate,
                    spread_pct_at_submit=orderbook.spread_pct,
                    entry_role=batch.entry_role,
                    maker_assumed=batch.entry_role == ExecutionRole.MAKER,
                    submit_to_terminal_ms=_elapsed_ms(),
                    note=block_reason or "Blocked by circuit breaker.",
                    recorded_at=_ensure_utc(self._clock()),
                )
            )

        params: dict[str, object] = {"clientOrderId": batch.client_order_id}
        if batch.entry_role == ExecutionRole.MAKER and self._config.post_only:
            params["postOnly"] = True

        self._seen_client_order_ids.add(batch.client_order_id)
        ccxt_order_side = _ccxt_side(batch.side, closing=False)

        # Submit entry order (with ambiguous-timeout reconciliation)
        order_resp: Mapping[str, object] | None = None
        try:
            order_resp = await client.create_order(
                batch.symbol,
                "limit",
                ccxt_order_side,
                float(qty_rounded),
                float(intended_price),
                params,
            )
        except Exception as exc:
            if _is_post_only_rejection(exc):
                return self._record_telemetry(
                    ExecutionTelemetry(
                        wave_id=batch.wave_id,
                        client_order_id=batch.client_order_id,
                        account_id=batch.account_id,
                        sleeve=batch.sleeve,
                        symbol=batch.symbol,
                        side=batch.side,
                        outcome=ExecutionOutcome.POST_ONLY_REJECTED,
                        requested_quantity=qty_rounded,
                        filled_quantity=_DECIMAL_ZERO,
                        fill_ratio=_DECIMAL_ZERO,
                        intended_price=intended_price,
                        mark_price_at_entry=mark_price,
                        funding_rate_at_entry=funding_rate,
                        spread_pct_at_submit=orderbook.spread_pct,
                        entry_role=batch.entry_role,
                        maker_assumed=True,
                        submit_to_terminal_ms=_elapsed_ms(),
                        note=f"Post-only rejected: {exc}",
                        recorded_at=_ensure_utc(self._clock()),
                    )
                )

            if _is_ambiguous_network_error(exc):
                try:
                    order_resp = await self._find_order_by_client_oid(
                        client,
                        symbol=batch.symbol,
                        client_order_id=batch.client_order_id,
                    )
                except Exception:
                    order_resp = None

            if order_resp is None:
                err_msg = f"{type(exc).__name__}: {exc}"
                self._breaker.record_error(batch.account_id, err_msg)
                return self._record_telemetry(
                    ExecutionTelemetry(
                        wave_id=batch.wave_id,
                        client_order_id=batch.client_order_id,
                        account_id=batch.account_id,
                        sleeve=batch.sleeve,
                        symbol=batch.symbol,
                        side=batch.side,
                        outcome=ExecutionOutcome.FAILED,
                        requested_quantity=qty_rounded,
                        filled_quantity=_DECIMAL_ZERO,
                        fill_ratio=_DECIMAL_ZERO,
                        intended_price=intended_price,
                        mark_price_at_entry=mark_price,
                        funding_rate_at_entry=funding_rate,
                        spread_pct_at_submit=orderbook.spread_pct,
                        entry_role=batch.entry_role,
                        maker_assumed=batch.entry_role == ExecutionRole.MAKER,
                        submit_to_terminal_ms=_elapsed_ms(),
                        note=f"Entry order failed: {err_msg}",
                        recorded_at=_ensure_utc(self._clock()),
                    )
                )

        exchange_order_id = str(order_resp.get("id")) if order_resp.get("id") is not None else None
        status = _normalize_status(order_resp.get("status"))
        filled_qty = _to_decimal_safe(order_resp.get("filled"))
        avg_fill = _to_optional_decimal(order_resp.get("average"))

        # Poll until filled/canceled or timeout reached
        while (
            exchange_order_id is not None
            and status not in ("closed", "filled", "canceled", "rejected", "expired")
            and filled_qty < qty_rounded
        ):
            if _elapsed_ms() >= self._config.limit_order_timeout_ms:
                try:
                    await client.cancel_order(exchange_order_id, batch.symbol)
                except Exception as cancel_exc:
                    logger.warning(
                        "Cancel on timeout returned exception (re-fetching order state) "
                        "[order_id=%s]: %s",
                        exchange_order_id,
                        cancel_exc,
                    )
                # Always re-fetch after cancel to handle cancel-vs-fill race conditions!
                final_resp = await client.fetch_order(exchange_order_id, batch.symbol)
                status = _normalize_status(final_resp.get("status"))
                filled_qty = _to_decimal_safe(final_resp.get("filled"))
                avg_fill = _to_optional_decimal(final_resp.get("average"))
                break

            await self._sleep(self._config.poll_interval_ms / 1000.0)
            polled = await client.fetch_order(exchange_order_id, batch.symbol)
            status = _normalize_status(polled.get("status"))
            filled_qty = _to_decimal_safe(polled.get("filled"))
            avg_fill = _to_optional_decimal(polled.get("average"))

        filled_qty = min(qty_rounded, max(_DECIMAL_ZERO, filled_qty))
        fill_ratio = filled_qty / qty_rounded

        if filled_qty <= _DECIMAL_ZERO:
            self._breaker.record_success(batch.account_id)
            return self._record_telemetry(
                ExecutionTelemetry(
                    wave_id=batch.wave_id,
                    client_order_id=batch.client_order_id,
                    account_id=batch.account_id,
                    sleeve=batch.sleeve,
                    symbol=batch.symbol,
                    side=batch.side,
                    outcome=ExecutionOutcome.TIMED_OUT_UNFILLED,
                    exchange_order_id=exchange_order_id,
                    requested_quantity=qty_rounded,
                    filled_quantity=_DECIMAL_ZERO,
                    fill_ratio=_DECIMAL_ZERO,
                    intended_price=intended_price,
                    mark_price_at_entry=mark_price,
                    funding_rate_at_entry=funding_rate,
                    spread_pct_at_submit=orderbook.spread_pct,
                    entry_role=batch.entry_role,
                    maker_assumed=batch.entry_role == ExecutionRole.MAKER,
                    submit_to_terminal_ms=_elapsed_ms(),
                    note=f"Limit order ended unfilled (status={status}).",
                    recorded_at=_ensure_utc(self._clock()),
                )
            )

        effective_fill_price = avg_fill if avg_fill is not None and avg_fill > _DECIMAL_ZERO else intended_price
        slippage_bps = _compute_realized_slippage_bps(
            side=batch.side,
            intended_price=intended_price,
            avg_fill_price=effective_fill_price,
        )
        fee_rate = (
            fee_profile.effective_fee_rate(batch.entry_role, is_api_order=True)
            if fee_profile is not None
            else (metadata.maker_fee if batch.entry_role == ExecutionRole.MAKER else metadata.taker_fee)
        )
        estimated_fee = (
            filled_qty * effective_fill_price * (fee_rate or _DECIMAL_ZERO)
        )

        # Attach mandatory reduce-only Stop-Loss protection (with retry + emergency fail-safe)
        sl_order_id, sl_error = await self._place_stop_loss_with_retry(
            client,
            batch=batch,
            metadata=metadata,
            filled_qty=filled_qty,
            stop_loss_price=stop_loss_price,
        )

        tp_order_id: str | None = None
        emergency_close_id: str | None = None
        sl_protected = sl_order_id is not None

        if sl_protected:
            self._breaker.record_success(batch.account_id)
            if take_profit_price is not None:
                tp_order_id = await self._place_take_profit(
                    client,
                    batch=batch,
                    metadata=metadata,
                    filled_qty=filled_qty,
                    take_profit_price=take_profit_price,
                )
            outcome = (
                ExecutionOutcome.FILLED
                if filled_qty >= qty_rounded
                else ExecutionOutcome.PARTIALLY_FILLED
            )
            note = f"Protected with reduce-only SL ({self._config.sl_trigger_price_type})."
        else:
            self._breaker.trip_account(
                batch.account_id,
                f"SL placement failed for open position on {batch.symbol} ({sl_error}).",
            )
            if self._config.emergency_close_on_sl_failure:
                emergency_close_id = await self._emergency_close_position(
                    client,
                    batch=batch,
                    filled_qty=filled_qty,
                )
            if emergency_close_id is not None:
                outcome = ExecutionOutcome.EMERGENCY_CLOSED
                note = f"SL failed ({sl_error}); position emergency-closed via reduce-only market."
            else:
                outcome = ExecutionOutcome.UNPROTECTED_CRITICAL
                note = f"CRITICAL: SL failed ({sl_error}) and position could not be closed!"

        return self._record_telemetry(
            ExecutionTelemetry(
                wave_id=batch.wave_id,
                client_order_id=batch.client_order_id,
                account_id=batch.account_id,
                sleeve=batch.sleeve,
                symbol=batch.symbol,
                side=batch.side,
                outcome=outcome,
                exchange_order_id=exchange_order_id,
                requested_quantity=qty_rounded,
                filled_quantity=filled_qty,
                fill_ratio=fill_ratio,
                intended_price=intended_price,
                avg_fill_price=effective_fill_price,
                mark_price_at_entry=mark_price,
                funding_rate_at_entry=funding_rate,
                spread_pct_at_submit=orderbook.spread_pct,
                realized_slippage_bps=slippage_bps,
                entry_role=batch.entry_role,
                maker_assumed=batch.entry_role == ExecutionRole.MAKER,
                estimated_fee_usdt=estimated_fee,
                submit_to_terminal_ms=_elapsed_ms(),
                sl_order_id=sl_order_id,
                tp_order_id=tp_order_id,
                sl_protected=sl_protected,
                emergency_close_order_id=emergency_close_id,
                note=note,
                recorded_at=_ensure_utc(self._clock()),
            )
        )

    def _parse_positions(
        self,
        raw_positions: Sequence[Mapping[str, object]],
    ) -> dict[str, ManagedPositionSnapshot]:
        active: dict[str, ManagedPositionSnapshot] = {}
        for pos in raw_positions:
            symbol_raw = pos.get("symbol")
            if not isinstance(symbol_raw, str) or not symbol_raw.strip():
                continue
            contracts = _to_decimal_safe(pos.get("contracts"))
            if contracts <= _DECIMAL_ZERO:
                continue
            side_raw = str(pos.get("side") or "").strip().lower()
            side = OrderSide.SHORT if side_raw == "short" else OrderSide.LONG
            active[symbol_raw] = ManagedPositionSnapshot(
                symbol=symbol_raw,
                side=side,
                quantity=contracts,
                entry_price=_to_optional_decimal(pos.get("entryPrice")),
            )
        return active

    async def reconcile_account_state(
        self,
        client: LiveOrderClientProtocol,
        account_id: str,
        *,
        symbols: Sequence[str] | None = None,
    ) -> ReconciliationReport:
        """Reconcile exchange positions vs reduce-only SL orders and clean stale orphans."""
        raw_positions = await client.fetch_positions(symbols)
        raw_open_orders = await client.fetch_open_orders(None)

        positions = self._parse_positions(raw_positions)
        symbol_filter = set(symbols) if symbols is not None else None
        findings: list[ReconciliationFinding] = []
        stop_qty_by_symbol: dict[str, Decimal] = {}
        orphan_orders_canceled = 0
        unprotected_positions = 0
        tripped_now = False

        for order in raw_open_orders:
            sym_obj = order.get("symbol")
            if not isinstance(sym_obj, str):
                continue
            if symbol_filter is not None and sym_obj not in symbol_filter:
                continue
            if not _is_reduce_only_order(order):
                continue

            order_id = str(order.get("id")) if order.get("id") is not None else None
            remaining_qty = _to_decimal_safe(
                order.get("remaining") if order.get("remaining") is not None else order.get("amount")
            )

            if sym_obj not in positions:
                action = "FLAGGED_ORPHAN"
                if self._config.cancel_orphan_protection_orders and order_id is not None:
                    await client.cancel_order(order_id, sym_obj)
                    orphan_orders_canceled += 1
                    action = "CANCELED_ORPHAN"
                findings.append(
                    ReconciliationFinding(
                        account_id=account_id,
                        symbol=sym_obj,
                        finding_type=ReconciliationFindingType.ORPHAN_PROTECTION_ORDER,
                        position_quantity=_DECIMAL_ZERO,
                        protection_quantity=remaining_qty,
                        order_id=order_id,
                        action_taken=action,
                    )
                )
            elif _is_stop_protection_order(order):
                stop_qty_by_symbol[sym_obj] = stop_qty_by_symbol.get(sym_obj, _DECIMAL_ZERO) + remaining_qty

        for sym, pos in positions.items():
            if symbol_filter is not None and sym not in symbol_filter:
                continue
            protected_qty = stop_qty_by_symbol.get(sym, _DECIMAL_ZERO)
            if protected_qty <= _DECIMAL_ZERO:
                unprotected_positions += 1
                self._breaker.trip_account(
                    account_id,
                    f"Unprotected live position detected on {sym} (qty={pos.quantity}).",
                )
                tripped_now = True
                findings.append(
                    ReconciliationFinding(
                        account_id=account_id,
                        symbol=sym,
                        finding_type=ReconciliationFindingType.UNPROTECTED_POSITION,
                        position_quantity=pos.quantity,
                        protection_quantity=_DECIMAL_ZERO,
                        action_taken="TRIPPED_ACCOUNT_CIRCUIT_BREAKER",
                    )
                )
            elif protected_qty < pos.quantity:
                unprotected_positions += 1
                self._breaker.trip_account(
                    account_id,
                    f"Under-protected position on {sym}: pos={pos.quantity} > sl={protected_qty}.",
                )
                tripped_now = True
                findings.append(
                    ReconciliationFinding(
                        account_id=account_id,
                        symbol=sym,
                        finding_type=ReconciliationFindingType.PROTECTION_QTY_MISMATCH,
                        position_quantity=pos.quantity,
                        protection_quantity=protected_qty,
                        action_taken="TRIPPED_ACCOUNT_CIRCUIT_BREAKER",
                    )
                )

        return ReconciliationReport(
            account_id=account_id,
            checked_at=_ensure_utc(self._clock()),
            positions_checked=len(positions),
            open_orders_checked=len(raw_open_orders),
            orphan_orders_canceled=orphan_orders_canceled,
            unprotected_positions=unprotected_positions,
            circuit_breaker_tripped=tripped_now,
            findings=tuple(findings),
        )
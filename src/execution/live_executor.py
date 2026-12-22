import asyncio
import logging
from collections.abc import Mapping, Sequence
from decimal import Decimal

from src.adapters.ccxt_futures import InstrumentMetadata, ValidatedOrderbook
from src.execution.circuit_breaker import CircuitBreaker, CircuitBreakerState
from src.execution.live_models import (
    ClockFn,
    ExecutionOutcome,
    ExecutionTelemetry,
    LiveExecutorConfig,
    LiveExecutorError,
    LiveOrderClientProtocol,
    ManagedPositionSnapshot,
    ReconciliationFinding,
    ReconciliationFindingType,
    ReconciliationReport,
    SleepFn,
    TriggerPriceType,
    ensure_utc,
    to_decimal_safe,
    to_optional_decimal,
    utc_now,
)
from src.execution.multi_account_allocator import (
    ScheduledBatchOrder,
    build_deterministic_client_order_id,
)
from src.execution.reconciliation import reconcile_account_state as _reconcile_account_state
from src.fees.fee_registry import ExecutionRole, VenueFeeProfile
from src.models.schemas import OrderSide

__all__ = [
    "CircuitBreaker",
    "CircuitBreakerState",
    "ClockFn",
    "ExecutionOutcome",
    "ExecutionTelemetry",
    "LiveExecutorConfig",
    "LiveExecutorError",
    "LiveOrderClientProtocol",
    "LiveOrderExecutor",
    "ManagedPositionSnapshot",
    "ReconciliationFinding",
    "ReconciliationFindingType",
    "ReconciliationReport",
    "SleepFn",
    "TriggerPriceType",
]

logger = logging.getLogger(__name__)

_BPS_MULTIPLIER = Decimal(10_000)
_AMBIGUOUS_ERROR_NAMES = frozenset(
    {"RequestTimeout", "NetworkError", "ExchangeNotAvailable", "TimeoutError"}
)
_POST_ONLY_ERROR_KEYWORDS = ("post only", "post-only", "postonly", "immediately fillable", "-5022")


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
    if intended_price <= Decimal(0):
        return Decimal(0)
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
        self._clock: ClockFn = clock or utc_now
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
            return metadata.round_price_to_tick(orderbook.best_bid - offset, rounding="down")
        return metadata.round_price_to_tick(orderbook.best_ask + offset, rounding="up")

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

    def _build_unfilled_telemetry(
        self,
        *,
        batch: ScheduledBatchOrder,
        outcome: ExecutionOutcome,
        qty_rounded: Decimal,
        intended_price: Decimal,
        orderbook: ValidatedOrderbook,
        mark_price: Decimal | None,
        funding_rate: Decimal | None,
        elapsed_ms: int,
        note: str,
        exchange_order_id: str | None = None,
        maker_assumed: bool | None = None,
    ) -> ExecutionTelemetry:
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
                filled_quantity=Decimal(0),
                fill_ratio=Decimal(0),
                intended_price=intended_price,
                mark_price_at_entry=mark_price,
                funding_rate_at_entry=funding_rate,
                spread_pct_at_submit=orderbook.spread_pct,
                entry_role=batch.entry_role,
                maker_assumed=(
                    batch.entry_role == ExecutionRole.MAKER
                    if maker_assumed is None
                    else maker_assumed
                ),
                submit_to_terminal_ms=elapsed_ms,
                note=note,
                recorded_at=ensure_utc(self._clock()),
            )
        )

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
        started_at = ensure_utc(self._clock())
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

        if qty_rounded <= Decimal(0):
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
            return max(0, int((ensure_utc(self._clock()) - started_at).total_seconds() * 1000.0))

        if batch.client_order_id in self._seen_client_order_ids:
            return self._build_unfilled_telemetry(
                batch=batch,
                outcome=ExecutionOutcome.DUPLICATE_IGNORED,
                qty_rounded=qty_rounded,
                intended_price=intended_price,
                orderbook=orderbook,
                mark_price=mark_price,
                funding_rate=funding_rate,
                elapsed_ms=_elapsed_ms(),
                note="Duplicate client_order_id ignored.",
            )

        allowed, block_reason = self._breaker.is_entry_allowed(batch.account_id)
        if not allowed:
            return self._build_unfilled_telemetry(
                batch=batch,
                outcome=ExecutionOutcome.BLOCKED_CIRCUIT_BREAKER,
                qty_rounded=qty_rounded,
                intended_price=intended_price,
                orderbook=orderbook,
                mark_price=mark_price,
                funding_rate=funding_rate,
                elapsed_ms=_elapsed_ms(),
                note=block_reason or "Blocked by circuit breaker.",
            )

        params: dict[str, object] = {"clientOrderId": batch.client_order_id}
        if batch.entry_role == ExecutionRole.MAKER and self._config.post_only:
            params["postOnly"] = True

        self._seen_client_order_ids.add(batch.client_order_id)
        order_resp: Mapping[str, object] | None = None
        try:
            order_resp = await client.create_order(
                batch.symbol,
                "limit",
                _ccxt_side(batch.side, closing=False),
                float(qty_rounded),
                float(intended_price),
                params,
            )
        except Exception as exc:
            if _is_post_only_rejection(exc):
                return self._build_unfilled_telemetry(
                    batch=batch,
                    outcome=ExecutionOutcome.POST_ONLY_REJECTED,
                    qty_rounded=qty_rounded,
                    intended_price=intended_price,
                    orderbook=orderbook,
                    mark_price=mark_price,
                    funding_rate=funding_rate,
                    elapsed_ms=_elapsed_ms(),
                    note=f"Post-only rejected: {exc}",
                    maker_assumed=True,
                )
            if _is_ambiguous_network_error(exc):
                try:
                    order_resp = await self._find_order_by_client_oid(
                        client,
                        symbol=batch.symbol,
                        client_order_id=batch.client_order_id,
                    )
                except Exception as lookup_exc:
                    logger.warning(
                        "Order lookup after ambiguous timeout failed [cid=%s]: %s",
                        batch.client_order_id,
                        lookup_exc,
                    )
                    order_resp = None
            if order_resp is None:
                err_msg = f"{type(exc).__name__}: {exc}"
                self._breaker.record_error(batch.account_id, err_msg)
                return self._build_unfilled_telemetry(
                    batch=batch,
                    outcome=ExecutionOutcome.FAILED,
                    qty_rounded=qty_rounded,
                    intended_price=intended_price,
                    orderbook=orderbook,
                    mark_price=mark_price,
                    funding_rate=funding_rate,
                    elapsed_ms=_elapsed_ms(),
                    note=f"Entry order failed: {err_msg}",
                )

        exchange_order_id = str(order_resp.get("id")) if order_resp.get("id") is not None else None
        status = _normalize_status(order_resp.get("status"))
        filled_qty = to_decimal_safe(order_resp.get("filled"))
        avg_fill = to_optional_decimal(order_resp.get("average"))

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
                        "Cancel on timeout returned exception (re-fetching) [order_id=%s]: %s",
                        exchange_order_id,
                        cancel_exc,
                    )
                final_resp = await client.fetch_order(exchange_order_id, batch.symbol)
                status = _normalize_status(final_resp.get("status"))
                filled_qty = to_decimal_safe(final_resp.get("filled"))
                avg_fill = to_optional_decimal(final_resp.get("average"))
                break

            await self._sleep(self._config.poll_interval_ms / 1000.0)
            polled = await client.fetch_order(exchange_order_id, batch.symbol)
            status = _normalize_status(polled.get("status"))
            filled_qty = to_decimal_safe(polled.get("filled"))
            avg_fill = to_optional_decimal(polled.get("average"))

        filled_qty = min(qty_rounded, max(Decimal(0), filled_qty))
        if filled_qty <= Decimal(0):
            self._breaker.record_success(batch.account_id)
            return self._build_unfilled_telemetry(
                batch=batch,
                outcome=ExecutionOutcome.TIMED_OUT_UNFILLED,
                qty_rounded=qty_rounded,
                intended_price=intended_price,
                orderbook=orderbook,
                mark_price=mark_price,
                funding_rate=funding_rate,
                elapsed_ms=_elapsed_ms(),
                note=f"Limit order ended unfilled (status={status}).",
                exchange_order_id=exchange_order_id,
            )

        effective_fill_price = (
            avg_fill if avg_fill is not None and avg_fill > Decimal(0) else intended_price
        )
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
        estimated_fee = filled_qty * effective_fill_price * (fee_rate or Decimal(0))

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
                fill_ratio=filled_qty / qty_rounded,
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
                recorded_at=ensure_utc(self._clock()),
            )
        )

    async def reconcile_account_state(
        self,
        client: LiveOrderClientProtocol,
        account_id: str,
        *,
        symbols: Sequence[str] | None = None,
    ) -> ReconciliationReport:
        """Delegate exchange position vs protection-order reconciliation."""
        return await _reconcile_account_state(
            client,
            account_id,
            breaker=self._breaker,
            clock=self._clock,
            cancel_orphan_protection_orders=self._config.cancel_orphan_protection_orders,
            symbols=symbols,
        )
from collections.abc import Mapping, Sequence
from decimal import Decimal

from src.execution.circuit_breaker import CircuitBreaker
from src.execution.live_models import (
    ClockFn,
    LiveOrderClientProtocol,
    ManagedPositionSnapshot,
    ReconciliationFinding,
    ReconciliationFindingType,
    ReconciliationReport,
    ensure_utc,
    to_decimal_safe,
    to_optional_decimal,
)
from src.models.schemas import OrderSide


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


def parse_exchange_positions(
    raw_positions: Sequence[Mapping[str, object]],
) -> dict[str, ManagedPositionSnapshot]:
    """Parse active non-zero exchange positions keyed by unified symbol."""
    active: dict[str, ManagedPositionSnapshot] = {}
    for pos in raw_positions:
        symbol_raw = pos.get("symbol")
        if not isinstance(symbol_raw, str) or not symbol_raw.strip():
            continue
        contracts = to_decimal_safe(pos.get("contracts"))
        if contracts <= Decimal(0):
            continue
        side_raw = str(pos.get("side") or "").strip().lower()
        side = OrderSide.SHORT if side_raw == "short" else OrderSide.LONG
        active[symbol_raw] = ManagedPositionSnapshot(
            symbol=symbol_raw,
            side=side,
            quantity=contracts,
            entry_price=to_optional_decimal(pos.get("entryPrice")),
        )
    return active


async def reconcile_account_state(
    client: LiveOrderClientProtocol,
    account_id: str,
    *,
    breaker: CircuitBreaker,
    clock: ClockFn,
    cancel_orphan_protection_orders: bool = True,
    symbols: Sequence[str] | None = None,
) -> ReconciliationReport:
    """Reconcile exchange positions vs reduce-only SL orders and clean stale orphans."""
    raw_positions = await client.fetch_positions(symbols)
    raw_open_orders = await client.fetch_open_orders(None)

    positions = parse_exchange_positions(raw_positions)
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
        remaining_qty = to_decimal_safe(
            order.get("remaining") if order.get("remaining") is not None else order.get("amount")
        )

        if sym_obj not in positions:
            action = "FLAGGED_ORPHAN"
            if cancel_orphan_protection_orders and order_id is not None:
                await client.cancel_order(order_id, sym_obj)
                orphan_orders_canceled += 1
                action = "CANCELED_ORPHAN"
            findings.append(
                ReconciliationFinding(
                    account_id=account_id,
                    symbol=sym_obj,
                    finding_type=ReconciliationFindingType.ORPHAN_PROTECTION_ORDER,
                    position_quantity=Decimal(0),
                    protection_quantity=remaining_qty,
                    order_id=order_id,
                    action_taken=action,
                )
            )
        elif _is_stop_protection_order(order):
            stop_qty_by_symbol[sym_obj] = (
                stop_qty_by_symbol.get(sym_obj, Decimal(0)) + remaining_qty
            )

    for sym, pos in positions.items():
        if symbol_filter is not None and sym not in symbol_filter:
            continue
        protected_qty = stop_qty_by_symbol.get(sym, Decimal(0))
        if protected_qty <= Decimal(0):
            unprotected_positions += 1
            breaker.trip_account(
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
                    protection_quantity=Decimal(0),
                    action_taken="TRIPPED_ACCOUNT_CIRCUIT_BREAKER",
                )
            )
        elif protected_qty < pos.quantity:
            unprotected_positions += 1
            breaker.trip_account(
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
        checked_at=ensure_utc(clock()),
        positions_checked=len(positions),
        open_orders_checked=len(raw_open_orders),
        orphan_orders_canceled=orphan_orders_canceled,
        unprotected_positions=unprotected_positions,
        circuit_breaker_tripped=tripped_now,
        findings=tuple(findings),
    )
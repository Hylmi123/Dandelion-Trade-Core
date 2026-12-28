from collections.abc import Mapping
from decimal import Decimal

from src.adapters.ccxt_futures import InstrumentMetadata, ValidatedOrderbook
from src.execution.live_models import TriggerPriceType
from src.execution.multi_account_allocator import (
    ScheduledBatchOrder,
    build_deterministic_client_order_id,
)
from src.models.schemas import OrderSide

_BPS_MULTIPLIER = Decimal(10_000)
_AMBIGUOUS_ERROR_NAMES = frozenset(
    {"RequestTimeout", "NetworkError", "ExchangeNotAvailable", "TimeoutError"}
)
_POST_ONLY_ERROR_KEYWORDS = ("post only", "post-only", "postonly", "immediately fillable", "-5022")


def ccxt_side(side: OrderSide, *, closing: bool = False) -> str:
    """Map OrderSide + closing flag into CCXT buy/sell string."""
    if side == OrderSide.LONG:
        return "sell" if closing else "buy"
    return "buy" if closing else "sell"


def normalize_status(raw_status: object) -> str:
    """Normalize exchange order status string."""
    if not isinstance(raw_status, str):
        return "unknown"
    status = raw_status.strip().lower()
    return "canceled" if status == "cancelled" else status


def extract_client_oid(order: Mapping[str, object]) -> str | None:
    """Extract clientOrderId from unified or venue-specific raw info fields."""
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


def is_ambiguous_network_error(exc: Exception) -> bool:
    """Return True for timeouts/network errors where order acceptance is uncertain."""
    class_names = {cls.__name__ for cls in type(exc).__mro__}
    return bool(class_names & _AMBIGUOUS_ERROR_NAMES) or isinstance(
        exc, (TimeoutError, ConnectionError)
    )


def is_post_only_rejection(exc: Exception) -> bool:
    """Return True when exchange rejected a post-only order for crossing the spread."""
    msg = str(exc).lower()
    return any(keyword in msg for keyword in _POST_ONLY_ERROR_KEYWORDS)


def compute_realized_slippage_bps(
    *,
    side: OrderSide,
    intended_price: Decimal,
    avg_fill_price: Decimal,
) -> Decimal:
    """Compute signed slippage in bps (positive = adverse, negative = improvement)."""
    if intended_price <= Decimal(0):
        return Decimal(0)
    diff = (
        avg_fill_price - intended_price
        if side == OrderSide.LONG
        else intended_price - avg_fill_price
    )
    return (diff / intended_price) * _BPS_MULTIPLIER


def compute_entry_limit_price(
    *,
    side: OrderSide,
    orderbook: ValidatedOrderbook,
    metadata: InstrumentMetadata,
    offset_ticks: int,
) -> Decimal:
    """Compute passive maker limit price rounded away from crossing the spread."""
    offset = metadata.price_tick * Decimal(offset_ticks)
    if side == OrderSide.LONG:
        return metadata.round_price_to_tick(orderbook.best_bid - offset, rounding="down")
    return metadata.round_price_to_tick(orderbook.best_ask + offset, rounding="up")


def build_stop_loss_params(
    *,
    batch: ScheduledBatchOrder,
    metadata: InstrumentMetadata,
    stop_loss_price: Decimal,
    trigger_price_type: TriggerPriceType,
) -> tuple[str, dict[str, object]]:
    """Build deterministic clientOrderId and reduceOnly SL params for CCXT."""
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
        "workingType": "MARK_PRICE" if trigger_price_type == "mark_price" else "CONTRACT_PRICE",
        "clientOrderId": sl_client_oid,
    }
    return sl_client_oid, sl_params


def build_take_profit_params(
    *,
    batch: ScheduledBatchOrder,
    metadata: InstrumentMetadata,
    take_profit_price: Decimal,
    post_only: bool,
) -> tuple[str, Decimal, dict[str, object]]:
    """Build deterministic clientOrderId, rounded price, and reduceOnly TP params."""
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
    tp_params: dict[str, object] = {"reduceOnly": True, "clientOrderId": tp_client_oid}
    if post_only:
        tp_params["postOnly"] = True
    return tp_client_oid, tp_price_rounded, tp_params


def build_emergency_close_client_oid(batch: ScheduledBatchOrder) -> str:
    """Build deterministic clientOrderId for emergency reduceOnly market close."""
    return build_deterministic_client_order_id(
        wave_id=f"{batch.wave_id}x",
        account_id=batch.account_id,
        batch_index=batch.batch_index,
        leg="E",
    )
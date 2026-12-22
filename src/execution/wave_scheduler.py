import random
from collections.abc import Awaitable, Callable, Mapping
from decimal import ROUND_CEILING, Decimal

from src.adapters.ccxt_futures import InstrumentMetadata
from src.execution.allocation_models import (
    AllocatorConfig,
    BatchDispatchResult,
    BatchExecutionStatus,
    RequoteFn,
    ScheduledBatchOrder,
    SleepFn,
    StrategySleeve,
    WaveAllocationPlan,
    WaveExecutionReport,
    build_deterministic_client_order_id,
    effective_liquidity_base,
)
from src.fees.fee_registry import ExecutionRole
from src.models.schemas import OrderSide


def effective_min_notional(config: AllocatorConfig, metadata: InstrumentMetadata) -> Decimal:
    meta_min = metadata.min_notional_usdt or Decimal(0)
    return max(config.min_notional_usdt, meta_min)


def meets_exchange_minimums(
    *,
    qty: Decimal,
    price: Decimal,
    metadata: InstrumentMetadata,
    min_notional_usdt: Decimal,
) -> bool:
    if qty <= Decimal(0):
        return False
    if metadata.min_amount is not None and qty < metadata.min_amount:
        return False
    return (qty * price) >= min_notional_usdt


def split_quantity_into_batches(
    *,
    total_qty: Decimal,
    reference_price: Decimal,
    metadata: InstrumentMetadata,
    min_notional_usdt: Decimal,
    max_batch_notional_usdt: Decimal,
    max_batches_per_account: int,
) -> list[Decimal]:
    total_notional = total_qty * reference_price
    if total_notional <= max_batch_notional_usdt:
        return [total_qty]

    raw_count = int(
        (total_notional / max_batch_notional_usdt).to_integral_value(rounding=ROUND_CEILING)
    )
    batch_count = max(1, min(max_batches_per_account, raw_count))

    target_slice = metadata.round_quantity_floor(total_qty / Decimal(batch_count))
    if target_slice <= Decimal(0) or (target_slice * reference_price) < min_notional_usdt:
        while batch_count > 1:
            batch_count -= 1
            target_slice = metadata.round_quantity_floor(total_qty / Decimal(batch_count))
            if target_slice > Decimal(0) and (target_slice * reference_price) >= min_notional_usdt:
                break
        else:
            return [total_qty]

    batches: list[Decimal] = []
    remaining = total_qty
    for idx in range(batch_count):
        if idx == batch_count - 1:
            slice_qty = metadata.round_quantity_floor(remaining)
        else:
            slice_qty = target_slice
            remaining -= slice_qty

        if slice_qty <= Decimal(0):
            continue
        if (slice_qty * reference_price) < min_notional_usdt and batches:
            batches[-1] = batches[-1] + slice_qty
        else:
            batches.append(slice_qty)

    return batches if batches else [total_qty]


def schedule_round_robin_batches(
    *,
    wave_id: str,
    symbol: str,
    side: OrderSide,
    ref_price: Decimal,
    entry_role: ExecutionRole,
    account_batches_map: Mapping[str, list[Decimal]],
    account_sleeve_map: Mapping[str, StrategySleeve],
    min_jitter_ms: int,
    max_jitter_ms: int,
    rng: random.Random,
) -> list[ScheduledBatchOrder]:
    """Schedule round-robin account batches with seeded shuffle and 50-300ms jitter."""
    max_rounds = max((len(b) for b in account_batches_map.values()), default=0)
    scheduled_batches: list[ScheduledBatchOrder] = []
    sequence_idx = 0

    for batch_idx in range(max_rounds):
        round_account_ids = [
            acc_id
            for acc_id, qty_list in account_batches_map.items()
            if batch_idx < len(qty_list)
        ]
        rng.shuffle(round_account_ids)

        for acc_id in round_account_ids:
            qty_list = account_batches_map[acc_id]
            qty = qty_list[batch_idx]
            delay_ms = 0 if sequence_idx == 0 else rng.randint(min_jitter_ms, max_jitter_ms)
            client_oid = build_deterministic_client_order_id(
                wave_id=wave_id,
                account_id=acc_id,
                batch_index=batch_idx,
                leg="E",
            )
            scheduled_batches.append(
                ScheduledBatchOrder(
                    wave_id=wave_id,
                    client_order_id=client_oid,
                    account_id=acc_id,
                    sleeve=account_sleeve_map[acc_id],
                    symbol=symbol,
                    side=side,
                    batch_index=batch_idx,
                    total_account_batches=len(qty_list),
                    sequence_order=sequence_idx,
                    quantity=qty,
                    reference_price=ref_price,
                    estimated_notional_usdt=qty * ref_price,
                    scheduled_delay_ms=delay_ms,
                    entry_role=entry_role,
                )
            )
            sequence_idx += 1

    return scheduled_batches


async def execute_wave_batches_with_requote(
    plan: WaveAllocationPlan,
    *,
    config: AllocatorConfig,
    metadata: InstrumentMetadata,
    requote_fn: RequoteFn,
    dispatch_fn: Callable[[ScheduledBatchOrder], Awaitable[None]],
    sleep: SleepFn,
) -> WaveExecutionReport:
    """Dispatch scheduled batches with injected 50-300ms jitter and mid-wave L2 re-quoting."""
    if not plan.approved or not plan.scheduled_batches or plan.side is None:
        return WaveExecutionReport(
            wave_id=plan.wave_id,
            total_batches_planned=len(plan.scheduled_batches),
            batches_dispatched=0,
            batches_aborted=len(plan.scheduled_batches),
            total_executed_quantity=Decimal(0),
            total_executed_notional_usdt=Decimal(0),
            total_jitter_ms=0,
            aborted_wave_early=False,
            results=(),
        )

    min_notional_usdt = effective_min_notional(config, metadata)
    results: list[BatchDispatchResult] = []
    dispatched_notional = Decimal(0)
    executed_qty_total = Decimal(0)
    total_jitter_ms = 0
    batches_dispatched = 0
    batches_aborted = 0
    aborted_early = False

    for idx, batch in enumerate(plan.scheduled_batches):
        if batch.scheduled_delay_ms > 0:
            await sleep(batch.scheduled_delay_ms / 1000.0)
            total_jitter_ms += batch.scheduled_delay_ms

        if idx == 0:
            await dispatch_fn(batch)
            dispatched_notional += batch.estimated_notional_usdt
            executed_qty_total += batch.quantity
            batches_dispatched += 1
            results.append(
                BatchDispatchResult(
                    client_order_id=batch.client_order_id,
                    account_id=batch.account_id,
                    batch_index=batch.batch_index,
                    status=BatchExecutionStatus.DISPATCHED,
                    original_quantity=batch.quantity,
                    executed_quantity=batch.quantity,
                    executed_notional_usdt=batch.estimated_notional_usdt,
                    delay_ms=batch.scheduled_delay_ms,
                    note="Initial wave batch dispatched.",
                )
            )
            continue

        fresh_ob = await requote_fn()
        if fresh_ob.spread_pct > config.max_requote_spread_pct:
            aborted_early = True
            for rem in plan.scheduled_batches[idx:]:
                batches_aborted += 1
                results.append(
                    BatchDispatchResult(
                        client_order_id=rem.client_order_id,
                        account_id=rem.account_id,
                        batch_index=rem.batch_index,
                        status=BatchExecutionStatus.ABORTED_SPREAD_SPIKE,
                        original_quantity=rem.quantity,
                        executed_quantity=Decimal(0),
                        executed_notional_usdt=Decimal(0),
                        delay_ms=rem.scheduled_delay_ms if rem == batch else 0,
                        requoted_spread_pct=fresh_ob.spread_pct,
                        note=(
                            f"Spread spike ({fresh_ob.spread_pct:.6f} > "
                            f"{config.max_requote_spread_pct}); remaining wave aborted."
                        ),
                    )
                )
            break

        _, _, fresh_base_liq = effective_liquidity_base(
            fresh_ob,
            side=plan.side,
            spread_band_pct=config.spread_band_pct,
            use_conservative_exit_liquidity=config.use_conservative_exit_liquidity,
        )
        fresh_cap = fresh_base_liq * config.max_orderbook_depth_pct
        remaining_cap = fresh_cap - dispatched_notional

        if remaining_cap <= Decimal(0):
            aborted_early = True
            for rem in plan.scheduled_batches[idx:]:
                batches_aborted += 1
                results.append(
                    BatchDispatchResult(
                        client_order_id=rem.client_order_id,
                        account_id=rem.account_id,
                        batch_index=rem.batch_index,
                        status=BatchExecutionStatus.ABORTED_LIQUIDITY_FADE,
                        original_quantity=rem.quantity,
                        executed_quantity=Decimal(0),
                        executed_notional_usdt=Decimal(0),
                        delay_ms=rem.scheduled_delay_ms if rem == batch else 0,
                        requoted_spread_pct=fresh_ob.spread_pct,
                        requoted_cap_usdt=fresh_cap,
                        note=(
                            f"Liquidity faded (fresh_cap={fresh_cap:.2f}, "
                            f"dispatched={dispatched_notional:.2f}); wave aborted."
                        ),
                    )
                )
            break

        fresh_price = fresh_ob.best_bid if plan.side == OrderSide.LONG else fresh_ob.best_ask
        if batch.entry_role == ExecutionRole.TAKER:
            fresh_price = fresh_ob.best_ask if plan.side == OrderSide.LONG else fresh_ob.best_bid

        if batch.quantity * fresh_price <= remaining_cap:
            exec_qty = batch.quantity
            exec_status = BatchExecutionStatus.DISPATCHED
            note = "Mid-wave re-quote passed."
        else:
            exec_qty = metadata.round_quantity_floor(remaining_cap / fresh_price)
            exec_status = BatchExecutionStatus.SHRUNK_AND_DISPATCHED
            note = (
                f"Batch shrunk from {batch.quantity} to {exec_qty} "
                f"to respect fresh liquidity cap ({remaining_cap:.2f} USDT)."
            )

        exec_notional = exec_qty * fresh_price
        if not meets_exchange_minimums(
            qty=exec_qty,
            price=fresh_price,
            metadata=metadata,
            min_notional_usdt=min_notional_usdt,
        ):
            batches_aborted += 1
            results.append(
                BatchDispatchResult(
                    client_order_id=batch.client_order_id,
                    account_id=batch.account_id,
                    batch_index=batch.batch_index,
                    status=BatchExecutionStatus.ABORTED_MIN_NOTIONAL,
                    original_quantity=batch.quantity,
                    executed_quantity=Decimal(0),
                    executed_notional_usdt=Decimal(0),
                    delay_ms=batch.scheduled_delay_ms,
                    requoted_spread_pct=fresh_ob.spread_pct,
                    requoted_cap_usdt=fresh_cap,
                    note=f"Shrunk batch notional ({exec_notional:.2f}) below min_notional.",
                )
            )
            continue

        updated_batch = batch.model_copy(
            update={
                "quantity": exec_qty,
                "reference_price": fresh_price,
                "estimated_notional_usdt": exec_notional,
            }
        )
        await dispatch_fn(updated_batch)
        dispatched_notional += exec_notional
        executed_qty_total += exec_qty
        batches_dispatched += 1
        results.append(
            BatchDispatchResult(
                client_order_id=batch.client_order_id,
                account_id=batch.account_id,
                batch_index=batch.batch_index,
                status=exec_status,
                original_quantity=batch.quantity,
                executed_quantity=exec_qty,
                executed_notional_usdt=exec_notional,
                delay_ms=batch.scheduled_delay_ms,
                requoted_spread_pct=fresh_ob.spread_pct,
                requoted_cap_usdt=fresh_cap,
                note=note,
            )
        )

    return WaveExecutionReport(
        wave_id=plan.wave_id,
        total_batches_planned=len(plan.scheduled_batches),
        batches_dispatched=batches_dispatched,
        batches_aborted=batches_aborted,
        total_executed_quantity=executed_qty_total,
        total_executed_notional_usdt=dispatched_notional,
        total_jitter_ms=total_jitter_ms,
        aborted_wave_early=aborted_early,
        results=tuple(results),
    )
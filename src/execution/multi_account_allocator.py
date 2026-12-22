import asyncio
import hashlib
import random
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal

from src.adapters.ccxt_futures import InstrumentMetadata, ValidatedOrderbook
from src.execution.allocation_models import (
    AccountAllocationDecision,
    AccountAllocationProfile,
    AllocatorConfig,
    BatchDispatchResult,
    BatchExecutionStatus,
    RequoteFn,
    RiskAdjustmentContext,
    ScheduledBatchOrder,
    SleepFn,
    StrategySleeve,
    WaveAllocationPlan,
    WaveExecutionReport,
    build_deterministic_client_order_id,
    compute_in_band_liquidity_usdt,
    effective_liquidity_base,
)
from src.execution.wave_scheduler import (
    effective_min_notional,
    execute_wave_batches_with_requote,
    meets_exchange_minimums,
    schedule_round_robin_batches,
    split_quantity_into_batches,
)
from src.fees.fee_registry import ExecutionRole, VenueFeeProfile, evaluate_cost_gate
from src.models.schemas import OrderSide, SignalAction, SignalDecision

__all__ = [
    "AccountAllocationDecision",
    "AccountAllocationProfile",
    "AllocatorConfig",
    "BatchDispatchResult",
    "BatchExecutionStatus",
    "MultiAccountLiquidityAllocator",
    "RequoteFn",
    "RiskAdjustmentContext",
    "ScheduledBatchOrder",
    "SleepFn",
    "StrategySleeve",
    "WaveAllocationPlan",
    "WaveExecutionReport",
    "build_deterministic_client_order_id",
    "compute_in_band_liquidity_usdt",
]


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


class MultiAccountLiquidityAllocator:
    """Allocates a signal wave across N accounts under strict liquidity, fee, and heat caps."""

    def __init__(
        self,
        config: AllocatorConfig | None = None,
        *,
        rng: random.Random | None = None,
        sleep: SleepFn | None = None,
    ) -> None:
        self._config: AllocatorConfig = config or AllocatorConfig()
        self._rng: random.Random = rng or random.Random()
        self._sleep: SleepFn = sleep or asyncio.sleep

    @property
    def config(self) -> AllocatorConfig:
        return self._config

    def _clamp_max_amount(self, qty: Decimal, metadata: InstrumentMetadata) -> Decimal:
        if metadata.max_amount is not None and qty > metadata.max_amount:
            return metadata.round_quantity_floor(metadata.max_amount)
        return qty

    def _compute_wave_id(self, decision: SignalDecision, symbol: str, side: OrderSide) -> str:
        raw = f"{decision.decision_id}:{symbol}:{side.value}:{decision.timestamp.isoformat()}"
        return f"wave-{hashlib.sha256(raw.encode()).hexdigest()[:16]}"

    def plan_wave(
        self,
        *,
        decision: SignalDecision,
        accounts: Sequence[AccountAllocationProfile],
        metadata: InstrumentMetadata,
        validated_ob: ValidatedOrderbook,
        fee_profile: VenueFeeProfile,
        stop_loss_price: Decimal,
        take_profit_price: Decimal | None = None,
        expected_move_pct: Decimal | None = None,
        funding_rate_per_interval: Decimal = Decimal(0),
        risk_context: RiskAdjustmentContext | None = None,
        now_utc: datetime | None = None,
    ) -> WaveAllocationPlan:
        ctx = risk_context or RiskAdjustmentContext()
        eval_now = now_utc or _utc_now()
        symbol = metadata.symbol

        if decision.symbol != symbol:
            raise ValueError(
                f"Symbol mismatch: decision='{decision.symbol}', metadata='{symbol}'."
            )
        if validated_ob.snapshot.symbol != symbol:
            raise ValueError(
                f"Symbol mismatch: orderbook='{validated_ob.snapshot.symbol}', metadata='{symbol}'."
            )

        if decision.action == SignalAction.HOLD:
            return WaveAllocationPlan(
                wave_id=f"hold-{str(decision.decision_id)[:8]}",
                symbol=symbol,
                side=None,
                approved=False,
                reference_price=validated_ob.mid_price,
                entry_side_liquidity_usdt=Decimal(0),
                exit_side_liquidity_usdt=Decimal(0),
                aggregate_liquidity_cap_usdt=Decimal(0),
                total_desired_notional_usdt=Decimal(0),
                total_approved_notional_usdt=Decimal(0),
                total_approved_quantity=Decimal(0),
                risk_context=ctx,
                rejection_reason=decision.rejection_reason or "Signal action is HOLD.",
            )

        side = OrderSide.LONG if decision.action == SignalAction.BUY else OrderSide.SHORT
        wave_id = self._compute_wave_id(decision, symbol, side)
        ref_price = validated_ob.best_bid if side == OrderSide.LONG else validated_ob.best_ask
        if self._config.entry_role == ExecutionRole.TAKER:
            ref_price = validated_ob.best_ask if side == OrderSide.LONG else validated_ob.best_bid

        entry_liq, exit_liq, base_liq = effective_liquidity_base(
            validated_ob,
            side=side,
            spread_band_pct=self._config.spread_band_pct,
            use_conservative_exit_liquidity=self._config.use_conservative_exit_liquidity,
        )
        aggregate_cap_usdt = base_liq * self._config.max_orderbook_depth_pct

        if not ctx.allow_new_entries or ctx.risk_multiplier <= Decimal(0):
            return WaveAllocationPlan(
                wave_id=wave_id,
                symbol=symbol,
                side=side,
                approved=False,
                reference_price=ref_price,
                entry_side_liquidity_usdt=entry_liq,
                exit_side_liquidity_usdt=exit_liq,
                aggregate_liquidity_cap_usdt=aggregate_cap_usdt,
                total_desired_notional_usdt=Decimal(0),
                total_approved_notional_usdt=Decimal(0),
                total_approved_quantity=Decimal(0),
                risk_context=ctx,
                rejection_reason=(
                    f"Blocked by RiskAdjustmentContext (regime={ctx.regime_label}, "
                    f"allow_new_entries={ctx.allow_new_entries}, "
                    f"risk_multiplier={ctx.risk_multiplier})."
                ),
            )

        if not stop_loss_price.is_finite() or stop_loss_price <= Decimal(0):
            raise ValueError(f"stop_loss_price must be finite and > 0, got {stop_loss_price!r}.")
        if side == OrderSide.LONG and stop_loss_price >= ref_price:
            raise ValueError(
                f"LONG stop_loss_price ({stop_loss_price}) must be < entry ({ref_price})."
            )
        if side == OrderSide.SHORT and stop_loss_price <= ref_price:
            raise ValueError(
                f"SHORT stop_loss_price ({stop_loss_price}) must be > entry ({ref_price})."
            )

        if take_profit_price is not None:
            if side == OrderSide.LONG and take_profit_price <= ref_price:
                raise ValueError(
                    f"LONG take_profit_price ({take_profit_price}) must be > entry ({ref_price})."
                )
            if side == OrderSide.SHORT and take_profit_price >= ref_price:
                raise ValueError(
                    f"SHORT take_profit_price ({take_profit_price}) must be < entry ({ref_price})."
                )
            derived_move_pct = abs(take_profit_price - ref_price) / ref_price
        elif expected_move_pct is not None:
            derived_move_pct = expected_move_pct
        else:
            raise ValueError(
                "Either take_profit_price or expected_move_pct is required for cost evaluation."
            )

        cost_gate = evaluate_cost_gate(
            fee_profile,
            expected_move_pct=derived_move_pct,
            entry_role=self._config.entry_role,
            exit_role=self._config.exit_role,
            spread_pct=validated_ob.spread_pct,
            estimated_slippage_pct=self._config.estimated_slippage_pct,
            holding_hours=self._config.expected_holding_hours,
            funding_rate_per_interval=funding_rate_per_interval,
            side=side,
            min_move_to_cost_ratio=self._config.min_move_to_cost_ratio,
            is_api_order=self._config.is_api_order,
            now_utc=eval_now,
        )

        if self._config.enforce_cost_gate and not cost_gate.approved:
            return WaveAllocationPlan(
                wave_id=wave_id,
                symbol=symbol,
                side=side,
                approved=False,
                reference_price=ref_price,
                entry_side_liquidity_usdt=entry_liq,
                exit_side_liquidity_usdt=exit_liq,
                aggregate_liquidity_cap_usdt=aggregate_cap_usdt,
                total_desired_notional_usdt=Decimal(0),
                total_approved_notional_usdt=Decimal(0),
                total_approved_quantity=Decimal(0),
                cost_gate=cost_gate,
                risk_context=ctx,
                rejection_reason=cost_gate.rejection_reason or "Rejected by venue cost gate.",
            )

        sl_distance_pct = abs(ref_price - stop_loss_price) / ref_price
        min_notional_usdt = effective_min_notional(self._config, metadata)

        eligible_desired: dict[str, tuple[AccountAllocationProfile, Decimal, bool, bool]] = {}
        rejected_decisions: dict[str, AccountAllocationDecision] = {}

        for acc in accounts:
            if not acc.active:
                rejected_decisions[acc.account_id] = AccountAllocationDecision(
                    account_id=acc.account_id,
                    sleeve=acc.sleeve,
                    approved=False,
                    desired_notional_usdt=Decimal(0),
                    approved_notional_usdt=Decimal(0),
                    approved_quantity=Decimal(0),
                    effective_leverage=Decimal(0),
                    capped_by_liquidity=False,
                    capped_by_leverage=False,
                    capped_by_portfolio_heat=False,
                    rejection_reason="Account is inactive.",
                )
                continue

            if (
                acc.sleeve == StrategySleeve.SCALP
                and ctx.skip_scalp_in_post_funding_caution
                and cost_gate.in_post_funding_caution_window
            ):
                rejected_decisions[acc.account_id] = AccountAllocationDecision(
                    account_id=acc.account_id,
                    sleeve=acc.sleeve,
                    approved=False,
                    desired_notional_usdt=Decimal(0),
                    approved_notional_usdt=Decimal(0),
                    approved_quantity=Decimal(0),
                    effective_leverage=Decimal(0),
                    capped_by_liquidity=False,
                    capped_by_leverage=False,
                    capped_by_portfolio_heat=False,
                    rejection_reason="SCALP skipped during post-funding spread caution window.",
                )
                continue

            if acc.correlated_exposure_count >= acc.max_correlated_positions:
                rejected_decisions[acc.account_id] = AccountAllocationDecision(
                    account_id=acc.account_id,
                    sleeve=acc.sleeve,
                    approved=False,
                    desired_notional_usdt=Decimal(0),
                    approved_notional_usdt=Decimal(0),
                    approved_quantity=Decimal(0),
                    effective_leverage=Decimal(0),
                    capped_by_liquidity=False,
                    capped_by_leverage=False,
                    capped_by_portfolio_heat=True,
                    rejection_reason=(
                        f"Correlation limit reached ({acc.correlated_exposure_count}/"
                        f"{acc.max_correlated_positions})."
                    ),
                )
                continue

            remaining_heat_pct = acc.max_portfolio_heat_pct - acc.current_open_risk_pct
            if remaining_heat_pct <= Decimal(0):
                rejected_decisions[acc.account_id] = AccountAllocationDecision(
                    account_id=acc.account_id,
                    sleeve=acc.sleeve,
                    approved=False,
                    desired_notional_usdt=Decimal(0),
                    approved_notional_usdt=Decimal(0),
                    approved_quantity=Decimal(0),
                    effective_leverage=Decimal(0),
                    capped_by_liquidity=False,
                    capped_by_leverage=False,
                    capped_by_portfolio_heat=True,
                    rejection_reason="Portfolio heat cap exhausted.",
                )
                continue

            effective_risk_pct = acc.max_risk_per_trade_pct * ctx.risk_multiplier
            capped_by_heat = False
            if effective_risk_pct > remaining_heat_pct:
                effective_risk_pct = remaining_heat_pct
                capped_by_heat = True

            risk_notional = (acc.equity_usdt * effective_risk_pct) / sl_distance_pct
            leverage_cap_notional = acc.equity_usdt * acc.max_leverage
            capped_by_leverage = False
            desired_notional = risk_notional
            if desired_notional > leverage_cap_notional:
                desired_notional = leverage_cap_notional
                capped_by_leverage = True

            eligible_desired[acc.account_id] = (
                acc,
                desired_notional,
                capped_by_leverage,
                capped_by_heat,
            )

        total_desired = sum((item[1] for item in eligible_desired.values()), Decimal(0))
        weighted_scores: dict[str, Decimal] = {
            acc_id: item[1] * item[0].tier_weight
            for acc_id, item in eligible_desired.items()
        }
        total_weighted = sum(weighted_scores.values(), Decimal(0))
        needs_liq_scaling = total_desired > aggregate_cap_usdt

        final_decisions: list[AccountAllocationDecision] = []
        account_batches_map: dict[str, list[Decimal]] = {}
        account_sleeve_map: dict[str, StrategySleeve] = {}

        remaining_wave_cap = aggregate_cap_usdt
        total_approved_notional = Decimal(0)
        total_approved_qty = Decimal(0)

        for acc in accounts:
            if acc.account_id in rejected_decisions:
                final_decisions.append(rejected_decisions[acc.account_id])
                continue

            profile, desired, capped_lev, capped_heat = eligible_desired[acc.account_id]
            capped_liq = False
            target_notional = desired

            if needs_liq_scaling and total_weighted > Decimal(0):
                share = weighted_scores[acc.account_id] / total_weighted
                scaled_notional = aggregate_cap_usdt * share
                if scaled_notional < target_notional:
                    target_notional = scaled_notional
                    capped_liq = True

            if target_notional > remaining_wave_cap:
                target_notional = remaining_wave_cap
                capped_liq = True

            raw_qty = target_notional / ref_price if target_notional > Decimal(0) else Decimal(0)
            floored_qty = metadata.round_quantity_floor(raw_qty)
            floored_qty = self._clamp_max_amount(floored_qty, metadata)
            approved_notional = floored_qty * ref_price

            if not meets_exchange_minimums(
                qty=floored_qty,
                price=ref_price,
                metadata=metadata,
                min_notional_usdt=min_notional_usdt,
            ):
                final_decisions.append(
                    AccountAllocationDecision(
                        account_id=profile.account_id,
                        sleeve=profile.sleeve,
                        approved=False,
                        desired_notional_usdt=desired,
                        approved_notional_usdt=Decimal(0),
                        approved_quantity=Decimal(0),
                        effective_leverage=Decimal(0),
                        capped_by_liquidity=capped_liq,
                        capped_by_leverage=capped_lev,
                        capped_by_portfolio_heat=capped_heat,
                        rejection_reason=(
                            f"Allocated notional ({approved_notional:.4f} USDT, qty={floored_qty}) "
                            f"below minimum required ({min_notional_usdt:.4f} USDT)."
                        ),
                    )
                )
                continue

            remaining_wave_cap -= approved_notional
            total_approved_notional += approved_notional
            total_approved_qty += floored_qty

            account_batches_map[profile.account_id] = split_quantity_into_batches(
                total_qty=floored_qty,
                reference_price=ref_price,
                metadata=metadata,
                min_notional_usdt=min_notional_usdt,
                max_batch_notional_usdt=self._config.max_batch_notional_usdt,
                max_batches_per_account=self._config.max_batches_per_account,
            )
            account_sleeve_map[profile.account_id] = profile.sleeve

            final_decisions.append(
                AccountAllocationDecision(
                    account_id=profile.account_id,
                    sleeve=profile.sleeve,
                    approved=True,
                    desired_notional_usdt=desired,
                    approved_notional_usdt=approved_notional,
                    approved_quantity=floored_qty,
                    effective_leverage=approved_notional / profile.equity_usdt,
                    capped_by_liquidity=capped_liq,
                    capped_by_leverage=capped_lev,
                    capped_by_portfolio_heat=capped_heat,
                    rejection_reason=None,
                )
            )

        scheduled_batches = schedule_round_robin_batches(
            wave_id=wave_id,
            symbol=symbol,
            side=side,
            ref_price=ref_price,
            entry_role=self._config.entry_role,
            account_batches_map=account_batches_map,
            account_sleeve_map=account_sleeve_map,
            min_jitter_ms=self._config.min_jitter_ms,
            max_jitter_ms=self._config.max_jitter_ms,
            rng=self._rng,
        )
        approved = len(scheduled_batches) > 0
        rejection_reason = (
            None
            if approved
            else "No accounts passed liquidity, heat, fee, or minimum notional guardrails."
        )
        return WaveAllocationPlan(
            wave_id=wave_id,
            symbol=symbol,
            side=side,
            approved=approved,
            reference_price=ref_price,
            entry_side_liquidity_usdt=entry_liq,
            exit_side_liquidity_usdt=exit_liq,
            aggregate_liquidity_cap_usdt=aggregate_cap_usdt,
            total_desired_notional_usdt=total_desired,
            total_approved_notional_usdt=total_approved_notional,
            total_approved_quantity=total_approved_qty,
            cost_gate=cost_gate,
            risk_context=ctx,
            account_decisions=tuple(final_decisions),
            scheduled_batches=tuple(scheduled_batches),
            rejection_reason=rejection_reason,
        )

    async def execute_wave_with_requote(
        self,
        plan: WaveAllocationPlan,
        *,
        metadata: InstrumentMetadata,
        requote_fn: RequoteFn,
        dispatch_fn: Callable[[ScheduledBatchOrder], Awaitable[None]],
    ) -> WaveExecutionReport:
        """Dispatch scheduled batches with injected 50-300ms jitter and mid-wave L2 re-quoting."""
        return await execute_wave_batches_with_requote(
            plan,
            config=self._config,
            metadata=metadata,
            requote_fn=requote_fn,
            dispatch_fn=dispatch_fn,
            sleep=self._sleep,
        )
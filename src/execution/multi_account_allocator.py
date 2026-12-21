from __future__ import annotations

import asyncio
import hashlib
import math
import random
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.adapters.ccxt_futures import InstrumentMetadata, ValidatedOrderbook
from src.fees.fee_registry import (
    CostGateResult,
    ExecutionRole,
    VenueFeeProfile,
    evaluate_cost_gate,
)
from src.models.schemas import OrderSide, SignalAction, SignalDecision

SleepFn = Callable[[float], Awaitable[None]]
RequoteFn = Callable[[], Awaitable[ValidatedOrderbook]]

_DECIMAL_ZERO = Decimal(0)
_DECIMAL_ONE = Decimal(1)
_MAX_DEPTH_CAP = Decimal("0.05")
_MAX_RISK_PER_TRADE = Decimal("0.10")
_MAX_PORTFOLIO_HEAT = Decimal("0.20")
_MIN_JITTER_MS_LIMIT = 50
_MAX_JITTER_MS_LIMIT = 300


class StrategySleeve(str, Enum):
    """Ring-fenced capital sleeves for separating swing and scalp risk budgets."""

    SWING = "SWING"
    SCALP = "SCALP"


class AccountAllocationProfile(BaseModel):
    """Risk budget, leverage ceiling, and portfolio heat state for one trading account."""

    model_config = ConfigDict(frozen=True)

    account_id: str = Field(..., min_length=2)
    equity_usdt: Decimal = Field(..., gt=_DECIMAL_ZERO)
    active: bool = Field(default=True)
    sleeve: StrategySleeve = Field(default=StrategySleeve.SWING)
    tier_weight: Decimal = Field(default=_DECIMAL_ONE, gt=_DECIMAL_ZERO)
    max_risk_per_trade_pct: Decimal = Field(default=Decimal("0.01"), gt=_DECIMAL_ZERO)
    max_leverage: Decimal = Field(default=Decimal(5), gt=_DECIMAL_ZERO)
    current_open_risk_pct: Decimal = Field(default=_DECIMAL_ZERO, ge=_DECIMAL_ZERO)
    max_portfolio_heat_pct: Decimal = Field(default=Decimal("0.05"), gt=_DECIMAL_ZERO)
    correlated_exposure_count: int = Field(default=0, ge=0)
    max_correlated_positions: int = Field(default=3, ge=1)

    @model_validator(mode="after")
    def _validate_account(self) -> AccountAllocationProfile:
        if self.max_risk_per_trade_pct > _MAX_RISK_PER_TRADE:
            raise ValueError(
                f"Account '{self.account_id}' max_risk_per_trade_pct "
                f"({self.max_risk_per_trade_pct}) exceeds hard cap {_MAX_RISK_PER_TRADE}."
            )
        if self.max_portfolio_heat_pct > _MAX_PORTFOLIO_HEAT:
            raise ValueError(
                f"Account '{self.account_id}' max_portfolio_heat_pct "
                f"({self.max_portfolio_heat_pct}) exceeds hard cap {_MAX_PORTFOLIO_HEAT}."
            )
        for field_name, val in (
            ("equity_usdt", self.equity_usdt),
            ("tier_weight", self.tier_weight),
            ("max_leverage", self.max_leverage),
            ("current_open_risk_pct", self.current_open_risk_pct),
        ):
            if not val.is_finite():
                raise ValueError(f"Account '{self.account_id}' {field_name} must be finite.")
        return self


class RiskAdjustmentContext(BaseModel):
    """Pluggable Tri-Layer V3.5 hook (regime, break monitor, meta-label throttle)."""

    model_config = ConfigDict(frozen=True)

    risk_multiplier: Decimal = Field(default=_DECIMAL_ONE, ge=_DECIMAL_ZERO, le=_DECIMAL_ONE)
    regime_label: str = Field(default="NEUTRAL", min_length=1)
    allow_new_entries: bool = Field(default=True)
    skip_scalp_in_post_funding_caution: bool = Field(default=True)
    notes: str = Field(default="")


class AllocatorConfig(BaseModel):
    """Liquidity, batch splitting, jitter, and cost-gate guardrails for wave allocation."""

    model_config = ConfigDict(frozen=True)

    spread_band_pct: Decimal = Field(default=Decimal("0.005"), gt=_DECIMAL_ZERO)
    max_orderbook_depth_pct: Decimal = Field(default=Decimal("0.05"), gt=_DECIMAL_ZERO)
    use_conservative_exit_liquidity: bool = Field(default=True)
    min_notional_usdt: Decimal = Field(default=Decimal(10), gt=_DECIMAL_ZERO)
    max_batch_notional_usdt: Decimal = Field(default=Decimal(2500), gt=_DECIMAL_ZERO)
    max_batches_per_account: int = Field(default=5, ge=1, le=20)
    min_jitter_ms: int = Field(default=_MIN_JITTER_MS_LIMIT, ge=_MIN_JITTER_MS_LIMIT)
    max_jitter_ms: int = Field(default=_MAX_JITTER_MS_LIMIT, le=_MAX_JITTER_MS_LIMIT)
    max_requote_spread_pct: Decimal = Field(default=Decimal("0.005"), gt=_DECIMAL_ZERO)
    entry_role: ExecutionRole = Field(default=ExecutionRole.MAKER)
    exit_role: ExecutionRole = Field(default=ExecutionRole.MAKER)
    estimated_slippage_pct: Decimal = Field(default=_DECIMAL_ZERO, ge=_DECIMAL_ZERO)
    expected_holding_hours: Decimal = Field(default=Decimal(4), ge=_DECIMAL_ZERO)
    min_move_to_cost_ratio: Decimal = Field(default=Decimal("4.0"), gt=_DECIMAL_ZERO)
    enforce_cost_gate: bool = Field(default=True)
    is_api_order: bool = Field(default=True)

    @model_validator(mode="after")
    def _validate_guardrails(self) -> AllocatorConfig:
        if self.max_orderbook_depth_pct > _MAX_DEPTH_CAP:
            raise ValueError(
                f"max_orderbook_depth_pct ({self.max_orderbook_depth_pct}) exceeds V2 hard cap "
                f"{_MAX_DEPTH_CAP} (5%)."
            )
        if self.max_jitter_ms < self.min_jitter_ms:
            raise ValueError("max_jitter_ms must be >= min_jitter_ms.")
        return self


class AccountAllocationDecision(BaseModel):
    """Per-account sizing decision inside a signal wave."""

    model_config = ConfigDict(frozen=True)

    account_id: str
    sleeve: StrategySleeve
    approved: bool
    desired_notional_usdt: Decimal = Field(..., ge=_DECIMAL_ZERO)
    approved_notional_usdt: Decimal = Field(..., ge=_DECIMAL_ZERO)
    approved_quantity: Decimal = Field(..., ge=_DECIMAL_ZERO)
    effective_leverage: Decimal = Field(..., ge=_DECIMAL_ZERO)
    capped_by_liquidity: bool
    capped_by_leverage: bool
    capped_by_portfolio_heat: bool
    rejection_reason: str | None = None


class ScheduledBatchOrder(BaseModel):
    """Single deterministic execution batch slice ready for Modul 2C LiveExecutor."""

    model_config = ConfigDict(frozen=True)

    wave_id: str
    client_order_id: str = Field(..., min_length=8, max_length=28)
    account_id: str
    sleeve: StrategySleeve
    symbol: str
    side: OrderSide
    batch_index: int = Field(..., ge=0)
    total_account_batches: int = Field(..., ge=1)
    sequence_order: int = Field(..., ge=0)
    quantity: Decimal = Field(..., gt=_DECIMAL_ZERO)
    reference_price: Decimal = Field(..., gt=_DECIMAL_ZERO)
    estimated_notional_usdt: Decimal = Field(..., gt=_DECIMAL_ZERO)
    scheduled_delay_ms: int = Field(..., ge=0)
    entry_role: ExecutionRole


class WaveAllocationPlan(BaseModel):
    """Complete pre-dispatch plan for a multi-account signal wave."""

    model_config = ConfigDict(frozen=True)

    wave_id: str
    symbol: str
    side: OrderSide | None
    approved: bool
    reference_price: Decimal = Field(..., ge=_DECIMAL_ZERO)
    entry_side_liquidity_usdt: Decimal = Field(..., ge=_DECIMAL_ZERO)
    exit_side_liquidity_usdt: Decimal = Field(..., ge=_DECIMAL_ZERO)
    aggregate_liquidity_cap_usdt: Decimal = Field(..., ge=_DECIMAL_ZERO)
    total_desired_notional_usdt: Decimal = Field(..., ge=_DECIMAL_ZERO)
    total_approved_notional_usdt: Decimal = Field(..., ge=_DECIMAL_ZERO)
    total_approved_quantity: Decimal = Field(..., ge=_DECIMAL_ZERO)
    cost_gate: CostGateResult | None = None
    risk_context: RiskAdjustmentContext
    account_decisions: tuple[AccountAllocationDecision, ...] = ()
    scheduled_batches: tuple[ScheduledBatchOrder, ...] = ()
    rejection_reason: str | None = None


class BatchExecutionStatus(str, Enum):
    """Outcome status for a scheduled batch during mid-wave execution."""

    DISPATCHED = "DISPATCHED"
    SHRUNK_AND_DISPATCHED = "SHRUNK_AND_DISPATCHED"
    ABORTED_LIQUIDITY_FADE = "ABORTED_LIQUIDITY_FADE"
    ABORTED_SPREAD_SPIKE = "ABORTED_SPREAD_SPIKE"
    ABORTED_MIN_NOTIONAL = "ABORTED_MIN_NOTIONAL"


class BatchDispatchResult(BaseModel):
    """Telemetry record for each batch evaluated during mid-wave re-quote execution."""

    model_config = ConfigDict(frozen=True)

    client_order_id: str
    account_id: str
    batch_index: int
    status: BatchExecutionStatus
    original_quantity: Decimal
    executed_quantity: Decimal
    executed_notional_usdt: Decimal
    delay_ms: int
    requoted_spread_pct: Decimal | None = None
    requoted_cap_usdt: Decimal | None = None
    note: str = ""


class WaveExecutionReport(BaseModel):
    """Summary emitted after executing all batches in a signal wave."""

    model_config = ConfigDict(frozen=True)

    wave_id: str
    total_batches_planned: int
    batches_dispatched: int
    batches_aborted: int
    total_executed_quantity: Decimal
    total_executed_notional_usdt: Decimal
    total_jitter_ms: int
    aborted_wave_early: bool
    results: tuple[BatchDispatchResult, ...]


def _decimal_from_float(value: float) -> Decimal:
    if not math.isfinite(value):
        raise ValueError(f"Non-finite float cannot be converted to Decimal: {value!r}.")
    return Decimal(str(value))


def build_deterministic_client_order_id(
    *,
    wave_id: str,
    account_id: str,
    batch_index: int,
    leg: Literal["E", "S", "T"] = "E",
) -> str:
    """Build a 28-char lowercase alphanumeric deterministic clientOrderId safe across CEXs."""
    payload = f"{wave_id}:{account_id}:{batch_index}:{leg}".encode()
    digest = hashlib.sha256(payload).hexdigest()[:25]
    return f"dtc{digest}"


def compute_in_band_liquidity_usdt(
    validated_ob: ValidatedOrderbook,
    *,
    spread_band_pct: Decimal,
) -> tuple[Decimal, Decimal]:
    """Compute exact Decimal (bid_liquidity_usdt, ask_liquidity_usdt) inside spread_band_pct."""
    mid = validated_ob.mid_price
    min_bid = mid * (_DECIMAL_ONE - spread_band_pct)
    max_ask = mid * (_DECIMAL_ONE + spread_band_pct)

    bid_liq = _DECIMAL_ZERO
    for level in validated_ob.snapshot.bids:
        price = _decimal_from_float(level.price)
        qty = _decimal_from_float(level.quantity)
        if price >= min_bid:
            bid_liq += price * qty

    ask_liq = _DECIMAL_ZERO
    for level in validated_ob.snapshot.asks:
        price = _decimal_from_float(level.price)
        qty = _decimal_from_float(level.quantity)
        if price <= max_ask:
            ask_liq += price * qty

    return bid_liq, ask_liq


def _effective_liquidity_base(
    validated_ob: ValidatedOrderbook,
    *,
    side: OrderSide,
    spread_band_pct: Decimal,
    use_conservative_exit_liquidity: bool,
) -> tuple[Decimal, Decimal, Decimal]:
    bid_liq, ask_liq = compute_in_band_liquidity_usdt(
        validated_ob,
        spread_band_pct=spread_band_pct,
    )
    entry_liq = ask_liq if side == OrderSide.LONG else bid_liq
    exit_liq = bid_liq if side == OrderSide.LONG else ask_liq
    base_liq = min(entry_liq, exit_liq) if use_conservative_exit_liquidity else entry_liq
    return entry_liq, exit_liq, base_liq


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

    def _effective_min_notional(self, metadata: InstrumentMetadata) -> Decimal:
        meta_min = metadata.min_notional_usdt or _DECIMAL_ZERO
        return max(self._config.min_notional_usdt, meta_min)

    def _meets_exchange_minimums(
        self,
        *,
        qty: Decimal,
        price: Decimal,
        metadata: InstrumentMetadata,
        min_notional_usdt: Decimal,
    ) -> bool:
        if qty <= _DECIMAL_ZERO:
            return False
        if metadata.min_amount is not None and qty < metadata.min_amount:
            return False
        return (qty * price) >= min_notional_usdt

    def _clamp_max_amount(self, qty: Decimal, metadata: InstrumentMetadata) -> Decimal:
        if metadata.max_amount is not None and qty > metadata.max_amount:
            return metadata.round_quantity_floor(metadata.max_amount)
        return qty

    def _split_quantity_into_batches(
        self,
        *,
        total_qty: Decimal,
        reference_price: Decimal,
        metadata: InstrumentMetadata,
        min_notional_usdt: Decimal,
    ) -> list[Decimal]:
        total_notional = total_qty * reference_price
        if total_notional <= self._config.max_batch_notional_usdt:
            return [total_qty]

        raw_count = int((total_notional / self._config.max_batch_notional_usdt).to_integral_value(
            rounding="ROUND_CEILING"
        ))
        batch_count = max(1, min(self._config.max_batches_per_account, raw_count))

        target_slice = metadata.round_quantity_floor(total_qty / Decimal(batch_count))
        if target_slice <= _DECIMAL_ZERO or (target_slice * reference_price) < min_notional_usdt:
            # Reduce batch count until every slice clears min_notional.
            while batch_count > 1:
                batch_count -= 1
                target_slice = metadata.round_quantity_floor(total_qty / Decimal(batch_count))
                if target_slice > _DECIMAL_ZERO and (target_slice * reference_price) >= min_notional_usdt:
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

            if slice_qty <= _DECIMAL_ZERO:
                continue
            if (slice_qty * reference_price) < min_notional_usdt and batches:
                batches[-1] = batches[-1] + slice_qty
            else:
                batches.append(slice_qty)

        return batches if batches else [total_qty]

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
        funding_rate_per_interval: Decimal = _DECIMAL_ZERO,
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
                entry_side_liquidity_usdt=_DECIMAL_ZERO,
                exit_side_liquidity_usdt=_DECIMAL_ZERO,
                aggregate_liquidity_cap_usdt=_DECIMAL_ZERO,
                total_desired_notional_usdt=_DECIMAL_ZERO,
                total_approved_notional_usdt=_DECIMAL_ZERO,
                total_approved_quantity=_DECIMAL_ZERO,
                risk_context=ctx,
                rejection_reason=decision.rejection_reason or "Signal action is HOLD.",
            )

        side = OrderSide.LONG if decision.action == SignalAction.BUY else OrderSide.SHORT
        wave_id = self._compute_wave_id(decision, symbol, side)
        ref_price = validated_ob.best_bid if side == OrderSide.LONG else validated_ob.best_ask
        if self._config.entry_role == ExecutionRole.TAKER:
            ref_price = validated_ob.best_ask if side == OrderSide.LONG else validated_ob.best_bid

        entry_liq, exit_liq, base_liq = _effective_liquidity_base(
            validated_ob,
            side=side,
            spread_band_pct=self._config.spread_band_pct,
            use_conservative_exit_liquidity=self._config.use_conservative_exit_liquidity,
        )
        aggregate_cap_usdt = base_liq * self._config.max_orderbook_depth_pct

        if not ctx.allow_new_entries or ctx.risk_multiplier <= _DECIMAL_ZERO:
            return WaveAllocationPlan(
                wave_id=wave_id,
                symbol=symbol,
                side=side,
                approved=False,
                reference_price=ref_price,
                entry_side_liquidity_usdt=entry_liq,
                exit_side_liquidity_usdt=exit_liq,
                aggregate_liquidity_cap_usdt=aggregate_cap_usdt,
                total_desired_notional_usdt=_DECIMAL_ZERO,
                total_approved_notional_usdt=_DECIMAL_ZERO,
                total_approved_quantity=_DECIMAL_ZERO,
                risk_context=ctx,
                rejection_reason=(
                    f"Blocked by RiskAdjustmentContext (regime={ctx.regime_label}, "
                    f"allow_new_entries={ctx.allow_new_entries}, "
                    f"risk_multiplier={ctx.risk_multiplier})."
                ),
            )

        if not stop_loss_price.is_finite() or stop_loss_price <= _DECIMAL_ZERO:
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
                total_desired_notional_usdt=_DECIMAL_ZERO,
                total_approved_notional_usdt=_DECIMAL_ZERO,
                total_approved_quantity=_DECIMAL_ZERO,
                cost_gate=cost_gate,
                risk_context=ctx,
                rejection_reason=cost_gate.rejection_reason or "Rejected by venue cost gate.",
            )

        sl_distance_pct = abs(ref_price - stop_loss_price) / ref_price
        min_notional_usdt = self._effective_min_notional(metadata)

        # Pass 1: Compute per-account desired notional capped by risk, leverage, and portfolio heat.
        eligible_desired: dict[str, tuple[AccountAllocationProfile, Decimal, bool, bool]] = {}
        rejected_decisions: dict[str, AccountAllocationDecision] = {}

        for acc in accounts:
            if not acc.active:
                rejected_decisions[acc.account_id] = AccountAllocationDecision(
                    account_id=acc.account_id,
                    sleeve=acc.sleeve,
                    approved=False,
                    desired_notional_usdt=_DECIMAL_ZERO,
                    approved_notional_usdt=_DECIMAL_ZERO,
                    approved_quantity=_DECIMAL_ZERO,
                    effective_leverage=_DECIMAL_ZERO,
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
                    desired_notional_usdt=_DECIMAL_ZERO,
                    approved_notional_usdt=_DECIMAL_ZERO,
                    approved_quantity=_DECIMAL_ZERO,
                    effective_leverage=_DECIMAL_ZERO,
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
                    desired_notional_usdt=_DECIMAL_ZERO,
                    approved_notional_usdt=_DECIMAL_ZERO,
                    approved_quantity=_DECIMAL_ZERO,
                    effective_leverage=_DECIMAL_ZERO,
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
            if remaining_heat_pct <= _DECIMAL_ZERO:
                rejected_decisions[acc.account_id] = AccountAllocationDecision(
                    account_id=acc.account_id,
                    sleeve=acc.sleeve,
                    approved=False,
                    desired_notional_usdt=_DECIMAL_ZERO,
                    approved_notional_usdt=_DECIMAL_ZERO,
                    approved_quantity=_DECIMAL_ZERO,
                    effective_leverage=_DECIMAL_ZERO,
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

        total_desired = sum((item[1] for item in eligible_desired.values()), _DECIMAL_ZERO)

        # Pass 2: Tier-weighted proportional scaling under aggregate 5% orderbook depth cap.
        weighted_scores: dict[str, Decimal] = {
            acc_id: item[1] * item[0].tier_weight
            for acc_id, item in eligible_desired.items()
        }
        total_weighted = sum(weighted_scores.values(), _DECIMAL_ZERO)
        needs_liq_scaling = total_desired > aggregate_cap_usdt

        final_decisions: list[AccountAllocationDecision] = []
        scheduled_batches: list[ScheduledBatchOrder] = []
        account_batches_map: dict[str, list[Decimal]] = {}
        account_sleeve_map: dict[str, StrategySleeve] = {}

        remaining_wave_cap = aggregate_cap_usdt
        total_approved_notional = _DECIMAL_ZERO
        total_approved_qty = _DECIMAL_ZERO

        for acc in accounts:
            if acc.account_id in rejected_decisions:
                final_decisions.append(rejected_decisions[acc.account_id])
                continue

            profile, desired, capped_lev, capped_heat = eligible_desired[acc.account_id]
            capped_liq = False
            target_notional = desired

            if needs_liq_scaling and total_weighted > _DECIMAL_ZERO:
                share = weighted_scores[acc.account_id] / total_weighted
                scaled_notional = aggregate_cap_usdt * share
                if scaled_notional < target_notional:
                    target_notional = scaled_notional
                    capped_liq = True

            if target_notional > remaining_wave_cap:
                target_notional = remaining_wave_cap
                capped_liq = True

            raw_qty = target_notional / ref_price if target_notional > _DECIMAL_ZERO else _DECIMAL_ZERO
            floored_qty = metadata.round_quantity_floor(raw_qty)
            floored_qty = self._clamp_max_amount(floored_qty, metadata)
            approved_notional = floored_qty * ref_price

            if not self._meets_exchange_minimums(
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
                        approved_notional_usdt=_DECIMAL_ZERO,
                        approved_quantity=_DECIMAL_ZERO,
                        effective_leverage=_DECIMAL_ZERO,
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
            eff_leverage = approved_notional / profile.equity_usdt

            batches = self._split_quantity_into_batches(
                total_qty=floored_qty,
                reference_price=ref_price,
                metadata=metadata,
                min_notional_usdt=min_notional_usdt,
            )
            account_batches_map[profile.account_id] = batches
            account_sleeve_map[profile.account_id] = profile.sleeve

            final_decisions.append(
                AccountAllocationDecision(
                    account_id=profile.account_id,
                    sleeve=profile.sleeve,
                    approved=True,
                    desired_notional_usdt=desired,
                    approved_notional_usdt=approved_notional,
                    approved_quantity=floored_qty,
                    effective_leverage=eff_leverage,
                    capped_by_liquidity=capped_liq,
                    capped_by_leverage=capped_lev,
                    capped_by_portfolio_heat=capped_heat,
                    rejection_reason=None,
                )
            )

        # Pass 3: Round-robin batch scheduling with seeded shuffle to prevent self-front-running.
        max_rounds = max((len(b) for b in account_batches_map.values()), default=0)
        sequence_idx = 0
        for batch_idx in range(max_rounds):
            round_account_ids = [
                acc_id
                for acc_id, qty_list in account_batches_map.items()
                if batch_idx < len(qty_list)
            ]
            self._rng.shuffle(round_account_ids)

            for acc_id in round_account_ids:
                qty_list = account_batches_map[acc_id]
                qty = qty_list[batch_idx]
                delay_ms = (
                    0
                    if sequence_idx == 0
                    else self._rng.randint(
                        self._config.min_jitter_ms,
                        self._config.max_jitter_ms,
                    )
                )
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
                        entry_role=self._config.entry_role,
                    )
                )
                sequence_idx += 1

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
        if not plan.approved or not plan.scheduled_batches or plan.side is None:
            return WaveExecutionReport(
                wave_id=plan.wave_id,
                total_batches_planned=len(plan.scheduled_batches),
                batches_dispatched=0,
                batches_aborted=len(plan.scheduled_batches),
                total_executed_quantity=_DECIMAL_ZERO,
                total_executed_notional_usdt=_DECIMAL_ZERO,
                total_jitter_ms=0,
                aborted_wave_early=False,
                results=(),
            )

        min_notional_usdt = self._effective_min_notional(metadata)
        results: list[BatchDispatchResult] = []
        dispatched_notional = _DECIMAL_ZERO
        executed_qty_total = _DECIMAL_ZERO
        total_jitter_ms = 0
        batches_dispatched = 0
        batches_aborted = 0
        aborted_early = False

        for idx, batch in enumerate(plan.scheduled_batches):
            if batch.scheduled_delay_ms > 0:
                await self._sleep(batch.scheduled_delay_ms / 1000.0)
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

            # Mid-wave orderbook re-quote before every subsequent batch.
            fresh_ob = await requote_fn()
            if fresh_ob.spread_pct > self._config.max_requote_spread_pct:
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
                            executed_quantity=_DECIMAL_ZERO,
                            executed_notional_usdt=_DECIMAL_ZERO,
                            delay_ms=rem.scheduled_delay_ms if rem == batch else 0,
                            requoted_spread_pct=fresh_ob.spread_pct,
                            note=(
                                f"Spread spike ({fresh_ob.spread_pct:.6f} > "
                                f"{self._config.max_requote_spread_pct}); remaining wave aborted."
                            ),
                        )
                    )
                break

            _, _, fresh_base_liq = _effective_liquidity_base(
                fresh_ob,
                side=plan.side,
                spread_band_pct=self._config.spread_band_pct,
                use_conservative_exit_liquidity=self._config.use_conservative_exit_liquidity,
            )
            fresh_cap = fresh_base_liq * self._config.max_orderbook_depth_pct
            remaining_cap = fresh_cap - dispatched_notional

            if remaining_cap <= _DECIMAL_ZERO:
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
                            executed_quantity=_DECIMAL_ZERO,
                            executed_notional_usdt=_DECIMAL_ZERO,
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
            if not self._meets_exchange_minimums(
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
                        executed_quantity=_DECIMAL_ZERO,
                        executed_notional_usdt=_DECIMAL_ZERO,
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
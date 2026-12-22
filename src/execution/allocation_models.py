import math
from collections.abc import Awaitable, Callable
from decimal import Decimal
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.adapters.ccxt_futures import ValidatedOrderbook
from src.fees.fee_registry import CostGateResult, ExecutionRole
from src.models.schemas import OrderSide

SleepFn = Callable[[float], Awaitable[None]]
RequoteFn = Callable[[], Awaitable[ValidatedOrderbook]]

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
    equity_usdt: Decimal = Field(..., gt=Decimal(0))
    active: bool = Field(default=True)
    sleeve: StrategySleeve = Field(default=StrategySleeve.SWING)
    tier_weight: Decimal = Field(default=Decimal(1), gt=Decimal(0))
    max_risk_per_trade_pct: Decimal = Field(default=Decimal("0.01"), gt=Decimal(0))
    max_leverage: Decimal = Field(default=Decimal(5), gt=Decimal(0))
    current_open_risk_pct: Decimal = Field(default=Decimal(0), ge=Decimal(0))
    max_portfolio_heat_pct: Decimal = Field(default=Decimal("0.05"), gt=Decimal(0))
    correlated_exposure_count: int = Field(default=0, ge=0)
    max_correlated_positions: int = Field(default=3, ge=1)

    @model_validator(mode="after")
    def _validate_account(self) -> "AccountAllocationProfile":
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

    risk_multiplier: Decimal = Field(default=Decimal(1), ge=Decimal(0), le=Decimal(1))
    regime_label: str = Field(default="NEUTRAL", min_length=1)
    allow_new_entries: bool = Field(default=True)
    skip_scalp_in_post_funding_caution: bool = Field(default=True)
    notes: str = Field(default="")


class AllocatorConfig(BaseModel):
    """Liquidity, batch splitting, jitter, and cost-gate guardrails for wave allocation."""

    model_config = ConfigDict(frozen=True)

    spread_band_pct: Decimal = Field(default=Decimal("0.005"), gt=Decimal(0))
    max_orderbook_depth_pct: Decimal = Field(default=Decimal("0.05"), gt=Decimal(0))
    use_conservative_exit_liquidity: bool = Field(default=True)
    min_notional_usdt: Decimal = Field(default=Decimal(10), gt=Decimal(0))
    max_batch_notional_usdt: Decimal = Field(default=Decimal(2500), gt=Decimal(0))
    max_batches_per_account: int = Field(default=5, ge=1, le=20)
    min_jitter_ms: int = Field(default=_MIN_JITTER_MS_LIMIT, ge=_MIN_JITTER_MS_LIMIT)
    max_jitter_ms: int = Field(default=_MAX_JITTER_MS_LIMIT, le=_MAX_JITTER_MS_LIMIT)
    max_requote_spread_pct: Decimal = Field(default=Decimal("0.005"), gt=Decimal(0))
    entry_role: ExecutionRole = Field(default=ExecutionRole.MAKER)
    exit_role: ExecutionRole = Field(default=ExecutionRole.MAKER)
    estimated_slippage_pct: Decimal = Field(default=Decimal(0), ge=Decimal(0))
    expected_holding_hours: Decimal = Field(default=Decimal(4), ge=Decimal(0))
    min_move_to_cost_ratio: Decimal = Field(default=Decimal("4.0"), gt=Decimal(0))
    enforce_cost_gate: bool = Field(default=True)
    is_api_order: bool = Field(default=True)

    @model_validator(mode="after")
    def _validate_guardrails(self) -> "AllocatorConfig":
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
    desired_notional_usdt: Decimal = Field(..., ge=Decimal(0))
    approved_notional_usdt: Decimal = Field(..., ge=Decimal(0))
    approved_quantity: Decimal = Field(..., ge=Decimal(0))
    effective_leverage: Decimal = Field(..., ge=Decimal(0))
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
    quantity: Decimal = Field(..., gt=Decimal(0))
    reference_price: Decimal = Field(..., gt=Decimal(0))
    estimated_notional_usdt: Decimal = Field(..., gt=Decimal(0))
    scheduled_delay_ms: int = Field(..., ge=0)
    entry_role: ExecutionRole


class WaveAllocationPlan(BaseModel):
    """Complete pre-dispatch plan for a multi-account signal wave."""

    model_config = ConfigDict(frozen=True)

    wave_id: str
    symbol: str
    side: OrderSide | None
    approved: bool
    reference_price: Decimal = Field(..., ge=Decimal(0))
    entry_side_liquidity_usdt: Decimal = Field(..., ge=Decimal(0))
    exit_side_liquidity_usdt: Decimal = Field(..., ge=Decimal(0))
    aggregate_liquidity_cap_usdt: Decimal = Field(..., ge=Decimal(0))
    total_desired_notional_usdt: Decimal = Field(..., ge=Decimal(0))
    total_approved_notional_usdt: Decimal = Field(..., ge=Decimal(0))
    total_approved_quantity: Decimal = Field(..., ge=Decimal(0))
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


def decimal_from_float(value: float) -> Decimal:
    if not math.isfinite(value):
        raise ValueError(f"Non-finite float cannot be converted to Decimal: {value!r}.")
    return Decimal(str(value))


def compute_in_band_liquidity_usdt(
    validated_ob: ValidatedOrderbook,
    *,
    spread_band_pct: Decimal,
) -> tuple[Decimal, Decimal]:
    """Compute exact Decimal (bid_liquidity_usdt, ask_liquidity_usdt) inside spread_band_pct."""
    mid = validated_ob.mid_price
    min_bid = mid * (Decimal(1) - spread_band_pct)
    max_ask = mid * (Decimal(1) + spread_band_pct)

    bid_liq = Decimal(0)
    for level in validated_ob.snapshot.bids:
        price = decimal_from_float(level.price)
        qty = decimal_from_float(level.quantity)
        if price >= min_bid:
            bid_liq += price * qty

    ask_liq = Decimal(0)
    for level in validated_ob.snapshot.asks:
        price = decimal_from_float(level.price)
        qty = decimal_from_float(level.quantity)
        if price <= max_ask:
            ask_liq += price * qty

    return bid_liq, ask_liq


def effective_liquidity_base(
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


def build_deterministic_client_order_id(
    *,
    wave_id: str,
    account_id: str,
    batch_index: int,
    leg: Literal["E", "S", "T"] = "E",
) -> str:
    """Build a 28-char lowercase alphanumeric deterministic clientOrderId safe across CEXs."""
    import hashlib

    payload = f"{wave_id}:{account_id}:{batch_index}:{leg}".encode()
    digest = hashlib.sha256(payload).hexdigest()[:25]
    return f"dtc{digest}"
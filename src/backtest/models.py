from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.execution.multi_account_allocator import StrategySleeve
from src.fees.fee_registry import ExecutionRole, VenueFeeProfile
from src.models.schemas import Candle, OrderSide, OrderbookSnapshot


def _ensure_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be a timezone-aware UTC datetime, got {value!r}.")
    return value.astimezone(UTC)


class SimulatedExecutionOutcome(str, Enum):
    """Terminal outcome of a simulated trade lifecycle."""

    CLOSED_TP_FULL = "CLOSED_TP_FULL"
    CLOSED_TP_PARTIAL = "CLOSED_TP_PARTIAL"
    CLOSED_SL = "CLOSED_SL"
    CLOSED_MOMENTUM_DECAY = "CLOSED_MOMENTUM_DECAY"
    CLOSED_TIME_STOP = "CLOSED_TIME_STOP"
    CLOSED_FUNDING_BLEED = "CLOSED_FUNDING_BLEED"
    FORCE_CLOSED_END_OF_DATA = "FORCE_CLOSED_END_OF_DATA"
    LIQUIDATED = "LIQUIDATED"


class FootprintBarStats(BaseModel):
    """Microstructure order-flow features embedded into an Enriched BacktestBar."""

    model_config = ConfigDict(frozen=True)

    delta_norm: Decimal = Field(..., ge=Decimal("-1"), le=Decimal(1))
    cvd_divergence: bool = False
    relative_poc: Decimal = Field(..., ge=Decimal(0), le=Decimal(1))
    vah_price: Decimal = Field(..., gt=Decimal(0))
    val_price: Decimal = Field(..., gt=Decimal(0))
    stacked_imbalance_buy_count: int = Field(default=0, ge=0)
    stacked_imbalance_sell_count: int = Field(default=0, ge=0)
    absorption_detected: bool = False


class BacktestBar(BaseModel):
    """Unified multivariate information bar containing prices, derivatives state, and L2."""

    model_config = ConfigDict(frozen=True)

    candle: Candle
    mark_price: Decimal = Field(..., gt=Decimal(0))
    index_price: Decimal | None = Field(default=None, gt=Decimal(0))
    funding_rate: Decimal = Field(default=Decimal(0))
    funding_interval_hours: int = Field(default=8, ge=1, le=24)
    open_interest_usdt: Decimal | None = Field(default=None, ge=Decimal(0))
    orderbook: OrderbookSnapshot | None = None
    footprint: FootprintBarStats | None = None
    macro_event_active: bool = False

    @property
    def timestamp(self) -> datetime:
        return self.candle.timestamp

    @property
    def symbol(self) -> str:
        return self.candle.symbol

    @model_validator(mode="after")
    def _validate_consistency(self) -> "BacktestBar":
        if self.orderbook is not None and self.orderbook.symbol != self.candle.symbol:
            raise ValueError(
                f"Orderbook symbol '{self.orderbook.symbol}' != candle '{self.candle.symbol}'."
            )
        if 24 % self.funding_interval_hours != 0:
            raise ValueError(
                f"funding_interval_hours ({self.funding_interval_hours}) must divide 24."
            )
        return self


class BacktestConfig(BaseModel):
    """Execution parameters, fees, and assumptions for backtest simulation."""

    model_config = ConfigDict(frozen=True)

    initial_equity_usdt: Decimal = Field(default=Decimal(10000), gt=Decimal(0))
    fee_profile: VenueFeeProfile
    entry_role: ExecutionRole = Field(default=ExecutionRole.MAKER)
    exit_role: ExecutionRole = Field(default=ExecutionRole.MAKER)
    touch_through_ticks: int = Field(default=1, ge=0)
    simulated_slippage_bps: Decimal = Field(default=Decimal(2), ge=Decimal(0))
    maintenance_margin_pct: Decimal = Field(default=Decimal("0.005"), gt=Decimal(0))
    record_bar_equity: bool = Field(default=False)


class SimulatedTradeRecord(BaseModel):
    """Audit record of a completed simulated position."""

    model_config = ConfigDict(frozen=True)

    trade_id: UUID = Field(default_factory=uuid4)
    symbol: str
    side: OrderSide
    sleeve: StrategySleeve
    entry_timestamp: datetime
    exit_timestamp: datetime
    entry_price: Decimal = Field(..., gt=Decimal(0))
    exit_price: Decimal = Field(..., gt=Decimal(0))
    quantity: Decimal = Field(..., gt=Decimal(0))
    outcome: SimulatedExecutionOutcome
    gross_pnl_usdt: Decimal
    total_fee_usdt: Decimal = Field(..., ge=Decimal(0))
    total_funding_usdt: Decimal
    net_pnl_usdt: Decimal
    realized_r: Decimal
    bars_held: int = Field(..., ge=0)
    max_favorable_r: Decimal = Field(default=Decimal(0))
    max_adverse_r: Decimal = Field(default=Decimal(0))


class BacktestMetrics(BaseModel):
    """Institutional-grade performance diagnostics for a backtest simulation."""

    model_config = ConfigDict(frozen=True)

    initial_equity_usdt: Decimal
    final_equity_usdt: Decimal
    net_profit_usdt: Decimal
    net_return_pct: Decimal
    total_trades: int
    winning_trades: int
    losing_trades: int
    win_rate_pct: Decimal
    profit_factor: Decimal | None = None
    annualized_sharpe: Decimal | None = None
    annualized_sortino: Decimal | None = None
    calmar_ratio: Decimal | None = None
    max_drawdown_pct: Decimal
    max_drawdown_usdt: Decimal
    total_fees_paid_usdt: Decimal
    total_funding_paid_usdt: Decimal
    average_trade_r: Decimal
    exposure_pct: Decimal = Field(default=Decimal(0), ge=Decimal(0), le=Decimal(100))


class CostStressTierResult(BaseModel):
    """Performance metrics under a specific fee/slippage stress scenario."""

    model_config = ConfigDict(frozen=True)

    tier_name: str
    round_trip_fee_bps: Decimal
    slippage_bps: Decimal
    net_profit_usdt: Decimal
    annualized_sharpe: Decimal | None
    max_drawdown_pct: Decimal
    profitable: bool


class WFOSlice(BaseModel):
    """Single fold boundary definition for Expanding Walk-Forward Optimization."""

    model_config = ConfigDict(frozen=True)

    slice_index: int = Field(..., ge=0)
    train_start: datetime
    train_end: datetime
    purge_gap_end: datetime
    test_end: datetime

    @field_validator("train_start", "train_end", "purge_gap_end", "test_end")
    @classmethod
    def _validate_utc(cls, value: datetime) -> datetime:
        return _ensure_utc(value, "slice_boundary")

    @model_validator(mode="after")
    def _validate_order(self) -> "WFOSlice":
        if not (self.train_start < self.train_end <= self.purge_gap_end < self.test_end):
            raise ValueError(
                f"Invalid slice ordering: train_start ({self.train_start}) < "
                f"train_end ({self.train_end}) <= purge_gap_end ({self.purge_gap_end}) < "
                f"test_end ({self.test_end})."
            )
        return self


class WFOSliceResult(BaseModel):
    """Performance evaluation of a single walk-forward fold."""

    model_config = ConfigDict(frozen=True)

    slice_index: int
    train_metrics: BacktestMetrics
    test_metrics: BacktestMetrics
    best_parameters: dict[str, object]
    walk_forward_efficiency: Decimal | None = None


class WFOResult(BaseModel):
    """Final output emitted by the Expanding Walk-Forward Evaluator."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    total_slices: int
    slices: tuple[WFOSliceResult, ...]
    aggregated_oos_metrics: BacktestMetrics
    mean_wfe: Decimal | None = None
    deflated_sharpe_ratio: Decimal | None = None
    cost_stress_ladder: tuple[CostStressTierResult, ...] = ()
    is_overfit: bool = False
    verdict_notes: str = ""


class SimulatedPosition(BaseModel):
    """Internal matching engine state for tracking an open leveraged position."""

    model_config = ConfigDict(frozen=True)

    position_id: UUID = Field(default_factory=uuid4)
    symbol: str
    side: OrderSide
    sleeve: StrategySleeve
    entry_timestamp: datetime
    entry_price: Decimal = Field(..., gt=Decimal(0))
    initial_quantity: Decimal = Field(..., gt=Decimal(0))
    remaining_quantity: Decimal = Field(..., gt=Decimal(0))
    initial_stop_loss: Decimal = Field(..., gt=Decimal(0))
    current_stop_loss: Decimal = Field(..., gt=Decimal(0))
    take_profit_price: Decimal | None = Field(default=None, gt=Decimal(0))
    best_favorable_price: Decimal = Field(..., gt=Decimal(0))
    worst_adverse_price: Decimal = Field(..., gt=Decimal(0))
    cumulative_funding_usdt: Decimal = Field(default=Decimal(0))
    cumulative_fees_usdt: Decimal = Field(default=Decimal(0))
    bars_held: int = Field(default=0, ge=0)
    partial_tp_taken: bool = False
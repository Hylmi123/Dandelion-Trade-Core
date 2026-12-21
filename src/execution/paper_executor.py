from __future__ import annotations

import math
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.models.schemas import (
    Candle,
    OrderSide,
    OrderStatus,
    PaperOrder,
    PositionSizingResult,
    SignalDecision,
)

_BPS_DIVISOR: float = 10_000.0


def _is_positive_finite(value: float) -> bool:
    return math.isfinite(value) and value > 0.0


def _is_non_negative_finite(value: float) -> bool:
    return math.isfinite(value) and value >= 0.0


class PaperExecutionConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    initial_balance_usdt: float = Field(default=10000.0)
    taker_fee_rate: float = Field(default=0.0005)
    maker_fee_rate: float = Field(default=0.0002)
    slippage_bps: float = Field(default=2.0)
    stop_loss_slippage_bps: float | None = Field(default=None)
    apply_slippage_to_maker_tp: bool = Field(default=True)
    allow_multiple_open_per_symbol: bool = Field(default=False)

    @model_validator(mode="after")
    def _validate_config(self) -> PaperExecutionConfig:
        if not _is_positive_finite(self.initial_balance_usdt):
            raise ValueError(
                f"initial_balance_usdt must be finite and > 0.0, got {self.initial_balance_usdt!r}."
            )
        if not _is_non_negative_finite(self.taker_fee_rate):
            raise ValueError(
                f"taker_fee_rate must be finite and >= 0.0, got {self.taker_fee_rate!r}."
            )
        if not _is_non_negative_finite(self.maker_fee_rate):
            raise ValueError(
                f"maker_fee_rate must be finite and >= 0.0, got {self.maker_fee_rate!r}."
            )
        if not _is_non_negative_finite(self.slippage_bps):
            raise ValueError(
                f"slippage_bps must be finite and >= 0.0, got {self.slippage_bps!r}."
            )
        if self.stop_loss_slippage_bps is not None and not _is_non_negative_finite(
            self.stop_loss_slippage_bps
        ):
            raise ValueError(
                "stop_loss_slippage_bps must be finite and >= 0.0 when specified, "
                f"got {self.stop_loss_slippage_bps!r}."
            )
        return self


class PaperPerformanceSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    initial_balance_usdt: float
    current_balance_usdt: float
    peak_balance_usdt: float
    max_drawdown_pct: float
    total_trades: int
    winning_trades: int
    losing_trades: int
    win_rate_pct: float
    total_realized_pnl_usdt: float
    total_fees_paid_usdt: float


class PaperTradingExecutor:
    def __init__(self, config: PaperExecutionConfig | None = None) -> None:
        self.config: PaperExecutionConfig = config or PaperExecutionConfig()
        self._seen_decision_ids: set[UUID] = set()
        self._orders: list[PaperOrder] = []
        self._current_balance_usdt: float = float(self.config.initial_balance_usdt)
        self._peak_balance_usdt: float = float(self.config.initial_balance_usdt)
        self._max_drawdown_pct: float = 0.0
        self._total_realized_pnl_usdt: float = 0.0
        self._total_fees_paid_usdt: float = 0.0
        self._winning_trades: int = 0
        self._losing_trades: int = 0

    def submit_order(
        self,
        decision: SignalDecision,
        sizing: PositionSizingResult,
    ) -> PaperOrder:
        if decision.decision_id in self._seen_decision_ids:
            raise ValueError(
                f"Duplicate decision_id '{decision.decision_id}' has already been processed."
            )

        if (
            not sizing.approved
            or not _is_positive_finite(sizing.approved_quantity)
            or not _is_positive_finite(sizing.approved_notional_usdt)
        ):
            raise ValueError(
                f"Cannot submit unapproved or zero-sized position: approved={sizing.approved}, "
                f"approved_quantity={sizing.approved_quantity}, "
                f"approved_notional_usdt={sizing.approved_notional_usdt}."
            )

        if not _is_positive_finite(sizing.entry_price):
            raise ValueError(
                f"Invalid entry_price ({sizing.entry_price!r}); must be finite and > 0.0."
            )

        if not (
            _is_positive_finite(sizing.stop_loss_price)
            and _is_positive_finite(sizing.take_profit_price)
        ):
            raise ValueError(
                f"Invalid stop_loss_price ({sizing.stop_loss_price!r}) or "
                f"take_profit_price ({sizing.take_profit_price!r})."
            )

        if not self.config.allow_multiple_open_per_symbol and any(
            o.symbol == decision.symbol and o.status == OrderStatus.OPEN for o in self._orders
        ):
            raise ValueError(
                f"An OPEN order already exists for symbol '{decision.symbol}' and "
                "allow_multiple_open_per_symbol is False."
            )

        slip_factor = self.config.slippage_bps / _BPS_DIVISOR

        if sizing.side == OrderSide.LONG:
            exec_entry_price = sizing.entry_price * (1.0 + slip_factor)
            if not (sizing.stop_loss_price < exec_entry_price < sizing.take_profit_price):
                raise ValueError(
                    f"Invalid LONG execution entry price ({exec_entry_price}): must satisfy "
                    f"stop_loss_price ({sizing.stop_loss_price}) < entry < "
                    f"take_profit_price ({sizing.take_profit_price})."
                )
        else:
            exec_entry_price = sizing.entry_price * (1.0 - slip_factor)
            if not (sizing.take_profit_price < exec_entry_price < sizing.stop_loss_price):
                raise ValueError(
                    f"Invalid SHORT execution entry price ({exec_entry_price}): must satisfy "
                    f"take_profit_price ({sizing.take_profit_price}) < entry < "
                    f"stop_loss_price ({sizing.stop_loss_price})."
                )

        if not _is_positive_finite(exec_entry_price):
            raise ValueError(
                f"Computed exec_entry_price ({exec_entry_price!r}) is not positive finite."
            )

        exec_notional = exec_entry_price * sizing.approved_quantity
        entry_fee_usdt = exec_notional * self.config.taker_fee_rate

        self._seen_decision_ids.add(decision.decision_id)
        self._total_fees_paid_usdt += entry_fee_usdt

        order = PaperOrder(
            decision_id=decision.decision_id,
            symbol=decision.symbol,
            side=sizing.side,
            status=OrderStatus.OPEN,
            entry_timestamp=decision.timestamp,
            entry_price=exec_entry_price,
            stop_loss_price=sizing.stop_loss_price,
            take_profit_price=sizing.take_profit_price,
            quantity=sizing.approved_quantity,
            notional_usdt=exec_notional,
            entry_fee_usdt=entry_fee_usdt,
            exit_timestamp=None,
            exit_price=None,
            exit_fee_usdt=0.0,
            realized_pnl_usdt=0.0,
        )
        self._orders.append(order)
        return order

    def on_candle(self, candle: Candle) -> list[PaperOrder]:
        if not (
            math.isfinite(candle.open)
            and math.isfinite(candle.high)
            and math.isfinite(candle.low)
            and math.isfinite(candle.close)
            and candle.low <= candle.high
        ):
            raise ValueError(
                f"Invalid candle OHLC range for '{candle.symbol}' at {candle.timestamp}: "
                f"low={candle.low}, high={candle.high}."
            )

        sl_slip_bps = (
            self.config.slippage_bps
            if self.config.stop_loss_slippage_bps is None
            else self.config.stop_loss_slippage_bps
        )
        sl_slip_factor = sl_slip_bps / _BPS_DIVISOR
        tp_slip_factor = (
            self.config.slippage_bps / _BPS_DIVISOR
            if self.config.apply_slippage_to_maker_tp
            else 0.0
        )
        closed_orders: list[PaperOrder] = []

        for idx, order in enumerate(self._orders):
            if order.status != OrderStatus.OPEN or order.symbol != candle.symbol:
                continue
            if candle.timestamp < order.entry_timestamp:
                continue

            exit_status: OrderStatus | None = None
            raw_exit: float | None = None

            if order.side == OrderSide.LONG:
                if candle.low <= order.stop_loss_price:
                    exit_status = OrderStatus.CLOSED_SL
                    raw_exit = order.stop_loss_price
                elif candle.high >= order.take_profit_price:
                    exit_status = OrderStatus.CLOSED_TP
                    raw_exit = order.take_profit_price
            else:
                if candle.high >= order.stop_loss_price:
                    exit_status = OrderStatus.CLOSED_SL
                    raw_exit = order.stop_loss_price
                elif candle.low <= order.take_profit_price:
                    exit_status = OrderStatus.CLOSED_TP
                    raw_exit = order.take_profit_price

            if exit_status is None or raw_exit is None:
                continue

            exit_slip_factor = (
                sl_slip_factor if exit_status == OrderStatus.CLOSED_SL else tp_slip_factor
            )

            if order.side == OrderSide.LONG:
                exec_exit_price = raw_exit * (1.0 - exit_slip_factor)
                if not math.isfinite(exec_exit_price) or exec_exit_price <= 0.0:
                    raise ValueError(f"Invalid LONG exec_exit_price ({exec_exit_price!r}).")
                gross_pnl_usdt = (exec_exit_price - order.entry_price) * order.quantity
            else:
                exec_exit_price = raw_exit * (1.0 + exit_slip_factor)
                if not math.isfinite(exec_exit_price) or exec_exit_price <= 0.0:
                    raise ValueError(f"Invalid SHORT exec_exit_price ({exec_exit_price!r}).")
                gross_pnl_usdt = (order.entry_price - exec_exit_price) * order.quantity

            exit_fee_rate = (
                self.config.taker_fee_rate
                if exit_status == OrderStatus.CLOSED_SL
                else self.config.maker_fee_rate
            )
            exit_notional = exec_exit_price * order.quantity
            exit_fee_usdt = exit_notional * exit_fee_rate
            realized_pnl_usdt = gross_pnl_usdt - order.entry_fee_usdt - exit_fee_usdt

            closed_order = order.model_copy(
                update={
                    "status": exit_status,
                    "exit_timestamp": candle.timestamp,
                    "exit_price": exec_exit_price,
                    "exit_fee_usdt": exit_fee_usdt,
                    "realized_pnl_usdt": realized_pnl_usdt,
                }
            )
            self._orders[idx] = closed_order
            closed_orders.append(closed_order)

            self._total_fees_paid_usdt += exit_fee_usdt
            self._total_realized_pnl_usdt += realized_pnl_usdt
            self._current_balance_usdt += realized_pnl_usdt

            if realized_pnl_usdt > 0.0:
                self._winning_trades += 1
            elif realized_pnl_usdt < 0.0:
                self._losing_trades += 1

            self._peak_balance_usdt = max(self._peak_balance_usdt, self._current_balance_usdt)

            if self._peak_balance_usdt > 0.0:
                drawdown_pct = (
                    (self._peak_balance_usdt - self._current_balance_usdt)
                    / self._peak_balance_usdt
                ) * 100.0
                clamped_dd = min(100.0, max(0.0, drawdown_pct))
                self._max_drawdown_pct = max(self._max_drawdown_pct, clamped_dd)

        return closed_orders

    def get_open_orders(self, symbol: str | None = None) -> list[PaperOrder]:
        return [
            order
            for order in self._orders
            if order.status == OrderStatus.OPEN and (symbol is None or order.symbol == symbol)
        ]

    def get_closed_orders(self) -> list[PaperOrder]:
        return [
            order
            for order in self._orders
            if order.status in (OrderStatus.CLOSED_TP, OrderStatus.CLOSED_SL)
        ]

    def get_performance_summary(self) -> PaperPerformanceSummary:
        closed = self.get_closed_orders()
        total_trades = len(closed)
        win_rate_pct = (
            min(100.0, max(0.0, (self._winning_trades / total_trades) * 100.0))
            if total_trades > 0
            else 0.0
        )

        return PaperPerformanceSummary(
            initial_balance_usdt=float(self.config.initial_balance_usdt),
            current_balance_usdt=float(self._current_balance_usdt),
            peak_balance_usdt=float(self._peak_balance_usdt),
            max_drawdown_pct=float(self._max_drawdown_pct),
            total_trades=total_trades,
            winning_trades=self._winning_trades,
            losing_trades=self._losing_trades,
            win_rate_pct=win_rate_pct,
            total_realized_pnl_usdt=float(self._total_realized_pnl_usdt),
            total_fees_paid_usdt=float(self._total_fees_paid_usdt),
        )
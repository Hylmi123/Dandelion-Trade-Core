from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

from src.adapters.ccxt_futures import InstrumentMetadata
from src.backtest.models import (
    BacktestBar,
    BacktestConfig,
    SimulatedExecutionOutcome,
    SimulatedPosition,
    SimulatedTradeRecord,
)
from src.execution.exit_manager import (
    AdaptiveExitManager,
    ExitAction,
    ExitMarketInputs,
    ManagedPosition,
)
from src.execution.multi_account_allocator import StrategySleeve
from src.fees.fee_registry import ExecutionRole
from src.models.schemas import OrderSide

_BPS_DIVISOR = Decimal(10_000)


class PendingLimitOrder(BaseModel):
    """Resting post-only maker entry order waiting for touch-through fill or TTL expiry."""

    model_config = ConfigDict(frozen=True)

    order_id: UUID = Field(default_factory=uuid4)
    symbol: str
    side: OrderSide
    sleeve: StrategySleeve
    limit_price: Decimal = Field(..., gt=Decimal(0))
    quantity: Decimal = Field(..., gt=Decimal(0))
    stop_loss_price: Decimal = Field(..., gt=Decimal(0))
    take_profit_price: Decimal | None = Field(default=None, gt=Decimal(0))
    submitted_at: datetime
    ttl_bars: int = Field(default=2, ge=1)
    bars_waited: int = Field(default=0, ge=0)


class EquitySnapshot(BaseModel):
    """Mark-to-market equity point recorded per bar when enabled."""

    model_config = ConfigDict(frozen=True)

    timestamp: datetime
    equity_usdt: Decimal
    unrealized_pnl_usdt: Decimal
    has_open_position: bool


def _last_funding_boundary(ts: datetime, interval_hours: int) -> datetime:
    utc_ts = ts.astimezone(UTC)
    boundary_hour = (utc_ts.hour // interval_hours) * interval_hours
    return utc_ts.replace(hour=boundary_hour, minute=0, second=0, microsecond=0)


def _crossed_funding_boundary(
    prev_ts: datetime | None,
    curr_ts: datetime,
    interval_hours: int,
) -> datetime | None:
    utc_curr = curr_ts.astimezone(UTC)
    curr_boundary = _last_funding_boundary(utc_curr, interval_hours)
    if utc_curr == curr_boundary:
        return curr_boundary
    if prev_ts is not None:
        prev_boundary = _last_funding_boundary(prev_ts.astimezone(UTC), interval_hours)
        if curr_boundary > prev_boundary:
            return curr_boundary
    return None


def _compute_unrealized_pnl(pos: SimulatedPosition, mark_price: Decimal) -> Decimal:
    diff = mark_price - pos.entry_price if pos.side == OrderSide.LONG else pos.entry_price - mark_price
    return diff * pos.remaining_quantity


def _compute_r_multiple(pos: SimulatedPosition, price: Decimal) -> Decimal:
    risk_unit = abs(pos.entry_price - pos.initial_stop_loss)
    if risk_unit <= Decimal(0):
        return Decimal(0)
    diff = price - pos.entry_price if pos.side == OrderSide.LONG else pos.entry_price - price
    return diff / risk_unit


def _map_exit_outcome(action: ExitAction) -> SimulatedExecutionOutcome:
    if action == ExitAction.PARTIAL_CLOSE:
        return SimulatedExecutionOutcome.CLOSED_TP_PARTIAL
    if action == ExitAction.FULL_CLOSE_SL:
        return SimulatedExecutionOutcome.CLOSED_SL
    if action == ExitAction.FULL_CLOSE_MOMENTUM_DECAY:
        return SimulatedExecutionOutcome.CLOSED_MOMENTUM_DECAY
    if action == ExitAction.FULL_CLOSE_TIME_STOP:
        return SimulatedExecutionOutcome.CLOSED_TIME_STOP
    return SimulatedExecutionOutcome.CLOSED_FUNDING_BLEED


class SimulatedPerpExchange:
    """Deterministic perpetual futures matching engine with mark-price SL and funding."""

    def __init__(self, config: BacktestConfig) -> None:
        self._config: BacktestConfig = config
        self._cash_equity: Decimal = config.initial_equity_usdt
        self._position: SimulatedPosition | None = None
        self._pending_order: PendingLimitOrder | None = None
        self._trades: list[SimulatedTradeRecord] = []
        self._equity_curve: list[EquitySnapshot] = []
        self._total_fees_paid: Decimal = Decimal(0)
        self._total_funding_paid: Decimal = Decimal(0)
        self._bars_processed: int = 0
        self._bars_in_position: int = 0
        self._prev_bar_ts: dict[str, datetime] = {}
        self._last_funding_ts: dict[str, datetime] = {}

    @property
    def cash_equity(self) -> Decimal:
        return self._cash_equity

    @property
    def position(self) -> SimulatedPosition | None:
        return self._position

    @property
    def pending_order(self) -> PendingLimitOrder | None:
        return self._pending_order

    @property
    def trades(self) -> tuple[SimulatedTradeRecord, ...]:
        return tuple(self._trades)

    @property
    def equity_curve(self) -> tuple[EquitySnapshot, ...]:
        return tuple(self._equity_curve)

    @property
    def total_fees_paid(self) -> Decimal:
        return self._total_fees_paid

    @property
    def total_funding_paid(self) -> Decimal:
        return self._total_funding_paid

    @property
    def bars_processed(self) -> int:
        return self._bars_processed

    @property
    def bars_in_position(self) -> int:
        return self._bars_in_position

    def _slip_price(self, raw_price: Decimal, side: OrderSide, *, closing: bool) -> Decimal:
        slip = self._config.simulated_slippage_bps / _BPS_DIVISOR
        buying = (side == OrderSide.LONG and not closing) or (
            side == OrderSide.SHORT and closing
        )
        factor = Decimal(1) + slip if buying else Decimal(1) - slip
        return raw_price * factor

    def _fee_amount(self, notional: Decimal, role: ExecutionRole) -> Decimal:
        rate = self._config.fee_profile.effective_fee_rate(role, is_api_order=True)
        return notional * rate

    def _open_position_internal(
        self,
        *,
        symbol: str,
        side: OrderSide,
        sleeve: StrategySleeve,
        entry_ts: datetime,
        fill_price: Decimal,
        qty: Decimal,
        stop_loss_price: Decimal,
        take_profit_price: Decimal | None,
        role: ExecutionRole,
    ) -> SimulatedPosition:
        if side == OrderSide.LONG and stop_loss_price >= fill_price:
            raise ValueError("LONG stop_loss_price must be < fill_price.")
        if side == OrderSide.SHORT and stop_loss_price <= fill_price:
            raise ValueError("SHORT stop_loss_price must be > fill_price.")

        fee = self._fee_amount(fill_price * qty, role)
        self._cash_equity -= fee
        self._total_fees_paid += fee
        pos = SimulatedPosition(
            symbol=symbol,
            side=side,
            sleeve=sleeve,
            entry_timestamp=entry_ts,
            entry_price=fill_price,
            initial_quantity=qty,
            remaining_quantity=qty,
            initial_stop_loss=stop_loss_price,
            current_stop_loss=stop_loss_price,
            take_profit_price=take_profit_price,
            best_favorable_price=fill_price,
            worst_adverse_price=fill_price,
            cumulative_fees_usdt=fee,
        )
        self._position = pos
        return pos

    def submit_entry_order(
        self,
        *,
        bar: BacktestBar,
        metadata: InstrumentMetadata,
        side: OrderSide,
        sleeve: StrategySleeve,
        quantity: Decimal,
        stop_loss_price: Decimal,
        take_profit_price: Decimal | None = None,
        limit_price: Decimal | None = None,
        ttl_bars: int = 2,
    ) -> SimulatedPosition | PendingLimitOrder | None:
        """Open immediately (taker) or queue a post-only maker entry order."""
        if self._position is not None or self._pending_order is not None:
            return None

        qty = metadata.round_quantity_floor(quantity)
        if qty <= Decimal(0):
            return None

        if self._config.entry_role == ExecutionRole.TAKER:
            raw_entry = bar.mark_price
            if bar.orderbook is not None:
                best = bar.orderbook.asks[0].price if side == OrderSide.LONG else bar.orderbook.bids[0].price
                raw_entry = Decimal(str(best))
            fill_price = self._slip_price(raw_entry, side, closing=False)
            return self._open_position_internal(
                symbol=bar.symbol,
                side=side,
                sleeve=sleeve,
                entry_ts=bar.timestamp,
                fill_price=fill_price,
                qty=qty,
                stop_loss_price=stop_loss_price,
                take_profit_price=take_profit_price,
                role=ExecutionRole.TAKER,
            )

        # Post-only maker entry: reject if limit crosses the spread
        raw_limit = limit_price if limit_price is not None else bar.mark_price
        rounded_limit = metadata.round_price_to_tick(
            raw_limit,
            rounding="down" if side == OrderSide.LONG else "up",
        )
        if bar.orderbook is not None:
            if side == OrderSide.LONG and rounded_limit >= Decimal(str(bar.orderbook.asks[0].price)):
                return None
            if side == OrderSide.SHORT and rounded_limit <= Decimal(str(bar.orderbook.bids[0].price)):
                return None

        pending = PendingLimitOrder(
            symbol=bar.symbol,
            side=side,
            sleeve=sleeve,
            limit_price=rounded_limit,
            quantity=qty,
            stop_loss_price=stop_loss_price,
            take_profit_price=take_profit_price,
            submitted_at=bar.timestamp,
            ttl_bars=ttl_bars,
        )
        self._pending_order = pending
        return pending

    def _apply_funding(self, bar: BacktestBar) -> Decimal:
        prev_ts = self._prev_bar_ts.get(bar.symbol)
        boundary = _crossed_funding_boundary(prev_ts, bar.timestamp, bar.funding_interval_hours)
        if boundary is None or self._position is None or bar.funding_rate == Decimal(0):
            return Decimal(0)
        if self._last_funding_ts.get(bar.symbol) == boundary:
            return Decimal(0)

        self._last_funding_ts[bar.symbol] = boundary
        notional = self._position.remaining_quantity * bar.mark_price
        direction_sign = Decimal(1) if self._position.side == OrderSide.LONG else Decimal(-1)
        funding_cost = notional * bar.funding_rate * direction_sign
        self._cash_equity -= funding_cost
        self._total_funding_paid += funding_cost
        self._position = self._position.model_copy(
            update={"cumulative_funding_usdt": self._position.cumulative_funding_usdt + funding_cost}
        )
        return funding_cost

    def _close_slice(
        self,
        *,
        pos: SimulatedPosition,
        exit_ts: datetime,
        raw_exit_price: Decimal,
        close_qty: Decimal,
        outcome: SimulatedExecutionOutcome,
        role: ExecutionRole,
        apply_slippage: bool,
        override_fee_rate: Decimal | None = None,
    ) -> SimulatedTradeRecord:
        exec_exit = (
            self._slip_price(raw_exit_price, pos.side, closing=True)
            if apply_slippage
            else raw_exit_price
        )
        diff = exec_exit - pos.entry_price if pos.side == OrderSide.LONG else pos.entry_price - exec_exit
        gross_pnl = diff * close_qty

        exit_notional = exec_exit * close_qty
        exit_fee = (
            exit_notional * override_fee_rate
            if override_fee_rate is not None
            else self._fee_amount(exit_notional, role)
        )
        share = close_qty / pos.remaining_quantity
        allocated_entry_fee = pos.cumulative_fees_usdt * share
        allocated_funding = pos.cumulative_funding_usdt * share
        net_pnl = gross_pnl - allocated_entry_fee - exit_fee - allocated_funding

        self._cash_equity += gross_pnl - exit_fee
        self._total_fees_paid += exit_fee

        record = SimulatedTradeRecord(
            symbol=pos.symbol,
            side=pos.side,
            sleeve=pos.sleeve,
            entry_timestamp=pos.entry_timestamp,
            exit_timestamp=exit_ts,
            entry_price=pos.entry_price,
            exit_price=exec_exit,
            quantity=close_qty,
            outcome=outcome,
            gross_pnl_usdt=gross_pnl,
            total_fee_usdt=allocated_entry_fee + exit_fee,
            total_funding_usdt=allocated_funding,
            net_pnl_usdt=net_pnl,
            realized_r=_compute_r_multiple(pos, exec_exit),
            bars_held=pos.bars_held,
            max_favorable_r=_compute_r_multiple(pos, pos.best_favorable_price),
            max_adverse_r=_compute_r_multiple(pos, pos.worst_adverse_price),
        )
        self._trades.append(record)

        remaining = pos.remaining_quantity - close_qty
        if remaining <= Decimal(0):
            self._position = None
        else:
            self._position = pos.model_copy(
                update={
                    "remaining_quantity": remaining,
                    "cumulative_fees_usdt": pos.cumulative_fees_usdt - allocated_entry_fee,
                    "cumulative_funding_usdt": pos.cumulative_funding_usdt - allocated_funding,
                }
            )
        return record

    def _evaluate_pending_limit(
        self,
        bar: BacktestBar,
        metadata: InstrumentMetadata,
    ) -> None:
        pending = self._pending_order
        if pending is None or pending.symbol != bar.symbol:
            return

        buffer_dist = metadata.price_tick * Decimal(self._config.touch_through_ticks)
        low_d = Decimal(str(bar.candle.low))
        high_d = Decimal(str(bar.candle.high))
        filled = (
            low_d <= pending.limit_price - buffer_dist
            if pending.side == OrderSide.LONG
            else high_d >= pending.limit_price + buffer_dist
        )
        if filled:
            self._pending_order = None
            self._open_position_internal(
                symbol=pending.symbol,
                side=pending.side,
                sleeve=pending.sleeve,
                entry_ts=bar.timestamp,
                fill_price=pending.limit_price,
                qty=pending.quantity,
                stop_loss_price=pending.stop_loss_price,
                take_profit_price=pending.take_profit_price,
                role=ExecutionRole.MAKER,
            )
            return

        waited = pending.bars_waited + 1
        if waited >= pending.ttl_bars:
            self._pending_order = None
        else:
            self._pending_order = pending.model_copy(update={"bars_waited": waited})

    def process_bar(
        self,
        bar: BacktestBar,
        metadata: InstrumentMetadata,
        *,
        exit_manager: AdaptiveExitManager | None = None,
        atr: Decimal | None = None,
        ker: Decimal | None = None,
        roc: Decimal | None = None,
        force_tight_trailing: bool = False,
    ) -> list[SimulatedTradeRecord]:
        """Advance matching engine by one Enriched BacktestBar (strictly causal)."""
        self._bars_processed += 1
        closed_here: list[SimulatedTradeRecord] = []

        # 1. Funding settlement accrual
        funding_delta = self._apply_funding(bar)

        # 2. Evaluate resting maker entry order before open position exits
        self._evaluate_pending_limit(bar, metadata)

        # 3. Evaluate open position (liquidation -> AdaptiveExitManager or fixed SL/TP)
        pos = self._position
        if pos is not None and pos.symbol == bar.symbol:
            self._bars_in_position += 1
            high_d = Decimal(str(bar.candle.high))
            low_d = Decimal(str(bar.candle.low))
            best_p = (
                max(pos.best_favorable_price, high_d, bar.mark_price)
                if pos.side == OrderSide.LONG
                else min(pos.best_favorable_price, low_d, bar.mark_price)
            )
            worst_p = (
                min(pos.worst_adverse_price, low_d, bar.mark_price)
                if pos.side == OrderSide.LONG
                else max(pos.worst_adverse_price, high_d, bar.mark_price)
            )
            pos = pos.model_copy(
                update={
                    "best_favorable_price": best_p,
                    "worst_adverse_price": worst_p,
                    "bars_held": pos.bars_held + 1,
                }
            )
            self._position = pos

            # Check liquidation using mark_price
            upnl = _compute_unrealized_pnl(pos, bar.mark_price)
            maint_margin = pos.remaining_quantity * bar.mark_price * self._config.maintenance_margin_pct
            if self._cash_equity + upnl <= maint_margin:
                closed_here.append(
                    self._close_slice(
                        pos=pos,
                        exit_ts=bar.timestamp,
                        raw_exit_price=bar.mark_price,
                        close_qty=pos.remaining_quantity,
                        outcome=SimulatedExecutionOutcome.LIQUIDATED,
                        role=ExecutionRole.TAKER,
                        apply_slippage=False,
                        override_fee_rate=self._config.fee_profile.liquidation_fee_rate,
                    )
                )
            elif exit_manager is not None and atr is not None and atr > Decimal(0):
                fp_exhaustion = bool(
                    bar.footprint is not None
                    and (bar.footprint.cvd_divergence or bar.footprint.absorption_detected)
                )
                managed = ManagedPosition(
                    position_id=str(pos.position_id),
                    account_id="backtest",
                    symbol=pos.symbol,
                    side=pos.side,
                    entry_timestamp=pos.entry_timestamp,
                    entry_price=pos.entry_price,
                    initial_quantity=pos.initial_quantity,
                    remaining_quantity=pos.remaining_quantity,
                    initial_stop_loss_price=pos.initial_stop_loss,
                    current_stop_loss_price=pos.current_stop_loss,
                    best_favorable_price=pos.best_favorable_price,
                    partial_tp_taken=pos.partial_tp_taken,
                    cumulative_funding_paid_usdt=pos.cumulative_funding_usdt - funding_delta,
                    bars_held=max(0, pos.bars_held - 1),
                    round_trip_fee_buffer_pct=self._config.fee_profile.effective_round_trip_fee_rate(
                        entry_role=self._config.entry_role,
                        exit_role=self._config.exit_role,
                        is_api_order=True,
                    ),
                )
                decision = exit_manager.evaluate_exit(
                    managed,
                    ExitMarketInputs(
                        timestamp=bar.timestamp,
                        mark_price=bar.mark_price,
                        bar_high=high_d,
                        bar_low=low_d,
                        atr=atr,
                        ker=ker,
                        roc=roc,
                        footprint_exhaustion=fp_exhaustion,
                        force_tight_trailing=force_tight_trailing or bar.macro_event_active,
                        funding_paid_delta_usdt=funding_delta,
                    ),
                    metadata,
                )
                self._position = pos.model_copy(
                    update={
                        "current_stop_loss": decision.new_stop_loss_price,
                        "partial_tp_taken": decision.position.partial_tp_taken,
                    }
                )
                if decision.action not in (ExitAction.HOLD, ExitAction.UPDATE_STOP):
                    is_sl = decision.action == ExitAction.FULL_CLOSE_SL
                    closed_here.append(
                        self._close_slice(
                            pos=self._position,
                            exit_ts=bar.timestamp,
                            raw_exit_price=bar.mark_price,
                            close_qty=decision.close_quantity,
                            outcome=_map_exit_outcome(decision.action),
                            role=ExecutionRole.TAKER if is_sl else self._config.exit_role,
                            apply_slippage=is_sl,
                        )
                    )
            else:
                sl_hit = (
                    bar.mark_price <= pos.current_stop_loss
                    if pos.side == OrderSide.LONG
                    else bar.mark_price >= pos.current_stop_loss
                )
                if sl_hit:
                    closed_here.append(
                        self._close_slice(
                            pos=pos,
                            exit_ts=bar.timestamp,
                            raw_exit_price=pos.current_stop_loss,
                            close_qty=pos.remaining_quantity,
                            outcome=SimulatedExecutionOutcome.CLOSED_SL,
                            role=ExecutionRole.TAKER,
                            apply_slippage=True,
                        )
                    )
                elif pos.take_profit_price is not None:
                    buffer_dist = metadata.price_tick * Decimal(self._config.touch_through_ticks)
                    tp_hit = (
                        high_d >= pos.take_profit_price + buffer_dist
                        if pos.side == OrderSide.LONG
                        else low_d <= pos.take_profit_price - buffer_dist
                    )
                    if tp_hit:
                        closed_here.append(
                            self._close_slice(
                                pos=pos,
                                exit_ts=bar.timestamp,
                                raw_exit_price=pos.take_profit_price,
                                close_qty=pos.remaining_quantity,
                                outcome=SimulatedExecutionOutcome.CLOSED_TP_FULL,
                                role=ExecutionRole.MAKER,
                                apply_slippage=False,
                            )
                        )

        self._prev_bar_ts[bar.symbol] = bar.timestamp
        if self._config.record_bar_equity:
            upnl_now = (
                Decimal(0)
                if self._position is None
                else _compute_unrealized_pnl(self._position, bar.mark_price)
            )
            self._equity_curve.append(
                EquitySnapshot(
                    timestamp=bar.timestamp,
                    equity_usdt=self._cash_equity + upnl_now,
                    unrealized_pnl_usdt=upnl_now,
                    has_open_position=self._position is not None,
                )
            )
        return closed_here

    def force_close_all(self, bar: BacktestBar) -> list[SimulatedTradeRecord]:
        """Close any remaining open position at end-of-data mark price and clear pending orders."""
        self._pending_order = None
        if self._position is None or self._position.symbol != bar.symbol:
            return []
        return [
            self._close_slice(
                pos=self._position,
                exit_ts=bar.timestamp,
                raw_exit_price=bar.mark_price,
                close_qty=self._position.remaining_quantity,
                outcome=SimulatedExecutionOutcome.FORCE_CLOSED_END_OF_DATA,
                role=ExecutionRole.TAKER,
                apply_slippage=True,
            )
        ]


def next_bar_timestamp(ts: datetime, minutes: int) -> datetime:
    """Helper returning UTC timestamp advanced by minutes."""
    return ts.astimezone(UTC) + timedelta(minutes=minutes)
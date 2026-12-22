from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.adapters.ccxt_futures import InstrumentMetadata
from src.models.schemas import OrderSide


class ExitAction(str, Enum):
    """Deterministic action emitted by AdaptiveExitManager."""

    HOLD = "HOLD"
    UPDATE_STOP = "UPDATE_STOP"
    PARTIAL_CLOSE = "PARTIAL_CLOSE"
    FULL_CLOSE_SL = "FULL_CLOSE_SL"
    FULL_CLOSE_MOMENTUM_DECAY = "FULL_CLOSE_MOMENTUM_DECAY"
    FULL_CLOSE_TIME_STOP = "FULL_CLOSE_TIME_STOP"
    FULL_CLOSE_FUNDING_BLEED = "FULL_CLOSE_FUNDING_BLEED"


def _ensure_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be a timezone-aware UTC datetime, got {value!r}.")
    return value.astimezone(UTC)


class ExitManagerConfig(BaseModel):
    """Parameters governing adaptive momentum, trailing ATR, time-stop, and funding exits."""

    model_config = ConfigDict(frozen=True)

    partial_tp_r: Decimal = Field(default=Decimal("1.5"), gt=Decimal(0))
    partial_tp_fraction: Decimal = Field(default=Decimal("0.4"), gt=Decimal(0), lt=Decimal(1))
    lock_breakeven_on_partial: bool = Field(default=True)
    chandelier_atr_mult: Decimal = Field(default=Decimal("3.0"), gt=Decimal(0))
    climax_extension_r: Decimal = Field(default=Decimal("4.0"), gt=Decimal(0))
    climax_atr_mult: Decimal = Field(default=Decimal("1.5"), gt=Decimal(0))
    enable_trailing_after_r: Decimal = Field(default=Decimal("1.0"), ge=Decimal(0))
    momentum_decay_ker_threshold: Decimal = Field(
        default=Decimal("0.20"),
        ge=Decimal(0),
        le=Decimal(1),
    )
    min_profit_r_for_momentum_exit: Decimal = Field(default=Decimal("0.8"), ge=Decimal(0))
    max_bars_without_progress: int = Field(default=24, ge=1)
    min_progress_r_for_time_stop: Decimal = Field(default=Decimal("0.5"), ge=Decimal(0))
    max_funding_bleed_r: Decimal = Field(default=Decimal("0.35"), gt=Decimal(0))
    funding_bleed_min_profit_r: Decimal = Field(default=Decimal("0.5"), ge=Decimal(0))

    @model_validator(mode="after")
    def _validate_multipliers(self) -> "ExitManagerConfig":
        if self.climax_atr_mult > self.chandelier_atr_mult:
            raise ValueError("climax_atr_mult must be <= chandelier_atr_mult.")
        return self


class ManagedPosition(BaseModel):
    """Immutable state snapshot of an open leveraged perpetual futures position."""

    model_config = ConfigDict(frozen=True)

    position_id: str = Field(..., min_length=2)
    account_id: str = Field(..., min_length=2)
    symbol: str = Field(..., min_length=3)
    side: OrderSide
    entry_timestamp: datetime
    entry_price: Decimal = Field(..., gt=Decimal(0))
    initial_quantity: Decimal = Field(..., gt=Decimal(0))
    remaining_quantity: Decimal = Field(..., gt=Decimal(0))
    initial_stop_loss_price: Decimal = Field(..., gt=Decimal(0))
    current_stop_loss_price: Decimal = Field(..., gt=Decimal(0))
    best_favorable_price: Decimal = Field(..., gt=Decimal(0))
    partial_tp_taken: bool = Field(default=False)
    breakeven_locked: bool = Field(default=False)
    cumulative_funding_paid_usdt: Decimal = Field(default=Decimal(0))
    bars_held: int = Field(default=0, ge=0)
    round_trip_fee_buffer_pct: Decimal = Field(default=Decimal("0.001"), ge=Decimal(0))

    @field_validator("entry_timestamp")
    @classmethod
    def _validate_utc(cls, value: datetime) -> datetime:
        return _ensure_utc(value, "entry_timestamp")

    @model_validator(mode="after")
    def _validate_geometry(self) -> "ManagedPosition":
        if self.remaining_quantity > self.initial_quantity:
            raise ValueError("remaining_quantity cannot exceed initial_quantity.")
        if self.side == OrderSide.LONG and self.initial_stop_loss_price >= self.entry_price:
            raise ValueError("LONG initial_stop_loss_price must be < entry_price.")
        if self.side == OrderSide.SHORT and self.initial_stop_loss_price <= self.entry_price:
            raise ValueError("SHORT initial_stop_loss_price must be > entry_price.")
        return self


class ExitMarketInputs(BaseModel):
    """Current market observation evaluated against a ManagedPosition."""

    model_config = ConfigDict(frozen=True)

    timestamp: datetime
    mark_price: Decimal = Field(..., gt=Decimal(0))
    bar_high: Decimal = Field(..., gt=Decimal(0))
    bar_low: Decimal = Field(..., gt=Decimal(0))
    atr: Decimal = Field(..., gt=Decimal(0))
    ker: Decimal | None = Field(default=None, ge=Decimal(0), le=Decimal(1))
    roc: Decimal | None = None
    footprint_exhaustion: bool = Field(default=False)
    force_tight_trailing: bool = Field(default=False)
    funding_paid_delta_usdt: Decimal = Field(default=Decimal(0))
    increment_bars_held: bool = Field(default=True)

    @field_validator("timestamp")
    @classmethod
    def _validate_utc(cls, value: datetime) -> datetime:
        return _ensure_utc(value, "timestamp")

    @model_validator(mode="after")
    def _validate_range(self) -> "ExitMarketInputs":
        if self.bar_low > self.bar_high:
            raise ValueError("bar_low cannot exceed bar_high.")
        return self


class ExitDecision(BaseModel):
    """Deterministic exit instruction plus updated position state."""

    model_config = ConfigDict(frozen=True)

    position: ManagedPosition
    action: ExitAction
    close_quantity: Decimal = Field(..., ge=Decimal(0))
    new_stop_loss_price: Decimal = Field(..., gt=Decimal(0))
    unrealized_r: Decimal
    funding_bleed_r: Decimal
    reason: str


class AdaptiveExitManager:
    """Pure functional momentum-based adaptive exit engine for perpetual futures."""

    def __init__(self, config: ExitManagerConfig | None = None) -> None:
        self._config: ExitManagerConfig = config or ExitManagerConfig()

    @property
    def config(self) -> ExitManagerConfig:
        return self._config

    def _risk_per_unit(self, pos: ManagedPosition) -> Decimal:
        return abs(pos.entry_price - pos.initial_stop_loss_price)

    def _unrealized_r(self, pos: ManagedPosition, mark_price: Decimal) -> Decimal:
        risk_unit = self._risk_per_unit(pos)
        pnl_per_unit = (
            mark_price - pos.entry_price
            if pos.side == OrderSide.LONG
            else pos.entry_price - mark_price
        )
        return pnl_per_unit / risk_unit

    def _breakeven_price(
        self,
        pos: ManagedPosition,
        metadata: InstrumentMetadata,
    ) -> Decimal:
        buf = pos.round_trip_fee_buffer_pct
        if pos.side == OrderSide.LONG:
            raw = pos.entry_price * (Decimal(1) + buf)
            return metadata.round_price_to_tick(raw, rounding="up")
        raw = pos.entry_price * (Decimal(1) - buf)
        return metadata.round_price_to_tick(raw, rounding="down")

    def _ratchet_stop(
        self,
        pos: ManagedPosition,
        candidate_sl: Decimal,
        metadata: InstrumentMetadata,
    ) -> Decimal:
        if pos.side == OrderSide.LONG:
            rounded = metadata.round_price_to_tick(candidate_sl, rounding="down")
            return max(pos.current_stop_loss_price, rounded)
        rounded = metadata.round_price_to_tick(candidate_sl, rounding="up")
        return min(pos.current_stop_loss_price, rounded)

    def evaluate_exit(
        self,
        position: ManagedPosition,
        market: ExitMarketInputs,
        metadata: InstrumentMetadata,
    ) -> ExitDecision:
        if position.symbol != metadata.symbol:
            raise ValueError(
                f"Symbol mismatch: position='{position.symbol}', metadata='{metadata.symbol}'."
            )

        best_price = (
            max(position.best_favorable_price, market.bar_high, market.mark_price)
            if position.side == OrderSide.LONG
            else min(position.best_favorable_price, market.bar_low, market.mark_price)
        )
        cum_funding = position.cumulative_funding_paid_usdt + market.funding_paid_delta_usdt
        bars_held = position.bars_held + (1 if market.increment_bars_held else 0)

        updated = position.model_copy(
            update={
                "best_favorable_price": best_price,
                "cumulative_funding_paid_usdt": cum_funding,
                "bars_held": bars_held,
            }
        )

        initial_risk_usdt = self._risk_per_unit(position) * position.initial_quantity
        unrealized_r = self._unrealized_r(updated, market.mark_price)
        funding_bleed_r = (
            max(Decimal(0), cum_funding) / initial_risk_usdt
            if initial_risk_usdt > Decimal(0)
            else Decimal(0)
        )

        # 1. Hard catastrophic stop-loss check against mark_price (worst-case priority)
        sl_hit = (
            market.mark_price <= updated.current_stop_loss_price
            if updated.side == OrderSide.LONG
            else market.mark_price >= updated.current_stop_loss_price
        )
        if sl_hit:
            return ExitDecision(
                position=updated,
                action=ExitAction.FULL_CLOSE_SL,
                close_quantity=updated.remaining_quantity,
                new_stop_loss_price=updated.current_stop_loss_price,
                unrealized_r=unrealized_r,
                funding_bleed_r=funding_bleed_r,
                reason=(
                    f"Hard mark-price SL triggered (mark={market.mark_price}, "
                    f"sl={updated.current_stop_loss_price})."
                ),
            )

        # 2. Funding-bleed exit (stops silent carry erosion in crowded perp markets)
        if (
            funding_bleed_r >= self._config.max_funding_bleed_r
            and unrealized_r < self._config.funding_bleed_min_profit_r
        ):
            return ExitDecision(
                position=updated,
                action=ExitAction.FULL_CLOSE_FUNDING_BLEED,
                close_quantity=updated.remaining_quantity,
                new_stop_loss_price=updated.current_stop_loss_price,
                unrealized_r=unrealized_r,
                funding_bleed_r=funding_bleed_r,
                reason=(
                    f"Funding bleed ({funding_bleed_r:.2f}R) exceeded cap "
                    f"({self._config.max_funding_bleed_r:.2f}R) with weak profit "
                    f"({unrealized_r:.2f}R)."
                ),
            )

        # 3. Time-stop exit (frees margin from stagnant trades)
        if (
            bars_held >= self._config.max_bars_without_progress
            and unrealized_r < self._config.min_progress_r_for_time_stop
        ):
            return ExitDecision(
                position=updated,
                action=ExitAction.FULL_CLOSE_TIME_STOP,
                close_quantity=updated.remaining_quantity,
                new_stop_loss_price=updated.current_stop_loss_price,
                unrealized_r=unrealized_r,
                funding_bleed_r=funding_bleed_r,
                reason=(
                    f"Time-stop reached after {bars_held} bars with unrealized "
                    f"{unrealized_r:.2f}R < {self._config.min_progress_r_for_time_stop:.2f}R."
                ),
            )

        # 4. Partial TP scale-out + breakeven lock (fee-adjusted)
        if not updated.partial_tp_taken and unrealized_r >= self._config.partial_tp_r:
            desired_close = updated.remaining_quantity * self._config.partial_tp_fraction
            close_qty = metadata.round_quantity_floor(desired_close)
            rem_after = updated.remaining_quantity - close_qty
            min_amt = metadata.min_amount or metadata.quantity_step

            new_sl = updated.current_stop_loss_price
            breakeven_locked = updated.breakeven_locked
            if self._config.lock_breakeven_on_partial:
                be_price = self._breakeven_price(updated, metadata)
                new_sl = self._ratchet_stop(updated, be_price, metadata)
                breakeven_locked = True

            if close_qty >= min_amt and rem_after >= min_amt:
                partial_pos = updated.model_copy(
                    update={
                        "remaining_quantity": rem_after,
                        "partial_tp_taken": True,
                        "breakeven_locked": breakeven_locked,
                        "current_stop_loss_price": new_sl,
                    }
                )
                return ExitDecision(
                    position=partial_pos,
                    action=ExitAction.PARTIAL_CLOSE,
                    close_quantity=close_qty,
                    new_stop_loss_price=new_sl,
                    unrealized_r=unrealized_r,
                    funding_bleed_r=funding_bleed_r,
                    reason=(
                        f"Partial TP at {unrealized_r:.2f}R: closing {close_qty}, "
                        f"remaining {rem_after}, SL -> {new_sl}."
                    ),
                )

            locked_pos = updated.model_copy(
                update={
                    "partial_tp_taken": True,
                    "breakeven_locked": breakeven_locked,
                    "current_stop_loss_price": new_sl,
                }
            )
            if new_sl != updated.current_stop_loss_price:
                return ExitDecision(
                    position=locked_pos,
                    action=ExitAction.UPDATE_STOP,
                    close_quantity=Decimal(0),
                    new_stop_loss_price=new_sl,
                    unrealized_r=unrealized_r,
                    funding_bleed_r=funding_bleed_r,
                    reason=(
                        f"Partial TP skipped (dust guard); locked fee-buffered breakeven SL "
                        f"at {new_sl}."
                    ),
                )
            updated = locked_pos

        # 5. Momentum decay exit (KER/ROC reversal OR footprint exhaustion with ROC confirmation)
        roc_against = market.roc is not None and (
            (updated.side == OrderSide.LONG and market.roc < Decimal(0))
            or (updated.side == OrderSide.SHORT and market.roc > Decimal(0))
        )
        ker_faded = (
            market.ker is not None
            and market.ker < self._config.momentum_decay_ker_threshold
        )
        decay_triggered = roc_against and (ker_faded or market.footprint_exhaustion)
        if unrealized_r >= self._config.min_profit_r_for_momentum_exit and decay_triggered:
            return ExitDecision(
                position=updated,
                action=ExitAction.FULL_CLOSE_MOMENTUM_DECAY,
                close_quantity=updated.remaining_quantity,
                new_stop_loss_price=updated.current_stop_loss_price,
                unrealized_r=unrealized_r,
                funding_bleed_r=funding_bleed_r,
                reason=(
                    f"Momentum decay exit at {unrealized_r:.2f}R "
                    f"(KER={market.ker}, ROC={market.roc}, "
                    f"footprint_exhaustion={market.footprint_exhaustion})."
                ),
            )

        # 6. Monotonic Chandelier / ATR trailing stop (tightens on climax OR regime/fear warning)
        if unrealized_r >= self._config.enable_trailing_after_r:
            use_tight = (
                market.force_tight_trailing or unrealized_r >= self._config.climax_extension_r
            )
            atr_mult = (
                self._config.climax_atr_mult if use_tight else self._config.chandelier_atr_mult
            )
            raw_trail = (
                best_price - (market.atr * atr_mult)
                if updated.side == OrderSide.LONG
                else best_price + (market.atr * atr_mult)
            )
            if raw_trail > Decimal(0):
                ratcheted_sl = self._ratchet_stop(updated, raw_trail, metadata)
                valid_side = (
                    ratcheted_sl < market.mark_price
                    if updated.side == OrderSide.LONG
                    else ratcheted_sl > market.mark_price
                )
                if valid_side and ratcheted_sl != updated.current_stop_loss_price:
                    trailed = updated.model_copy(update={"current_stop_loss_price": ratcheted_sl})
                    mode_label = "tight/climax" if use_tight else "chandelier"
                    return ExitDecision(
                        position=trailed,
                        action=ExitAction.UPDATE_STOP,
                        close_quantity=Decimal(0),
                        new_stop_loss_price=ratcheted_sl,
                        unrealized_r=unrealized_r,
                        funding_bleed_r=funding_bleed_r,
                        reason=(
                            f"Ratcheted {mode_label} SL ({atr_mult}x ATR) to {ratcheted_sl} "
                            f"at {unrealized_r:.2f}R."
                        ),
                    )

        return ExitDecision(
            position=updated,
            action=ExitAction.HOLD,
            close_quantity=Decimal(0),
            new_stop_loss_price=updated.current_stop_loss_price,
            unrealized_r=unrealized_r,
            funding_bleed_r=funding_bleed_r,
            reason=f"HOLD at {unrealized_r:.2f}R (bars={bars_held}).",
        )
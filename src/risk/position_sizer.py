from __future__ import annotations

import math
from decimal import ROUND_DOWN, Decimal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.models.schemas import (
    IndicatorPayload,
    OrderSide,
    PositionSizingResult,
    SignalAction,
    SignalDecision,
)

_DECIMAL_ZERO = Decimal(0)


def _is_positive_finite(value: float) -> bool:
    return math.isfinite(value) and value > 0.0


def _is_non_negative_finite(value: float) -> bool:
    return math.isfinite(value) and value >= 0.0


class RiskConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    account_equity_usdt: float
    max_risk_per_trade_pct: float = Field(default=0.01)
    atr_sl_multiplier: float = Field(default=2.0)
    atr_tp_multiplier: float = Field(default=3.0)
    max_orderbook_depth_pct: float = Field(default=0.05)
    min_notional_usdt: float = Field(default=10.0)
    max_leverage: float | None = Field(default=None)
    use_conservative_exit_liquidity: bool = Field(default=False)

    @model_validator(mode="after")
    def _validate_risk_parameters(self) -> RiskConfig:
        if not _is_positive_finite(self.account_equity_usdt):
            raise ValueError(
                f"account_equity_usdt must be finite and > 0.0, got {self.account_equity_usdt!r}."
            )

        if not math.isfinite(self.max_risk_per_trade_pct) or not (
            0.0 < self.max_risk_per_trade_pct <= 0.10
        ):
            raise ValueError(
                "max_risk_per_trade_pct must be finite and within (0.0, 0.10], "
                f"got {self.max_risk_per_trade_pct!r}."
            )

        if not _is_positive_finite(self.atr_sl_multiplier):
            raise ValueError(
                f"atr_sl_multiplier must be finite and > 0.0, got {self.atr_sl_multiplier!r}."
            )

        if not _is_positive_finite(self.atr_tp_multiplier):
            raise ValueError(
                f"atr_tp_multiplier must be finite and > 0.0, got {self.atr_tp_multiplier!r}."
            )

        if not math.isfinite(self.max_orderbook_depth_pct) or not (
            0.0 < self.max_orderbook_depth_pct <= 0.05
        ):
            raise ValueError(
                "max_orderbook_depth_pct must be finite and within (0.0, 0.05], "
                f"got {self.max_orderbook_depth_pct!r}."
            )

        if not _is_positive_finite(self.min_notional_usdt):
            raise ValueError(
                f"min_notional_usdt must be finite and > 0.0, got {self.min_notional_usdt!r}."
            )

        if self.max_leverage is not None and not _is_positive_finite(self.max_leverage):
            raise ValueError(
                f"max_leverage must be finite and > 0.0 when specified, got {self.max_leverage!r}."
            )

        return self


class LiquidityAwarePositionSizer:
    def __init__(self, config: RiskConfig) -> None:
        self.config: RiskConfig = config

    @staticmethod
    def _floor_to_step(raw_quantity: float, quantity_step: float) -> float:
        if not math.isfinite(raw_quantity) or raw_quantity <= 0.0:
            return 0.0
        qty_dec = Decimal(str(raw_quantity))
        step_dec = Decimal(str(quantity_step))
        steps = (qty_dec / step_dec).to_integral_value(rounding=ROUND_DOWN)
        floored = steps * step_dec
        return float(floored) if floored > _DECIMAL_ZERO else 0.0

    @staticmethod
    def _build_rejected_result(
        *,
        side: OrderSide,
        entry_price: float,
        stop_loss_price: float,
        take_profit_price: float,
        requested_notional_usdt: float,
        liquidity_cap_usdt: float,
        capped_by_liquidity: bool,
        rejection_reason: str,
    ) -> PositionSizingResult:
        return PositionSizingResult(
            approved=False,
            side=side,
            entry_price=entry_price,
            stop_loss_price=stop_loss_price,
            take_profit_price=take_profit_price,
            requested_notional_usdt=requested_notional_usdt,
            approved_notional_usdt=0.0,
            approved_quantity=0.0,
            liquidity_cap_usdt=liquidity_cap_usdt,
            capped_by_liquidity=capped_by_liquidity,
            rejection_reason=rejection_reason,
        )

    def calculate_position_size(
        self,
        decision: SignalDecision,
        payload: IndicatorPayload,
        quantity_step: float = 0.0001,
    ) -> PositionSizingResult:
        if not _is_positive_finite(quantity_step):
            raise ValueError(f"quantity_step must be finite and > 0.0, got {quantity_step!r}.")

        if decision.symbol != payload.symbol:
            raise ValueError(
                f"Symbol mismatch between SignalDecision ('{decision.symbol}') and "
                f"IndicatorPayload ('{payload.symbol}')."
            )

        safe_entry = float(payload.close_price) if _is_positive_finite(payload.close_price) else 0.0

        if decision.action == SignalAction.HOLD:
            return self._build_rejected_result(
                side=OrderSide.LONG,
                entry_price=safe_entry,
                stop_loss_price=safe_entry,
                take_profit_price=safe_entry,
                requested_notional_usdt=0.0,
                liquidity_cap_usdt=0.0,
                capped_by_liquidity=False,
                rejection_reason=(
                    decision.rejection_reason
                    or "Signal action is HOLD; no position sizing requested."
                ),
            )

        side = OrderSide.LONG if decision.action == SignalAction.BUY else OrderSide.SHORT

        if not _is_positive_finite(payload.close_price):
            return self._build_rejected_result(
                side=side,
                entry_price=0.0,
                stop_loss_price=0.0,
                take_profit_price=0.0,
                requested_notional_usdt=0.0,
                liquidity_cap_usdt=0.0,
                capped_by_liquidity=False,
                rejection_reason=(
                    f"Invalid entry price (close_price={payload.close_price!r}); "
                    "must be finite and > 0.0."
                ),
            )

        entry_price = float(payload.close_price)
        atr = payload.atr_14

        if atr is None or not _is_positive_finite(atr):
            return self._build_rejected_result(
                side=side,
                entry_price=entry_price,
                stop_loss_price=entry_price,
                take_profit_price=entry_price,
                requested_notional_usdt=0.0,
                liquidity_cap_usdt=0.0,
                capped_by_liquidity=False,
                rejection_reason=(
                    f"Invalid or unavailable ATR(14) ({atr!r}); "
                    "cannot compute ATR-based stop loss."
                ),
            )

        sl_distance = float(atr) * self.config.atr_sl_multiplier
        tp_distance = float(atr) * self.config.atr_tp_multiplier

        if not (_is_positive_finite(sl_distance) and _is_positive_finite(tp_distance)):
            return self._build_rejected_result(
                side=side,
                entry_price=entry_price,
                stop_loss_price=entry_price,
                take_profit_price=entry_price,
                requested_notional_usdt=0.0,
                liquidity_cap_usdt=0.0,
                capped_by_liquidity=False,
                rejection_reason="Computed SL/TP ATR distances are non-finite or <= 0.0.",
            )

        if side == OrderSide.LONG:
            stop_loss_price = entry_price - sl_distance
            take_profit_price = entry_price + tp_distance
            if not (
                math.isfinite(stop_loss_price)
                and math.isfinite(take_profit_price)
                and stop_loss_price > 0.0
                and stop_loss_price < entry_price < take_profit_price
            ):
                return self._build_rejected_result(
                    side=side,
                    entry_price=entry_price,
                    stop_loss_price=max(0.0, stop_loss_price)
                    if math.isfinite(stop_loss_price)
                    else 0.0,
                    take_profit_price=take_profit_price
                    if math.isfinite(take_profit_price)
                    else entry_price,
                    requested_notional_usdt=0.0,
                    liquidity_cap_usdt=0.0,
                    capped_by_liquidity=False,
                    rejection_reason=(
                        f"Invalid LONG SL/TP bounds: stop_loss={stop_loss_price}, "
                        f"entry={entry_price}, take_profit={take_profit_price}."
                    ),
                )
        else:
            stop_loss_price = entry_price + sl_distance
            take_profit_price = entry_price - tp_distance
            if not (
                math.isfinite(stop_loss_price)
                and math.isfinite(take_profit_price)
                and take_profit_price > 0.0
                and take_profit_price < entry_price < stop_loss_price
            ):
                return self._build_rejected_result(
                    side=side,
                    entry_price=entry_price,
                    stop_loss_price=stop_loss_price
                    if math.isfinite(stop_loss_price)
                    else entry_price,
                    take_profit_price=max(0.0, take_profit_price)
                    if math.isfinite(take_profit_price)
                    else 0.0,
                    requested_notional_usdt=0.0,
                    liquidity_cap_usdt=0.0,
                    capped_by_liquidity=False,
                    rejection_reason=(
                        f"Invalid SHORT SL/TP bounds: take_profit={take_profit_price}, "
                        f"entry={entry_price}, stop_loss={stop_loss_price}."
                    ),
                )

        risk_amount_usdt = self.config.account_equity_usdt * self.config.max_risk_per_trade_pct
        stop_loss_pct = sl_distance / entry_price
        if not _is_positive_finite(stop_loss_pct):
            return self._build_rejected_result(
                side=side,
                entry_price=entry_price,
                stop_loss_price=stop_loss_price,
                take_profit_price=take_profit_price,
                requested_notional_usdt=0.0,
                liquidity_cap_usdt=0.0,
                capped_by_liquidity=False,
                rejection_reason="Stop loss percentage must be finite and > 0.0.",
            )

        requested_notional_usdt = risk_amount_usdt / stop_loss_pct
        if not _is_positive_finite(requested_notional_usdt):
            return self._build_rejected_result(
                side=side,
                entry_price=entry_price,
                stop_loss_price=stop_loss_price,
                take_profit_price=take_profit_price,
                requested_notional_usdt=0.0,
                liquidity_cap_usdt=0.0,
                capped_by_liquidity=False,
                rejection_reason="Computed requested_notional_usdt is non-finite or <= 0.0.",
            )

        if self.config.max_leverage is not None:
            leverage_cap_usdt = self.config.account_equity_usdt * self.config.max_leverage
            requested_notional_usdt = min(requested_notional_usdt, leverage_cap_usdt)

        entry_liquidity = (
            payload.available_ask_liquidity_usdt
            if side == OrderSide.LONG
            else payload.available_bid_liquidity_usdt
        )
        exit_liquidity = (
            payload.available_bid_liquidity_usdt
            if side == OrderSide.LONG
            else payload.available_ask_liquidity_usdt
        )
        safe_entry_liq = float(entry_liquidity) if _is_non_negative_finite(entry_liquidity) else 0.0
        safe_exit_liq = float(exit_liquidity) if _is_non_negative_finite(exit_liquidity) else 0.0
        relevant_liquidity = (
            min(safe_entry_liq, safe_exit_liq)
            if self.config.use_conservative_exit_liquidity
            else safe_entry_liq
        )
        liquidity_cap_usdt = float(
            Decimal(str(relevant_liquidity)) * Decimal(str(self.config.max_orderbook_depth_pct))
        )

        if requested_notional_usdt > liquidity_cap_usdt:
            capped_notional = liquidity_cap_usdt
            capped_by_liquidity = True
        else:
            capped_notional = requested_notional_usdt
            capped_by_liquidity = False

        raw_qty = capped_notional / entry_price
        approved_quantity = self._floor_to_step(raw_qty, quantity_step)
        approved_notional_usdt = float(
            Decimal(str(approved_quantity)) * Decimal(str(entry_price))
        )

        if approved_quantity <= 0.0 or approved_notional_usdt < self.config.min_notional_usdt:
            return self._build_rejected_result(
                side=side,
                entry_price=entry_price,
                stop_loss_price=stop_loss_price,
                take_profit_price=take_profit_price,
                requested_notional_usdt=requested_notional_usdt,
                liquidity_cap_usdt=liquidity_cap_usdt,
                capped_by_liquidity=capped_by_liquidity,
                rejection_reason=(
                    f"Approved notional ({approved_notional_usdt:.4f} USDT, "
                    f"qty={approved_quantity}) is below exchange min_notional_usdt "
                    f"({self.config.min_notional_usdt:.4f} USDT) after liquidity cap "
                    f"({liquidity_cap_usdt:.4f} USDT) and quantity_step ({quantity_step}) rounding."
                ),
            )

        return PositionSizingResult(
            approved=True,
            side=side,
            entry_price=entry_price,
            stop_loss_price=stop_loss_price,
            take_profit_price=take_profit_price,
            requested_notional_usdt=requested_notional_usdt,
            approved_notional_usdt=approved_notional_usdt,
            approved_quantity=approved_quantity,
            liquidity_cap_usdt=liquidity_cap_usdt,
            capped_by_liquidity=capped_by_liquidity,
            rejection_reason=None,
        )
from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime

from pydantic import BaseModel, ConfigDict

from src.engine.scoring_engine import StrategyProfile, WeightedScoringEngine
from src.execution.paper_executor import (
    PaperExecutionConfig,
    PaperPerformanceSummary,
    PaperTradingExecutor,
)
from src.indicators.talib_wrapper import compute_indicator_payload
from src.models.schemas import (
    Candle,
    IndicatorPayload,
    OrderbookSnapshot,
    PaperOrder,
    PositionSizingResult,
    SignalAction,
    SignalDecision,
)
from src.risk.position_sizer import LiquidityAwarePositionSizer, RiskConfig


class PipelineStepResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    symbol: str
    timestamp: datetime
    indicators: IndicatorPayload
    decision: SignalDecision
    sizing: PositionSizingResult | None = None
    closed_orders: tuple[PaperOrder, ...] = ()
    opened_order: PaperOrder | None = None
    notes: str


class DeterministicTradingPipeline:
    def __init__(
        self,
        profile: StrategyProfile,
        risk_config: RiskConfig,
        execution_config: PaperExecutionConfig | None = None,
        quantity_step: float = 0.0001,
    ) -> None:
        if not math.isfinite(quantity_step) or quantity_step <= 0.0:
            raise ValueError(f"quantity_step must be finite and > 0.0, got {quantity_step!r}.")

        self.profile: StrategyProfile = profile
        self.risk_config: RiskConfig = risk_config
        self.quantity_step: float = float(quantity_step)

        self.scoring_engine: WeightedScoringEngine = WeightedScoringEngine(profile)
        self.position_sizer: LiquidityAwarePositionSizer = LiquidityAwarePositionSizer(risk_config)
        self.executor: PaperTradingExecutor = PaperTradingExecutor(execution_config)

    def process_step(
        self,
        candles: Sequence[Candle],
        orderbook: OrderbookSnapshot | None = None,
    ) -> PipelineStepResult:
        if len(candles) == 0:
            raise ValueError("Candles sequence must not be empty.")

        latest_candle = candles[-1]

        # 1. Evaluate open orders against the latest candle before generating/opening new positions
        closed_orders_list = self.executor.on_candle(latest_candle)
        closed_orders = tuple(closed_orders_list)

        # 2. Compute TA-Lib indicators and L2 orderbook imbalance
        indicators = compute_indicator_payload(candles, orderbook=orderbook)

        # 3. Evaluate weighted confluence score
        decision = self.scoring_engine.evaluate(indicators)

        # 4. Signal filter & risk management
        sizing: PositionSizingResult | None = None
        opened_order: PaperOrder | None = None
        note_parts: list[str] = []

        if closed_orders:
            closed_summary = ", ".join(
                f"{order.order_id} ({order.status.value}, pnl={order.realized_pnl_usdt:.4f})"
                for order in closed_orders
            )
            note_parts.append(f"Closed {len(closed_orders)} order(s): {closed_summary}.")

        if decision.action == SignalAction.HOLD:
            hold_reason = decision.rejection_reason or "Score below activation threshold."
            note_parts.append(f"Signal HOLD: {hold_reason}")
        elif decision.action in (SignalAction.BUY, SignalAction.SELL):
            open_for_symbol = self.executor.get_open_orders(symbol=latest_candle.symbol)
            if not self.executor.config.allow_multiple_open_per_symbol and len(open_for_symbol) > 0:
                note_parts.append(
                    f"Signal {decision.action.value} skipped: open position already exists for "
                    f"'{latest_candle.symbol}' and allow_multiple_open_per_symbol is False."
                )
            else:
                sizing = self.position_sizer.calculate_position_size(
                    decision,
                    indicators,
                    quantity_step=self.quantity_step,
                )
                if sizing.approved:
                    opened_order = self.executor.submit_order(decision, sizing)
                    cap_flag = " (capped by 5% liquidity)" if sizing.capped_by_liquidity else ""
                    note_parts.append(
                        f"Opened {opened_order.side.value} order {opened_order.order_id} "
                        f"qty={opened_order.quantity} at {opened_order.entry_price:.4f}{cap_flag}."
                    )
                else:
                    reject_reason = sizing.rejection_reason or "Position rejected by risk sizer."
                    note_parts.append(
                        f"Signal {decision.action.value} rejected by position sizer: {reject_reason}"
                    )

        notes = " ".join(note_parts)

        return PipelineStepResult(
            symbol=latest_candle.symbol,
            timestamp=latest_candle.timestamp,
            indicators=indicators,
            decision=decision,
            sizing=sizing,
            closed_orders=closed_orders,
            opened_order=opened_order,
            notes=notes,
        )

    def get_performance_summary(self) -> PaperPerformanceSummary:
        return self.executor.get_performance_summary()

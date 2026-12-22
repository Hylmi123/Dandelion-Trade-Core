from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.adapters.ccxt_futures import InstrumentMetadata, ValidatedOrderbook
from src.execution.allocation_models import (
    AccountAllocationProfile,
    RiskAdjustmentContext,
    ScheduledBatchOrder,
    StrategySleeve,
    WaveAllocationPlan,
    WaveExecutionReport,
)
from src.execution.exit_manager import (
    AdaptiveExitManager,
    ExitDecision,
    ExitMarketInputs,
    ManagedPosition,
)
from src.execution.live_executor import LiveOrderExecutor
from src.execution.live_models import ExecutionTelemetry, LiveOrderClientProtocol
from src.execution.multi_account_allocator import MultiAccountLiquidityAllocator, RequoteFn
from src.fees.fee_registry import VenueFeeProfile
from src.fundamentals.crypto_flows import CryptoFlowSnapshot
from src.fundamentals.macro_sentiment import (
    CombinedMacroSentimentDecision,
    EventWindowState,
    GlobalMacroState,
)
from src.intelligence.ensemble_meta import MetaGateDecision
from src.intelligence.risk_monitors import BOCPDState, DownsideBrakeState, ORCASnapshot
from src.models.schemas import OrderSide, SignalAction, SignalDecision
from src.observability.metrics import MetricsRegistry
from src.regime.mtf_regime import MTFRegimeSnapshot
from src.storage.repositories import AuditStorageProtocol, WaveAllocationLogRecord

ClockFn = Callable[[], datetime]
_CORE_ASSETS = frozenset({"BTC", "ETH"})


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _ensure_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be a timezone-aware UTC datetime, got {value!r}.")
    return value.astimezone(UTC)


def _extract_base(symbol: str) -> str:
    return symbol.split("/", maxsplit=1)[0].strip().upper()


class RuntimeMode(str, Enum):
    """Execution mode separating live dry-run telemetry collection from real-money dispatch."""

    SHADOW_DRY_RUN = "SHADOW_DRY_RUN"
    LIVE = "LIVE"


class ColdContextSnapshot(BaseModel):
    """Slow macro, calendar, capital-flow, and fee snapshot refreshed every 15-60 min."""

    model_config = ConfigDict(frozen=True)

    updated_at_utc: datetime
    fee_profile: VenueFeeProfile
    event_state: EventWindowState | None = None
    macro_state: GlobalMacroState | None = None
    crypto_flow: CryptoFlowSnapshot | None = None

    @field_validator("updated_at_utc")
    @classmethod
    def _validate_utc(cls, value: datetime) -> datetime:
        return _ensure_utc(value, "ColdContextSnapshot.updated_at_utc")


class WarmSymbolSnapshot(BaseModel):
    """Medium-cadence per-symbol regime, ORCA, BOCPD, and meta-label cache."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    updated_at_utc: datetime
    regime_snapshot: MTFRegimeSnapshot
    sentiment_decision: CombinedMacroSentimentDecision | None = None
    orca_snapshot: ORCASnapshot | None = None
    bocpd_state: BOCPDState | None = None
    downside_brake: DownsideBrakeState | None = None
    meta_gate_decision: MetaGateDecision | None = None

    @field_validator("updated_at_utc")
    @classmethod
    def _validate_utc(cls, value: datetime) -> datetime:
        return _ensure_utc(value, "WarmSymbolSnapshot.updated_at_utc")


class ColdContextCache:
    """Thread-safe-style immutable pointer cache for cold macro/fee snapshots."""

    def __init__(self, *, ttl_seconds: int = 3_600) -> None:
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be >= 1.")
        self._ttl_seconds = ttl_seconds
        self._snapshot: ColdContextSnapshot | None = None

    def update(self, snapshot: ColdContextSnapshot) -> None:
        self._snapshot = snapshot

    def get(self, now_utc: datetime) -> tuple[ColdContextSnapshot | None, bool]:
        utc_now = _ensure_utc(now_utc, "now_utc")
        if self._snapshot is None:
            return None, True
        age_s = (utc_now - self._snapshot.updated_at_utc).total_seconds()
        return self._snapshot, age_s > float(self._ttl_seconds)


class WarmContextCache:
    """Per-symbol immutable pointer cache for regime & intelligence evaluations."""

    def __init__(self, *, ttl_seconds: int = 600) -> None:
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be >= 1.")
        self._ttl_seconds = ttl_seconds
        self._snapshots: dict[str, WarmSymbolSnapshot] = {}

    def update(self, snapshot: WarmSymbolSnapshot) -> None:
        self._snapshots[snapshot.symbol] = snapshot

    def get(self, symbol: str, now_utc: datetime) -> tuple[WarmSymbolSnapshot | None, bool]:
        utc_now = _ensure_utc(now_utc, "now_utc")
        snap = self._snapshots.get(symbol)
        if snap is None:
            return None, True
        age_s = (utc_now - snap.updated_at_utc).total_seconds()
        return snap, age_s > float(self._ttl_seconds)


class WatchdogStatus(BaseModel):
    """WebSocket stream health evaluation governing new entry eligibility."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    healthy: bool
    allow_new_entries: bool
    allow_exits_and_sl: bool = True
    tick_age_seconds: float | None = None
    orderbook_age_seconds: float | None = None
    reason: str


class WebSocketHeartbeatWatchdog:
    """Monitors tick & L2 orderbook freshness; freezes new entries on stream silence."""

    def __init__(
        self,
        *,
        max_tick_silence_seconds: float = 15.0,
        max_orderbook_silence_seconds: float = 10.0,
        clock: ClockFn | None = None,
    ) -> None:
        if max_tick_silence_seconds <= 0.0 or max_orderbook_silence_seconds <= 0.0:
            raise ValueError("Max silence thresholds must be > 0.")
        self._max_tick_s = max_tick_silence_seconds
        self._max_book_s = max_orderbook_silence_seconds
        self._clock: ClockFn = clock or _utc_now
        self._last_tick: dict[str, datetime] = {}
        self._last_book: dict[str, datetime] = {}

    def record_tick(self, symbol: str, timestamp: datetime | None = None) -> None:
        ts = _ensure_utc(timestamp or self._clock(), "tick_timestamp")
        self._last_tick[symbol] = ts

    def record_orderbook(self, symbol: str, timestamp: datetime | None = None) -> None:
        ts = _ensure_utc(timestamp or self._clock(), "orderbook_timestamp")
        self._last_book[symbol] = ts

    def evaluate(self, symbol: str, now_utc: datetime | None = None) -> WatchdogStatus:
        utc_now = _ensure_utc(now_utc or self._clock(), "now_utc")
        tick_ts = self._last_tick.get(symbol)
        book_ts = self._last_book.get(symbol)
        tick_age = None if tick_ts is None else max(0.0, (utc_now - tick_ts).total_seconds())
        book_age = None if book_ts is None else max(0.0, (utc_now - book_ts).total_seconds())

        issues: list[str] = []
        if tick_age is None or tick_age > self._max_tick_s:
            issues.append(f"tick stale/missing ({tick_age})")
        if book_age is None or book_age > self._max_book_s:
            issues.append(f"orderbook stale/missing ({book_age})")

        healthy = not issues
        return WatchdogStatus(
            symbol=symbol,
            healthy=healthy,
            allow_new_entries=healthy,
            allow_exits_and_sl=True,
            tick_age_seconds=tick_age,
            orderbook_age_seconds=book_age,
            reason="stream healthy" if healthy else f"watchdog freeze: {', '.join(issues)}",
        )


class OrchestrationConfig(BaseModel):
    """Runtime policy for Hot/Warm/Cold orchestration and shadow dry-run safety."""

    model_config = ConfigDict(frozen=True)

    mode: RuntimeMode = Field(default=RuntimeMode.SHADOW_DRY_RUN)
    stale_cold_risk_multiplier: Decimal = Field(
        default=Decimal("0.85"),
        gt=Decimal(0),
        le=Decimal(1),
    )
    max_vpin_for_new_entry: Decimal = Field(default=Decimal("0.75"), gt=Decimal(0), le=Decimal(1))
    block_entries_on_bocpd_break: bool = False


class ComposedRiskDecision(BaseModel):
    """Aggregated Tri-Layer V3.5 risk decision passed directly into Modul 2B."""

    model_config = ConfigDict(frozen=True)

    risk_context: RiskAdjustmentContext
    tighten_trailing: bool
    max_correlated_positions_cap: int
    reasons: tuple[str, ...]


def compose_risk_adjustment(
    *,
    symbol: str,
    side: OrderSide,
    sleeve: StrategySleeve,
    warm: WarmSymbolSnapshot | None,
    warm_stale: bool,
    cold: ColdContextSnapshot,
    cold_stale: bool,
    watchdog: WatchdogStatus,
    config: OrchestrationConfig,
    current_vpin: Decimal | None = None,
) -> ComposedRiskDecision:
    """Pure deterministic composition of Cold, Warm, Microstructure, and Watchdog signals."""
    reasons: list[str] = []
    block_entry = False
    tighten_trailing = False
    max_corr_cap = 3
    ext_mult = Decimal(1)

    if not watchdog.allow_new_entries:
        block_entry = True
        reasons.append(watchdog.reason)

    if warm is None or warm_stale:
        block_entry = True
        reasons.append(f"warm context stale/missing for {symbol}")
        return ComposedRiskDecision(
            risk_context=RiskAdjustmentContext(
                risk_multiplier=Decimal(0),
                regime_label="STALE_WARM",
                allow_new_entries=False,
                notes="; ".join(reasons),
            ),
            tighten_trailing=True,
            max_correlated_positions_cap=1,
            reasons=tuple(reasons),
        )

    if current_vpin is not None and current_vpin >= config.max_vpin_for_new_entry:
        block_entry = True
        reasons.append(f"VPIN toxicity too high ({current_vpin} >= {config.max_vpin_for_new_entry})")

    if cold_stale:
        ext_mult = min(ext_mult, config.stale_cold_risk_multiplier)
        reasons.append("cold macro cache stale")

    if cold.event_state is not None:
        ext_mult = min(ext_mult, cold.event_state.event_risk_multiplier)
        if cold.event_state.in_active_window:
            tighten_trailing = True
            reasons.append(cold.event_state.reason)
        if sleeve == StrategySleeve.SCALP and cold.event_state.block_scalp_entries:
            block_entry = True
            reasons.append("SCALP blocked in macro event window")

    if cold.macro_state is not None:
        ext_mult = min(ext_mult, cold.macro_state.macro_risk_multiplier)
        if cold.macro_state.macro_risk_off:
            tighten_trailing = True
            reasons.append(cold.macro_state.reason)

    if cold.crypto_flow is not None:
        ext_mult = min(ext_mult, cold.crypto_flow.flow_risk_multiplier)
        if cold.crypto_flow.recommend_tighter_exits:
            tighten_trailing = True
        if (
            side == OrderSide.LONG
            and not cold.crypto_flow.allow_altcoin_longs
            and _extract_base(symbol) not in _CORE_ASSETS
        ):
            block_entry = True
            reasons.append("altcoin LONG blocked by BTC.D drain")

    if warm.sentiment_decision is not None:
        ext_mult = min(ext_mult, warm.sentiment_decision.combined_risk_multiplier)
        if warm.sentiment_decision.tighten_trailing:
            tighten_trailing = True
        if sleeve == StrategySleeve.SCALP and warm.sentiment_decision.block_scalp_entries:
            block_entry = True
            reasons.append("SCALP blocked by sentiment/regime matrix")

    if warm.orca_snapshot is not None:
        ext_mult = min(ext_mult, warm.orca_snapshot.recommended_risk_multiplier)
        max_corr_cap = min(max_corr_cap, warm.orca_snapshot.max_correlated_positions_cap)
        if warm.orca_snapshot.recommended_risk_multiplier < Decimal(1):
            tighten_trailing = True
            reasons.append(warm.orca_snapshot.reason)

    if warm.bocpd_state is not None:
        ext_mult = min(ext_mult, warm.bocpd_state.recommended_risk_multiplier)
        if warm.bocpd_state.break_detected:
            tighten_trailing = True
            reasons.append("BOCPD structural break detected")
            if config.block_entries_on_bocpd_break:
                block_entry = True

    if warm.downside_brake is not None:
        ext_mult = min(ext_mult, warm.downside_brake.recommended_risk_multiplier)
        if warm.downside_brake.recommended_risk_multiplier < Decimal(1):
            reasons.append(warm.downside_brake.reason)

    if warm.meta_gate_decision is not None:
        if not warm.meta_gate_decision.approved:
            block_entry = True
            reasons.append(warm.meta_gate_decision.reason)
        else:
            ext_mult = min(ext_mult, warm.meta_gate_decision.recommended_risk_multiplier)

    ctx = warm.regime_snapshot.to_risk_adjustment_context(
        external_risk_multiplier=ext_mult,
        external_block_new_entries=block_entry,
        extra_notes="; ".join(reasons),
    )
    return ComposedRiskDecision(
        risk_context=ctx,
        tighten_trailing=tighten_trailing or warm.regime_snapshot.recommend_tighter_exits,
        max_correlated_positions_cap=max_corr_cap,
        reasons=tuple(reasons),
    )


class OrchestrationStepResult(BaseModel):
    """Summary emitted after one Hot-Path signal evaluation and optional dispatch."""

    model_config = ConfigDict(frozen=True)

    mode: RuntimeMode
    symbol: str
    timestamp: datetime
    composed_risk: ComposedRiskDecision
    wave_plan: WaveAllocationPlan
    execution_report: WaveExecutionReport | None = None
    live_telemetry: tuple[ExecutionTelemetry, ...] = ()
    live_orders_dispatched: int


class HotPathOrchestrator:
    """Zero-blocking hot-path coordinator uniting Cold/Warm caches, Allocator, and Executor."""

    def __init__(
        self,
        *,
        config: OrchestrationConfig,
        cold_cache: ColdContextCache,
        warm_cache: WarmContextCache,
        watchdog: WebSocketHeartbeatWatchdog,
        allocator: MultiAccountLiquidityAllocator,
        live_executor: LiveOrderExecutor,
        storage: AuditStorageProtocol,
        metrics: MetricsRegistry | None = None,
        clock: ClockFn | None = None,
    ) -> None:
        self._config = config
        self._cold_cache = cold_cache
        self._warm_cache = warm_cache
        self._watchdog = watchdog
        self._allocator = allocator
        self._live_executor = live_executor
        self._storage = storage
        self._metrics = metrics or MetricsRegistry()
        self._clock: ClockFn = clock or _utc_now

    async def process_signal(
        self,
        *,
        decision: SignalDecision,
        accounts: Sequence[AccountAllocationProfile],
        metadata: InstrumentMetadata,
        validated_ob: ValidatedOrderbook,
        stop_loss_price: Decimal,
        take_profit_price: Decimal | None = None,
        expected_move_pct: Decimal | None = None,
        current_vpin: Decimal | None = None,
        mark_price: Decimal | None = None,
        funding_rate: Decimal = Decimal(0),
        live_client: LiveOrderClientProtocol | None = None,
        requote_fn: RequoteFn | None = None,
    ) -> OrchestrationStepResult:
        """Evaluate cached Cold/Warm contexts, plan wave, and shadow-log or live-dispatch."""
        now_utc = _ensure_utc(self._clock(), "clock()")
        symbol = metadata.symbol
        side = OrderSide.SHORT if decision.action == SignalAction.SELL else OrderSide.LONG
        primary_sleeve = accounts[0].sleeve if accounts else StrategySleeve.SWING

        cold, cold_stale = self._cold_cache.get(now_utc)
        if cold is None:
            raise RuntimeError("ColdContextCache must be populated before running hot path.")
        warm, warm_stale = self._warm_cache.get(symbol, now_utc)
        wd_status = self._watchdog.evaluate(symbol, now_utc=now_utc)

        composed = compose_risk_adjustment(
            symbol=symbol,
            side=side,
            sleeve=primary_sleeve,
            warm=warm,
            warm_stale=warm_stale,
            cold=cold,
            cold_stale=cold_stale,
            watchdog=wd_status,
            config=self._config,
            current_vpin=current_vpin,
        )

        # Tighten account correlation caps when ORCA detects herding
        adjusted_accounts = [
            acc.model_copy(
                update={
                    "max_correlated_positions": min(
                        acc.max_correlated_positions,
                        composed.max_correlated_positions_cap,
                    )
                }
            )
            for acc in accounts
        ]

        plan = self._allocator.plan_wave(
            decision=decision,
            accounts=adjusted_accounts,
            metadata=metadata,
            validated_ob=validated_ob,
            fee_profile=cold.fee_profile,
            stop_loss_price=stop_loss_price,
            take_profit_price=take_profit_price,
            expected_move_pct=expected_move_pct,
            funding_rate_per_interval=funding_rate,
            risk_context=composed.risk_context,
            now_utc=now_utc,
        )
        self._storage.append_wave_allocation(
            WaveAllocationLogRecord(
                wave_id=plan.wave_id,
                created_at=now_utc,
                symbol=plan.symbol,
                side=None if plan.side is None else plan.side.value,
                approved=plan.approved,
                reference_price=plan.reference_price,
                entry_side_liquidity_usdt=plan.entry_side_liquidity_usdt,
                exit_side_liquidity_usdt=plan.exit_side_liquidity_usdt,
                aggregate_liquidity_cap_usdt=plan.aggregate_liquidity_cap_usdt,
                total_desired_notional_usdt=plan.total_desired_notional_usdt,
                total_approved_notional_usdt=plan.total_approved_notional_usdt,
                total_approved_quantity=plan.total_approved_quantity,
                regime_label=composed.risk_context.regime_label,
                risk_multiplier=composed.risk_context.risk_multiplier,
                rejection_reason=plan.rejection_reason,
            )
        )

        if self._config.mode == RuntimeMode.SHADOW_DRY_RUN or not plan.approved:
            self._metrics.inc_counter(
                "dtc_orchestrator_steps_total",
                1.0,
                labels={"mode": self._config.mode.value, "approved": str(plan.approved).lower()},
            )
            return OrchestrationStepResult(
                mode=self._config.mode,
                symbol=symbol,
                timestamp=now_utc,
                composed_risk=composed,
                wave_plan=plan,
                live_orders_dispatched=0,
            )

        if live_client is None or requote_fn is None:
            raise ValueError("LIVE mode requires both live_client and requote_fn.")

        live_telemetry: list[ExecutionTelemetry] = []

        async def _dispatch_batch(batch: ScheduledBatchOrder) -> None:
            tel = await self._live_executor.execute_batch(
                live_client,
                batch,
                metadata=metadata,
                orderbook=validated_ob,
                stop_loss_price=stop_loss_price,
                take_profit_price=take_profit_price,
                fee_profile=cold.fee_profile,
                mark_price=mark_price,
                funding_rate=funding_rate,
            )
            self._storage.append_execution_telemetry(tel)
            self._metrics.record_execution_telemetry(tel)
            live_telemetry.append(tel)

        report = await self._allocator.execute_wave_with_requote(
            plan,
            metadata=metadata,
            requote_fn=requote_fn,
            dispatch_fn=_dispatch_batch,
        )
        return OrchestrationStepResult(
            mode=self._config.mode,
            symbol=symbol,
            timestamp=now_utc,
            composed_risk=composed,
            wave_plan=plan,
            execution_report=report,
            live_telemetry=tuple(live_telemetry),
            live_orders_dispatched=len(live_telemetry),
        )

    def evaluate_position_exit(
        self,
        *,
        position: ManagedPosition,
        market: ExitMarketInputs,
        metadata: InstrumentMetadata,
        exit_manager: AdaptiveExitManager,
    ) -> ExitDecision:
        """Exits & SL tightening NEVER get blocked by watchdog or circuit breakers."""
        now_utc = _ensure_utc(self._clock(), "clock()")
        warm, _ = self._warm_cache.get(position.symbol, now_utc)
        tighten = market.force_tight_trailing or bool(
            warm is not None and warm.regime_snapshot.recommend_tighter_exits
        )
        adjusted_market = market.model_copy(update={"force_tight_trailing": tighten})
        return exit_manager.evaluate_exit(position, adjusted_market, metadata)
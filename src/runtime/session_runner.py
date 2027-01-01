import argparse
import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.adapters.ccxt_futures import (
    CCXTFuturesAdapter,
    FuturesAdapterConfig,
    FuturesAdapterError,
    create_ccxt_futures_client,
)
from src.adapters.futures_models import CCXTFuturesClientProtocol
from src.adapters.venue_drivers import (
    ClockOffsetSynchronizer,
    UnknownVenueDriverError,
    get_venue_capability,
)
from src.engine.scoring_engine import (
    StrategyProfile,
    WeightedScoringEngine,
    build_default_trend_pullback_profile,
)
from src.execution.allocation_models import (
    AccountAllocationProfile,
    AllocatorConfig,
    StrategySleeve,
)
from src.execution.ccxt_live_client import CCXTLiveOrderClient
from src.execution.circuit_breaker import CircuitBreaker
from src.execution.live_executor import LiveOrderExecutor
from src.execution.live_models import (
    ExecutionOutcome,
    LiveExecutorConfig,
    LiveExecutorError,
    to_decimal_safe,
    to_optional_decimal,
)
from src.execution.multi_account_allocator import MultiAccountLiquidityAllocator
from src.fees.fee_registry import VenueFeeRegistry, build_default_fee_registry
from src.fundamentals.macro_sentiment import (
    MacroEventCalendar,
    SentimentRegimeCombiner,
    build_default_macro_calendar,
)
from src.indicators.talib_wrapper import compute_indicator_payload
from src.models.schemas import (
    IndicatorPayload,
    OrderSide,
    RuleOperator,
    ScoringRule,
    SignalAction,
    SignalDecision,
    StrategyRegime,
)
from src.regime.mtf_regime import MarketRegime, MTFRegimeClassifier
from src.runtime.laptop_guard import KeepAwakeController, LaptopSafetyGuard
from src.runtime.orchestrator import (
    ColdContextCache,
    ColdContextSnapshot,
    HotPathOrchestrator,
    OrchestrationConfig,
    RuntimeMode,
    WarmContextCache,
    WarmSymbolSnapshot,
    WebSocketHeartbeatWatchdog,
)
from src.security.vault import CredentialVault, VaultError
from src.storage.repositories import AuditStorageProtocol, StorageAuditSinkAdapter
from src.storage.sqlite_store import SQLiteAuditStorage
from src.web.market_hud import normalize_chart_symbol

logger = logging.getLogger(__name__)
RunnerTargetMode = Literal["shadow", "demo", "sandbox", "live"]


class _CCXTTimeClient:
    """Adapter exposing async fetch_time() -> int for ClockOffsetSynchronizer."""

    def __init__(self, raw_client: object) -> None:
        self._raw = raw_client

    async def fetch_time(self) -> int:
        fn = getattr(self._raw, "fetch_time", None)
        if not callable(fn):
            raise TypeError("CCXT client missing fetch_time method.")
        res = await cast(Callable[[], Awaitable[object]], fn)()
        if not isinstance(res, (int, float, str)):
            raise TypeError(f"Unexpected fetch_time() result: {res!r}")
        return int(res)


def build_default_trend_pullback_short_profile() -> StrategyProfile:
    """Deterministic mirror of default trend pullback profile for SHORT setups."""
    return StrategyProfile(
        profile_id="default_trend_pullback_short_v2",
        name="Default Trend Pullback Short",
        regime=StrategyRegime.TREND_PULLBACK,
        direction="SHORT",
        activation_threshold=75.0,
        rules=(
            ScoringRule(
                rule_id="tp_short_macro_ema200",
                description="Close price below EMA200 indicates bearish macro trend",
                regime=StrategyRegime.TREND_PULLBACK,
                direction="SHORT",
                metric="price_vs_ema200_pct",
                operator=RuleOperator.LT,
                threshold_min=0.0,
                threshold_max=None,
                weight=30.0,
            ),
            ScoringRule(
                rule_id="tp_short_adx_strength",
                description="ADX(14) >= 25 confirms trend strength",
                regime=StrategyRegime.TREND_PULLBACK,
                direction="SHORT",
                metric="adx_14",
                operator=RuleOperator.GTE,
                threshold_min=25.0,
                threshold_max=None,
                weight=20.0,
            ),
            ScoringRule(
                rule_id="tp_short_rsi_pullback",
                description="RSI(14) between 52 and 60 captures bearish pullback",
                regime=StrategyRegime.TREND_PULLBACK,
                direction="SHORT",
                metric="rsi_14",
                operator=RuleOperator.BETWEEN,
                threshold_min=52.0,
                threshold_max=60.0,
                weight=25.0,
            ),
            ScoringRule(
                rule_id="tp_short_orderbook_imbalance",
                description="Orderbook imbalance <= 0.77 shows net ask pressure",
                regime=StrategyRegime.TREND_PULLBACK,
                direction="SHORT",
                metric="orderbook_imbalance",
                operator=RuleOperator.LTE,
                threshold_min=0.77,
                threshold_max=None,
                weight=25.0,
            ),
        ),
    )


class SessionRunConfig(BaseModel):
    """Validated runtime parameters for shadow, demo/sandbox, and live trading loops."""

    model_config = ConfigDict(frozen=True)

    exchange_id: str = Field(..., min_length=2)
    account_id: str = Field(..., min_length=2)
    symbol: str = Field(default="BTC/USDT:USDT", min_length=3)
    timeframe: str = Field(default="15m")
    env_mode: Literal["mainnet", "demo", "sandbox"] = Field(default="demo")
    runtime_mode: RuntimeMode = Field(default=RuntimeMode.SHADOW_DRY_RUN)
    poll_interval_seconds: float = Field(default=15.0, ge=3.0, le=3600.0)
    equity_usdt: Decimal = Field(default=Decimal(100), gt=Decimal(0))
    risk_per_trade_pct: Decimal = Field(default=Decimal("0.005"), gt=Decimal(0), le=Decimal("0.10"))
    max_leverage: Decimal = Field(default=Decimal(3), gt=Decimal(0), le=Decimal(25))
    allow_real_mainnet_live: bool = Field(default=False)

    @model_validator(mode="after")
    def _validate_live_guard(self) -> "SessionRunConfig":
        if (
            self.env_mode == "mainnet"
            and self.runtime_mode == RuntimeMode.LIVE
            and not self.allow_real_mainnet_live
        ):
            raise ValueError(
                "LIVE execution on mainnet requires allow_real_mainnet_live=True confirmation."
            )
        return self


class SessionStepSummary(BaseModel):
    """Telemetry snapshot emitted after each runner evaluation cycle."""

    model_config = ConfigDict(frozen=True)

    cycle: int
    timestamp_utc: datetime
    symbol: str
    regime: MarketRegime
    action: SignalAction
    score: float
    approved: bool
    orders_dispatched: int
    filled_orders: int = 0
    active_entry_orders: int = 0
    open_positions: tuple[tuple[str, str, str, str, str], ...] = ()
    breaker_blocked: bool = False
    breaker_reason: str | None = None
    battery_critical: bool
    entry_price: Decimal | None = None
    mark_price: Decimal | None = None
    sl_price: Decimal | None = None
    tp_price: Decimal | None = None
    note: str = ""


class SessionStatusSnapshot(BaseModel):
    """Current lifecycle status exposed to the Local Web UI and CLI."""

    model_config = ConfigDict(frozen=True)

    running: bool
    exchange_id: str | None = None
    account_id: str | None = None
    symbol: str | None = None
    timeframe: str | None = None
    env_mode: str | None = None
    runtime_mode: str | None = None
    cycles_completed: int = 0
    last_step: SessionStepSummary | None = None
    last_error: str | None = None


StepCallbackFn = Callable[[SessionStepSummary], None]


async def _fetch_live_position_state(
    live_client: CCXTLiveOrderClient,
    *,
    symbol: str,
    contract_size: Decimal,
) -> tuple[
    tuple[tuple[str, str, str, str, str], ...],
    int,
    Decimal | None,
    Decimal | None,
    Decimal | None,
    Decimal | None,
]:
    """Read real open positions and protection orders directly from exchange."""
    open_orders = await live_client.fetch_open_orders(symbol)
    active_entries = 0
    active_sl: Decimal | None = None
    active_tp: Decimal | None = None

    for ord_row in open_orders:
        is_reduce = bool(ord_row.get("reduceOnly"))
        ord_type = str(ord_row.get("type") or "").strip().lower()
        trig = to_optional_decimal(ord_row.get("stopPrice")) or to_optional_decimal(
            ord_row.get("triggerPrice")
        )
        limit_px = to_optional_decimal(ord_row.get("price"))
        if is_reduce or "stop" in ord_type or trig is not None:
            if trig is not None and active_sl is None:
                active_sl = trig
            elif is_reduce and limit_px is not None and active_tp is None:
                active_tp = limit_px
        else:
            active_entries += 1

    raw_positions = await live_client.fetch_positions((symbol,))
    parsed_positions: list[tuple[str, str, str, str, str]] = []
    pos_entry: Decimal | None = None
    pos_mark: Decimal | None = None

    for pos in raw_positions:
        pos_sym = str(pos.get("symbol") or "").strip().upper()
        if pos_sym and pos_sym != symbol:
            continue
        contracts = to_decimal_safe(pos.get("contracts"))
        if contracts <= Decimal(0):
            info = pos.get("info")
            if isinstance(info, dict):
                contracts = abs(to_decimal_safe(info.get("size")))
        if contracts <= Decimal(0):
            continue
        base_qty = contracts * contract_size if contract_size > Decimal(0) else contracts
        side_raw = str(pos.get("side") or "").strip().upper()
        if not side_raw:
            info = pos.get("info")
            if isinstance(info, dict):
                side_raw = str(info.get("side") or "").strip().upper()
        side_txt = "LONG" if side_raw in ("LONG", "BUY") else "SHORT"
        entry_px = to_optional_decimal(pos.get("entryPrice"))
        mark_px = to_optional_decimal(pos.get("markPrice"))
        sl_px = active_sl or to_optional_decimal(pos.get("stopLossPrice"))
        tp_px = active_tp or to_optional_decimal(pos.get("takeProfitPrice"))
        if pos_entry is None:
            pos_entry = entry_px
        if pos_mark is None:
            pos_mark = mark_px
        if active_sl is None and sl_px is not None:
            active_sl = sl_px
        if active_tp is None and tp_px is not None:
            active_tp = tp_px
        sl_label = f"SL {sl_px}" if sl_px is not None else "NO SL"
        entry_txt = str(entry_px) if entry_px is not None else "0"
        parsed_positions.append((symbol, side_txt, str(base_qty), entry_txt, sl_label))

    return (
        tuple(parsed_positions),
        active_entries,
        pos_entry,
        pos_mark,
        active_sl,
        active_tp,
    )


class TradingSessionRunner:
    """Connects CCXT data, deterministic scoring, HotPathOrchestrator, and Vault execution."""

    def __init__(
        self,
        config: SessionRunConfig,
        *,
        vault: CredentialVault,
        storage: AuditStorageProtocol,
        circuit_breaker: CircuitBreaker | None = None,
        fee_registry: VenueFeeRegistry | None = None,
        macro_calendar: MacroEventCalendar | None = None,
        laptop_guard: LaptopSafetyGuard | None = None,
        on_step: StepCallbackFn | None = None,
    ) -> None:
        self._cfg = config
        self._vault = vault
        self._storage = storage
        self._breaker = circuit_breaker or CircuitBreaker()
        self._fees = fee_registry or build_default_fee_registry()
        self._calendar = macro_calendar or build_default_macro_calendar()
        self._laptop_guard = laptop_guard or LaptopSafetyGuard()
        self._on_step = on_step

        self._norm_symbol = normalize_chart_symbol(config.symbol)
        self._clock_sync = ClockOffsetSynchronizer()
        self._long_engine = WeightedScoringEngine(build_default_trend_pullback_profile())
        self._short_engine = WeightedScoringEngine(build_default_trend_pullback_short_profile())
        self._regime_clf = MTFRegimeClassifier()
        self._combiner = SentimentRegimeCombiner()

        self._cold_cache = ColdContextCache(ttl_seconds=3_600)
        self._warm_cache = WarmContextCache(ttl_seconds=600)
        self._watchdog = WebSocketHeartbeatWatchdog(
            max_tick_silence_seconds=60.0,
            max_orderbook_silence_seconds=60.0,
            clock=self._adjusted_now_utc,
        )
        self._allocator = MultiAccountLiquidityAllocator(AllocatorConfig())
        self._live_executor = LiveOrderExecutor(
            LiveExecutorConfig(),
            circuit_breaker=self._breaker,
            clock=self._adjusted_now_utc,
        )
        self._orchestrator = HotPathOrchestrator(
            config=OrchestrationConfig(mode=config.runtime_mode),
            cold_cache=self._cold_cache,
            warm_cache=self._warm_cache,
            watchdog=self._watchdog,
            allocator=self._allocator,
            live_executor=self._live_executor,
            storage=self._storage,
            clock=self._adjusted_now_utc,
        )
        self._cycle_count = 0
        self._reconciled_once = False
        self._mark_price_supported = True

    def _adjusted_now_utc(self) -> datetime:
        return self._clock_sync.adjusted_now_utc(self._cfg.exchange_id)

    def _build_adapter(self) -> tuple[CCXTFuturesClientProtocol, CCXTFuturesAdapter]:
        try:
            profile = get_venue_capability(self._cfg.exchange_id)
            qty_contracts = profile.orderbook_qty_is_contracts
        except UnknownVenueDriverError:
            qty_contracts = False

        raw_client = create_ccxt_futures_client(
            self._cfg.exchange_id,
            demo_trading=self._cfg.env_mode == "demo",
            sandbox=self._cfg.env_mode == "sandbox",
            timeout_ms=20_000,
        )
        adapter_cfg = FuturesAdapterConfig(
            exchange_id=self._cfg.exchange_id,
            orderbook_qty_is_contracts=qty_contracts,
            max_orderbook_age_ms=10_000,
            max_future_skew_ms=5_000,
        )
        adapter = CCXTFuturesAdapter(
            raw_client,
            adapter_cfg,
            clock=self._adjusted_now_utc,
        )
        return raw_client, adapter

    def _build_live_client(self) -> CCXTLiveOrderClient:
        with self._vault.scoped_decrypt(
            self._cfg.account_id,
            self._cfg.exchange_id,
            actor="session_runner",
        ) as creds:
            return CCXTLiveOrderClient(
                self._cfg.exchange_id,
                api_key=creds.api_key.get_secret_value(),
                api_secret=creds.api_secret.get_secret_value(),
                passphrase=(
                    None if creds.passphrase is None else creds.passphrase.get_secret_value()
                ),
                env_mode=self._cfg.env_mode,
            )

    def _pick_decision(self, indicators: IndicatorPayload) -> SignalDecision:
        long_dec = self._long_engine.evaluate(indicators)
        short_dec = self._short_engine.evaluate(indicators)
        if long_dec.action != SignalAction.HOLD and short_dec.action == SignalAction.HOLD:
            return long_dec
        if short_dec.action != SignalAction.HOLD and long_dec.action == SignalAction.HOLD:
            return short_dec
        return long_dec if long_dec.total_score >= short_dec.total_score else short_dec

    async def run_once(self) -> SessionStepSummary:
        """Execute one deterministic market-data, regime, scoring, and dispatch cycle."""
        self._cycle_count += 1
        _, battery_tripped = self._laptop_guard.enforce_battery_guard(
            self._breaker,
            account_id=self._cfg.account_id,
        )

        raw_client, adapter = self._build_adapter()
        live_client: CCXTLiveOrderClient | None = None
        try:
            if self._clock_sync.get_state(self._cfg.exchange_id) is None:
                await self._clock_sync.sync_with_client(
                    self._cfg.exchange_id,
                    _CCXTTimeClient(raw_client),
                )
            now_utc = self._adjusted_now_utc()

            metadata = await adapter.load_instrument_metadata(self._norm_symbol)
            candles = await adapter.fetch_candles(
                self._norm_symbol,
                timeframe=self._cfg.timeframe,
                limit=250,
            )
            validated_ob = await adapter.fetch_orderbook_snapshot(
                self._norm_symbol,
                limit=50,
                metadata=metadata,
            )

            funding_rate = Decimal(0)
            funding_mark: Decimal | None = None
            try:
                funding_info = await adapter.fetch_funding_rate(self._norm_symbol)
                funding_rate = funding_info.funding_rate
                funding_mark = funding_info.mark_price
            except FuturesAdapterError as exc:
                logger.warning(
                    "Funding rate unavailable [exch=%s, sym=%s]: %s",
                    self._cfg.exchange_id,
                    self._norm_symbol,
                    exc,
                )

            if self._mark_price_supported:
                try:
                    mark_info = await adapter.fetch_mark_price(self._norm_symbol)
                    mark_price_val = mark_info.mark_price
                except FuturesAdapterError as exc:
                    if "NotSupported" in str(exc):
                        self._mark_price_supported = False
                        logger.info(
                            "Mark price endpoint not supported on %s; using funding/mid fallback.",
                            self._cfg.exchange_id,
                        )
                    else:
                        logger.warning(
                            "Mark price unavailable; using fallback [exch=%s]: %s",
                            self._cfg.exchange_id,
                            exc,
                        )
                    mark_price_val = funding_mark or validated_ob.mid_price
            else:
                mark_price_val = funding_mark or validated_ob.mid_price

            self._watchdog.record_tick(self._norm_symbol, now_utc)
            self._watchdog.record_orderbook(self._norm_symbol, validated_ob.snapshot.timestamp)

            fee_profile = self._fees.get_profile(self._cfg.exchange_id, symbol=self._norm_symbol)
            event_state = self._calendar.evaluate(now_utc)
            self._cold_cache.update(
                ColdContextSnapshot(
                    updated_at_utc=now_utc,
                    fee_profile=fee_profile,
                    event_state=event_state,
                )
            )
            regime_snap = self._regime_clf.evaluate(candles)
            sentiment_dec = self._combiner.combine(
                as_of_utc=now_utc,
                regime_snapshot=regime_snap,
                event_state=event_state,
            )
            self._warm_cache.update(
                WarmSymbolSnapshot(
                    symbol=self._norm_symbol,
                    updated_at_utc=now_utc,
                    regime_snapshot=regime_snap,
                    sentiment_decision=sentiment_dec,
                )
            )

            indicators = compute_indicator_payload(candles, orderbook=validated_ob.snapshot)
            decision = self._pick_decision(indicators)

            side = OrderSide.SHORT if decision.action == SignalAction.SELL else OrderSide.LONG
            ref_price = validated_ob.best_bid if side == OrderSide.LONG else validated_ob.best_ask
            atr_val = (
                Decimal(str(indicators.atr_14))
                if indicators.atr_14 is not None
                else (ref_price * Decimal("0.01"))
            )
            sl_dist = max(atr_val * Decimal("1.5"), ref_price * Decimal("0.005"))
            tp_dist = max(atr_val * Decimal("3.0"), ref_price * Decimal("0.015"))
            raw_sl = ref_price - sl_dist if side == OrderSide.LONG else ref_price + sl_dist
            raw_tp = ref_price + tp_dist if side == OrderSide.LONG else ref_price - tp_dist
            sl_price = metadata.round_price_to_tick(
                raw_sl,
                rounding="down" if side == OrderSide.LONG else "up",
            )
            tp_price = metadata.round_price_to_tick(
                raw_tp,
                rounding="up" if side == OrderSide.LONG else "down",
            )

            account_profile = AccountAllocationProfile(
                account_id=self._cfg.account_id,
                equity_usdt=self._cfg.equity_usdt,
                active=not battery_tripped,
                sleeve=StrategySleeve.SWING,
                max_risk_per_trade_pct=self._cfg.risk_per_trade_pct,
                max_leverage=self._cfg.max_leverage,
            )

            if self._cfg.runtime_mode == RuntimeMode.LIVE:
                live_client = self._build_live_client()
                await live_client.sync_clock()
                if not self._reconciled_once:
                    await self._live_executor.reconcile_account_state(
                        live_client,
                        self._cfg.account_id,
                        symbols=(self._norm_symbol,),
                    )
                    self._reconciled_once = True

            step_res = await self._orchestrator.process_signal(
                decision=decision,
                accounts=(account_profile,),
                metadata=metadata,
                validated_ob=validated_ob,
                stop_loss_price=sl_price,
                take_profit_price=tp_price,
                mark_price=mark_price_val,
                funding_rate=funding_rate,
                live_client=live_client,
                requote_fn=(
                    lambda: adapter.fetch_orderbook_snapshot(
                        self._norm_symbol,
                        limit=50,
                        metadata=metadata,
                    )
                ),
            )

            filled_count = sum(
                1 for tel in step_res.live_telemetry if tel.filled_quantity > Decimal(0)
            )
            blocked_tel = next(
                (
                    tel
                    for tel in step_res.live_telemetry
                    if tel.outcome == ExecutionOutcome.BLOCKED_CIRCUIT_BREAKER
                ),
                None,
            )
            allowed_now, breaker_msg = self._breaker.is_entry_allowed(self._cfg.account_id)
            breaker_blocked = blocked_tel is not None or not allowed_now
            breaker_reason = (
                blocked_tel.note if blocked_tel is not None else (None if allowed_now else breaker_msg)
            )

            real_positions: tuple[tuple[str, str, str, str, str], ...] = ()
            active_entries = 0
            ov_entry: Decimal | None = None
            ov_mark: Decimal | None = None
            ov_sl: Decimal | None = None
            ov_tp: Decimal | None = None
            if live_client is not None:
                try:
                    (
                        real_positions,
                        active_entries,
                        ov_entry,
                        ov_mark,
                        ov_sl,
                        ov_tp,
                    ) = await _fetch_live_position_state(
                        live_client,
                        symbol=self._norm_symbol,
                        contract_size=metadata.contract_size,
                    )
                except (
                    FuturesAdapterError,
                    LiveExecutorError,
                    OSError,
                    TimeoutError,
                    RuntimeError,
                    TypeError,
                    ValueError,
                ) as exc:
                    logger.warning(
                        "Live position sync skipped [exch=%s, sym=%s]: %s",
                        self._cfg.exchange_id,
                        self._norm_symbol,
                        type(exc).__name__,
                    )

            note = (
                breaker_reason
                or step_res.wave_plan.rejection_reason
                or decision.rejection_reason
                or "OK"
            )
            summary = SessionStepSummary(
                cycle=self._cycle_count,
                timestamp_utc=step_res.timestamp,
                symbol=self._norm_symbol,
                regime=regime_snap.regime,
                action=decision.action,
                score=decision.total_score,
                approved=step_res.wave_plan.approved,
                orders_dispatched=step_res.live_orders_dispatched,
                filled_orders=filled_count,
                active_entry_orders=active_entries,
                open_positions=real_positions,
                breaker_blocked=breaker_blocked,
                breaker_reason=breaker_reason,
                battery_critical=battery_tripped,
                entry_price=ov_entry if real_positions else None,
                mark_price=(ov_mark or mark_price_val) if real_positions else None,
                sl_price=ov_sl if real_positions else None,
                tp_price=ov_tp if real_positions else None,
                note=note,
            )
            if self._on_step is not None:
                self._on_step(summary)
            return summary
        finally:
            await adapter.close()
            if live_client is not None:
                await live_client.close()

    async def safe_stop(self) -> None:
        """Cancel unfilled entry orders and verify exchange SL protection on stop."""
        if self._cfg.runtime_mode != RuntimeMode.LIVE:
            return
        live_client = self._build_live_client()
        try:
            await live_client.sync_clock()
            await self._laptop_guard.prepare_safe_close(
                live_client,
                account_id=self._cfg.account_id,
                breaker=self._breaker,
                symbols=(self._norm_symbol,),
            )
        finally:
            await live_client.close()

    async def run_loop(self, stop_event: asyncio.Event, *, max_cycles: int | None = None) -> None:
        """Run polling cycles until stop_event is set or max_cycles is reached."""
        with KeepAwakeController():
            while not stop_event.is_set():
                await self.run_once()
                if max_cycles is not None and self._cycle_count >= max_cycles:
                    break
                try:
                    await asyncio.wait_for(
                        stop_event.wait(),
                        timeout=self._cfg.poll_interval_seconds,
                    )
                except TimeoutError:
                    continue


class SessionRunnerManager:
    """Async lifecycle controller letting Local Web UI safely start/stop one runner."""

    def __init__(
        self,
        *,
        vault: CredentialVault,
        storage: AuditStorageProtocol,
        circuit_breaker: CircuitBreaker,
        fee_registry: VenueFeeRegistry,
        macro_calendar: MacroEventCalendar,
        on_step: StepCallbackFn | None = None,
    ) -> None:
        self._vault = vault
        self._storage = storage
        self._breaker = circuit_breaker
        self._fees = fee_registry
        self._calendar = macro_calendar
        self._on_step = on_step
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._runner: TradingSessionRunner | None = None
        self._config: SessionRunConfig | None = None
        self._cycles_completed = 0
        self._last_step: SessionStepSummary | None = None
        self._last_error: str | None = None

    def _handle_step(self, step: SessionStepSummary) -> None:
        self._cycles_completed = step.cycle
        self._last_step = step
        self._last_error = (
            f"CircuitBreaker aktif: {step.breaker_reason}"
            if step.breaker_blocked and step.breaker_reason
            else None
        )
        if self._on_step is not None:
            self._on_step(step)

    async def start(self, config: SessionRunConfig) -> SessionStatusSnapshot:
        if self._task is not None and not self._task.done():
            raise RuntimeError("Trading runner is already active; stop it first.")

        allowed, reason = self._breaker.is_entry_allowed(config.account_id)
        if not allowed:
            if reason is not None and "safe-close requested" in reason.lower():
                self._breaker.reset_account(config.account_id)
            else:
                raise RuntimeError(
                    f"Account '{config.account_id}' is blocked by CircuitBreaker: {reason}"
                )

        runner = TradingSessionRunner(
            config,
            vault=self._vault,
            storage=self._storage,
            circuit_breaker=self._breaker,
            fee_registry=self._fees,
            macro_calendar=self._calendar,
            on_step=self._handle_step,
        )
        stop_event = asyncio.Event()
        self._runner = runner
        self._config = config
        self._stop_event = stop_event
        self._cycles_completed = 0
        self._last_step = None
        self._last_error = None

        async def _guarded_loop() -> None:
            with KeepAwakeController():
                while not stop_event.is_set():
                    try:
                        await runner.run_once()
                    except (
                        FuturesAdapterError,
                        LiveExecutorError,
                        VaultError,
                        ValueError,
                        RuntimeError,
                        OSError,
                        TimeoutError,
                    ) as exc:
                        self._last_error = f"{type(exc).__name__}: {exc}"
                        logger.warning("Session runner cycle error: %s", self._last_error)
                    try:
                        await asyncio.wait_for(
                            stop_event.wait(),
                            timeout=config.poll_interval_seconds,
                        )
                    except TimeoutError:
                        continue

        self._task = asyncio.create_task(_guarded_loop())
        return self.status()

    async def stop(self) -> SessionStatusSnapshot:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=10.0)
            except TimeoutError:
                self._task.cancel()
        if self._runner is not None:
            try:
                await self._runner.safe_stop()
            except (
                FuturesAdapterError,
                LiveExecutorError,
                VaultError,
                RuntimeError,
                OSError,
                TimeoutError,
            ) as exc:
                self._last_error = f"Safe-stop note: {type(exc).__name__}: {exc}"
        return self.status()

    def status(self) -> SessionStatusSnapshot:
        running = self._task is not None and not self._task.done()
        cfg = self._config
        return SessionStatusSnapshot(
            running=running,
            exchange_id=None if cfg is None else cfg.exchange_id,
            account_id=None if cfg is None else cfg.account_id,
            symbol=None if cfg is None else cfg.symbol,
            timeframe=None if cfg is None else cfg.timeframe,
            env_mode=None if cfg is None else cfg.env_mode,
            runtime_mode=None if cfg is None else cfg.runtime_mode.value,
            cycles_completed=self._cycles_completed,
            last_step=self._last_step,
            last_error=self._last_error,
        )


def _resolve_target_mode(
    mode: RunnerTargetMode,
    *,
    stored_env: str,
    confirm_mainnet_live: bool,
) -> tuple[Literal["mainnet", "demo", "sandbox"], RuntimeMode]:
    if mode == "shadow":
        env_lit: Literal["mainnet", "demo", "sandbox"] = (
            "demo" if stored_env == "demo" else ("sandbox" if stored_env == "sandbox" else "mainnet")
        )
        return env_lit, RuntimeMode.SHADOW_DRY_RUN
    if mode == "demo":
        if stored_env == "mainnet":
            raise ValueError("Refusing demo runner on an account saved as mainnet.")
        return "demo", RuntimeMode.LIVE
    if mode == "sandbox":
        if stored_env == "mainnet":
            raise ValueError("Refusing sandbox runner on an account saved as mainnet.")
        return "sandbox", RuntimeMode.LIVE
    if stored_env in ("demo", "sandbox"):
        raise ValueError(f"Refusing mainnet live runner on '{stored_env}' account.")
    if not confirm_mainnet_live:
        raise ValueError("Pass --confirm-mainnet-live to execute real-money mainnet orders.")
    return "mainnet", RuntimeMode.LIVE


async def _run_cli_async(args: argparse.Namespace) -> None:
    from src.web.launcher import init_vault_key_provider, prompt_interactive_passphrase

    data_dir = Path(args.data_dir)
    storage = SQLiteAuditStorage(data_dir / "dandelion.db")
    try:
        passphrase = os.environ.get("DANDELION_MASTER_PASSPHRASE", "").strip() or None
        if passphrase is None:
            passphrase = prompt_interactive_passphrase(data_dir)
        provider = init_vault_key_provider(storage, master_passphrase=passphrase)
        vault = CredentialVault(provider, audit_sink=StorageAuditSinkAdapter(storage))
        for rec in storage.load_encrypted_credentials():
            vault.load_external_record(rec)

        exch = str(args.exchange).strip().lower()
        acc = str(args.account).strip()
        env_row = storage.load_state_json(f"account_env:{exch}:{acc}")
        stored_env = str(env_row.get("env_mode", "mainnet")) if env_row else "mainnet"
        env_mode, runtime_mode = _resolve_target_mode(
            args.mode,
            stored_env=stored_env,
            confirm_mainnet_live=bool(args.confirm_mainnet_live),
        )
        cfg = SessionRunConfig(
            exchange_id=exch,
            account_id=acc,
            symbol=str(args.symbol),
            timeframe=str(args.timeframe),
            env_mode=env_mode,
            runtime_mode=runtime_mode,
            poll_interval_seconds=float(args.interval),
            equity_usdt=Decimal(str(args.equity)),
            risk_per_trade_pct=Decimal(str(args.risk_pct)),
            max_leverage=Decimal(str(args.leverage)),
            allow_real_mainnet_live=bool(args.confirm_mainnet_live),
        )
        runner = TradingSessionRunner(
            cfg,
            vault=vault,
            storage=storage,
            on_step=lambda s: print(
                f"[cycle={s.cycle}] {s.symbol} regime={s.regime.value} "
                f"action={s.action.value} score={s.score:.1f} "
                f"filled={s.filled_orders} open_pos={len(s.open_positions)} note={s.note}"
            ),
        )
        stop_ev = asyncio.Event()
        try:
            await runner.run_loop(stop_ev, max_cycles=1 if args.once else None)
        except KeyboardInterrupt:
            stop_ev.set()
        finally:
            await runner.safe_stop()
    finally:
        storage.close()


def _parse_cli_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="dandelion-trade-core Headless Trading Runner")
    parser.add_argument("--data-dir", type=Path, default=Path.home() / ".dandelion")
    parser.add_argument("--exchange", required=True, help="e.g. bybit, binanceusdm, okx")
    parser.add_argument("--account", default="laptop_main")
    parser.add_argument("--symbol", default="BTC/USDT:USDT")
    parser.add_argument("--timeframe", default="15m")
    parser.add_argument("--mode", choices=("shadow", "demo", "sandbox", "live"), default="shadow")
    parser.add_argument("--interval", type=float, default=15.0)
    parser.add_argument("--equity", default="100")
    parser.add_argument("--risk-pct", default="0.005")
    parser.add_argument("--leverage", default="3")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--confirm-mainnet-live", action="store_true")
    return parser.parse_args()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _parse_cli_args()
    asyncio.run(_run_cli_async(args))


if __name__ == "__main__":
    main()
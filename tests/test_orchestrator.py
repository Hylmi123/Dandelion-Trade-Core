from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from src.adapters.ccxt_futures import InstrumentMetadata, ValidatedOrderbook
from src.execution.allocation_models import AccountAllocationProfile
from src.execution.exit_manager import (
    AdaptiveExitManager,
    ExitAction,
    ExitManagerConfig,
    ExitMarketInputs,
    ManagedPosition,
)
from src.execution.live_executor import ExecutionOutcome, LiveOrderExecutor
from src.execution.multi_account_allocator import MultiAccountLiquidityAllocator
from src.fees import build_default_fee_registry
from src.intelligence import ORCAAlertLevel, ORCASnapshot
from src.models.schemas import (
    MarketType,
    OrderbookLevel,
    OrderbookSnapshot,
    OrderSide,
    SignalAction,
    SignalDecision,
    StrategyRegime,
)
from src.observability import MetricsRegistry
from src.regime import MacroBias, MarketRegime, MTFRegimeSnapshot, SwingStructure
from src.runtime import (
    ColdContextCache,
    ColdContextSnapshot,
    HotPathOrchestrator,
    OrchestrationConfig,
    RuntimeMode,
    WarmContextCache,
    WarmSymbolSnapshot,
    WebSocketHeartbeatWatchdog,
)
from src.storage import InMemoryAuditStorage

_NOW = datetime(2026, 12, 22, 21, 0, 0, tzinfo=UTC)


class _FakeClient:
    async def create_order(
        self,
        symbol: str,
        order_type: str,
        side: str,
        amount: float,
        price: float | None = None,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        return {
            "id": f"ord-{order_type}",
            "symbol": symbol,
            "status": "closed" if order_type == "limit" else "open",
            "filled": amount if order_type == "limit" else 0.0,
            "average": price,
        }

    async def fetch_order(
        self,
        order_id: str,
        symbol: str,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        return {"id": order_id, "symbol": symbol, "status": "closed", "filled": 0.0}

    async def cancel_order(
        self,
        order_id: str,
        symbol: str,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        return {"id": order_id, "symbol": symbol, "status": "canceled"}

    async def fetch_open_orders(
        self,
        symbol: str | None = None,
    ) -> Sequence[Mapping[str, object]]:
        return []

    async def fetch_positions(
        self,
        symbols: Sequence[str] | None = None,
    ) -> Sequence[Mapping[str, object]]:
        return []


def _meta() -> InstrumentMetadata:
    return InstrumentMetadata(
        symbol="BTC/USDT:USDT",
        base="BTC",
        quote="USDT",
        settle="USDT",
        contract_size=Decimal(1),
        quantity_step=Decimal("0.001"),
        price_tick=Decimal("0.1"),
        min_amount=Decimal("0.001"),
        min_notional_usdt=Decimal(5),
    )


def _ob() -> ValidatedOrderbook:
    return ValidatedOrderbook(
        snapshot=OrderbookSnapshot(
            symbol="BTC/USDT:USDT",
            timestamp=_NOW,
            bids=(OrderbookLevel(price=49995.0, quantity=20.0),),
            asks=(OrderbookLevel(price=50005.0, quantity=20.0),),
        ),
        best_bid=Decimal(49995),
        best_ask=Decimal(50005),
        mid_price=Decimal(50000),
        spread_pct=Decimal("0.0002"),
        age_ms=50,
    )


def _decision() -> SignalDecision:
    return SignalDecision(
        decision_id=uuid4(),
        market_type=MarketType.CEX_PERPETUAL_FUTURES,
        symbol="BTC/USDT:USDT",
        timestamp=_NOW,
        regime=StrategyRegime.TREND_PULLBACK,
        action=SignalAction.BUY,
        total_score=85.0,
        activation_threshold=75.0,
        breakdown=(),
    )


def _warm(*, tighter_exits: bool = False, ts: datetime = _NOW) -> WarmSymbolSnapshot:
    return WarmSymbolSnapshot(
        symbol="BTC/USDT:USDT",
        updated_at_utc=ts,
        regime_snapshot=MTFRegimeSnapshot(
            symbol="BTC/USDT:USDT",
            timestamp=ts,
            regime=MarketRegime.TREND_UP,
            macro_bias=MacroBias.BULLISH,
            macro_structure=SwingStructure.HH_HL,
            primary_structure=SwingStructure.HH_HL,
            recommend_tighter_exits=tighter_exits,
            risk_multiplier=Decimal(1),
            allow_new_entries=True,
            allow_swing_long=True,
            allow_swing_short=False,
            allow_scalp_long=True,
            allow_scalp_short=False,
            bars_in_regime=5,
            reason="trend up",
        ),
        orca_snapshot=ORCASnapshot(
            asset_count=4,
            alert_level=ORCAAlertLevel.ELEVATED,
            recommended_risk_multiplier=Decimal("0.75"),
            max_correlated_positions_cap=2,
            reason="elevated corr",
        ),
    )


async def test_shadow_dry_run_and_watchdog_and_vpin_blocks() -> None:
    binance = build_default_fee_registry().get_profile("binanceusdm")
    cold_cache = ColdContextCache(ttl_seconds=3600)
    cold_cache.update(ColdContextSnapshot(updated_at_utc=_NOW, fee_profile=binance))

    warm_cache = WarmContextCache(ttl_seconds=600)
    warm_cache.update(_warm())

    watchdog = WebSocketHeartbeatWatchdog(
        max_tick_silence_seconds=10.0,
        max_orderbook_silence_seconds=10.0,
        clock=lambda: _NOW,
    )
    storage = InMemoryAuditStorage()
    orch = HotPathOrchestrator(
        config=OrchestrationConfig(mode=RuntimeMode.SHADOW_DRY_RUN),
        cold_cache=cold_cache,
        warm_cache=warm_cache,
        watchdog=watchdog,
        allocator=MultiAccountLiquidityAllocator(),
        live_executor=LiveOrderExecutor(clock=lambda: _NOW),
        storage=storage,
        metrics=MetricsRegistry(),
        clock=lambda: _NOW,
    )
    accounts = [AccountAllocationProfile(account_id="acc_1", equity_usdt=Decimal(20_000))]

    # 1. Watchdog not yet fed -> blocks new entries, records wave log, 0 live orders
    res_wd = await orch.process_signal(
        decision=_decision(),
        accounts=accounts,
        metadata=_meta(),
        validated_ob=_ob(),
        stop_loss_price=Decimal(49000),
        take_profit_price=Decimal(51500),
    )
    assert res_wd.wave_plan.approved is False
    assert res_wd.live_orders_dispatched == 0

    # 2. Feed fresh heartbeats, high VPIN toxicity blocks entry
    watchdog.record_tick("BTC/USDT:USDT", _NOW - timedelta(seconds=2))
    watchdog.record_orderbook("BTC/USDT:USDT", _NOW - timedelta(seconds=1))
    res_vpin = await orch.process_signal(
        decision=_decision(),
        accounts=accounts,
        metadata=_meta(),
        validated_ob=_ob(),
        stop_loss_price=Decimal(49000),
        take_profit_price=Decimal(51500),
        current_vpin=Decimal("0.85"),
    )
    assert res_vpin.wave_plan.approved is False
    assert "VPIN" in res_vpin.composed_risk.reasons[0]

    # 3. Healthy shadow dry-run -> wave plan approved, 0 live orders dispatched
    res_shadow = await orch.process_signal(
        decision=_decision(),
        accounts=accounts,
        metadata=_meta(),
        validated_ob=_ob(),
        stop_loss_price=Decimal(49000),
        take_profit_price=Decimal(51500),
        current_vpin=Decimal("0.20"),
    )
    assert res_shadow.wave_plan.approved is True
    assert res_shadow.composed_risk.risk_context.risk_multiplier == Decimal("0.75")
    assert res_shadow.live_orders_dispatched == 0
    assert storage.count_summary()["wave_allocations"] == 3


async def test_live_mode_dispatches_and_exits_ignore_watchdog_freeze() -> None:
    binance = build_default_fee_registry().get_profile("binanceusdm")
    cold_cache = ColdContextCache(ttl_seconds=60)
    cold_cache.update(
        ColdContextSnapshot(updated_at_utc=_NOW - timedelta(minutes=5), fee_profile=binance)
    )

    warm_cache = WarmContextCache(ttl_seconds=600)
    warm_cache.update(_warm(tighter_exits=True))

    watchdog = WebSocketHeartbeatWatchdog(clock=lambda: _NOW)
    watchdog.record_tick("BTC/USDT:USDT", _NOW)
    watchdog.record_orderbook("BTC/USDT:USDT", _NOW)

    storage = InMemoryAuditStorage()
    metrics = MetricsRegistry()
    orch = HotPathOrchestrator(
        config=OrchestrationConfig(mode=RuntimeMode.LIVE),
        cold_cache=cold_cache,
        warm_cache=warm_cache,
        watchdog=watchdog,
        allocator=MultiAccountLiquidityAllocator(),
        live_executor=LiveOrderExecutor(clock=lambda: _NOW),
        storage=storage,
        metrics=metrics,
        clock=lambda: _NOW,
    )

    async def requote() -> ValidatedOrderbook:
        return _ob()

    res_live = await orch.process_signal(
        decision=_decision(),
        accounts=[AccountAllocationProfile(account_id="acc_live", equity_usdt=Decimal(20_000))],
        metadata=_meta(),
        validated_ob=_ob(),
        stop_loss_price=Decimal(49000),
        take_profit_price=Decimal(51500),
        live_client=_FakeClient(),
        requote_fn=requote,
    )
    assert res_live.wave_plan.approved is True
    assert res_live.live_orders_dispatched == 3
    assert res_live.live_telemetry[0].outcome == ExecutionOutcome.FILLED
    # Tightest bottleneck throttle applied: min(cold_stale=0.85, ORCA=0.75) = 0.75
    assert "cold macro cache stale" in res_live.composed_risk.reasons
    assert res_live.composed_risk.risk_context.risk_multiplier == Decimal("0.75")
    # Even if stream goes dead (no fresh heartbeat), position exits STILL execute tightly!
    dead_clock = _NOW + timedelta(minutes=30)
    orch_dead = HotPathOrchestrator(
        config=OrchestrationConfig(mode=RuntimeMode.LIVE),
        cold_cache=cold_cache,
        warm_cache=warm_cache,
        watchdog=watchdog,
        allocator=MultiAccountLiquidityAllocator(),
        live_executor=LiveOrderExecutor(clock=lambda: dead_clock),
        storage=storage,
        clock=lambda: dead_clock,
    )
    pos = ManagedPosition(
        position_id="p1",
        account_id="acc_live",
        symbol="BTC/USDT:USDT",
        side=OrderSide.LONG,
        entry_timestamp=_NOW,
        entry_price=Decimal(50000),
        initial_quantity=Decimal("0.1"),
        remaining_quantity=Decimal("0.1"),
        initial_stop_loss_price=Decimal(49000),
        current_stop_loss_price=Decimal(49000),
        best_favorable_price=Decimal(52500),
    )
    exit_mgr = AdaptiveExitManager(ExitManagerConfig(partial_tp_r=Decimal("10.0")))
    exit_dec = orch_dead.evaluate_position_exit(
        position=pos,
        market=ExitMarketInputs(
            timestamp=dead_clock,
            mark_price=Decimal(52500),
            bar_high=Decimal(52500),
            bar_low=Decimal(51800),
            atr=Decimal(500),
        ),
        metadata=_meta(),
        exit_manager=exit_mgr,
    )
    assert exit_dec.action == ExitAction.UPDATE_STOP
    assert exit_dec.new_stop_loss_price == Decimal("51750.0")
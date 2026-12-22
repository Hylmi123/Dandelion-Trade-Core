from datetime import UTC, datetime
from decimal import Decimal

from src.adapters.ccxt_futures import InstrumentMetadata
from src.execution.exit_manager import (
    AdaptiveExitManager,
    ExitAction,
    ExitManagerConfig,
    ExitMarketInputs,
    ManagedPosition,
)
from src.models.schemas import OrderSide

_TS = datetime(2026, 12, 22, 1, 0, 0, tzinfo=UTC)


def _metadata() -> InstrumentMetadata:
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


def _long_pos(
    *,
    entry: Decimal = Decimal(50000),
    sl: Decimal = Decimal(49000),
    qty: Decimal = Decimal("0.1"),
) -> ManagedPosition:
    return ManagedPosition(
        position_id="pos-1",
        account_id="acc_1",
        symbol="BTC/USDT:USDT",
        side=OrderSide.LONG,
        entry_timestamp=_TS,
        entry_price=entry,
        initial_quantity=qty,
        remaining_quantity=qty,
        initial_stop_loss_price=sl,
        current_stop_loss_price=sl,
        best_favorable_price=entry,
        round_trip_fee_buffer_pct=Decimal("0.001"),
    )


def test_hard_sl_uses_mark_price_not_wick_low() -> None:
    mgr = AdaptiveExitManager()
    pos = _long_pos()

    wick_only = mgr.evaluate_exit(
        pos,
        ExitMarketInputs(
            timestamp=_TS,
            mark_price=Decimal(49500),
            bar_high=Decimal(50100),
            bar_low=Decimal(48800),
            atr=Decimal(400),
        ),
        _metadata(),
    )
    assert wick_only.action == ExitAction.HOLD

    sl_hit = mgr.evaluate_exit(
        wick_only.position,
        ExitMarketInputs(
            timestamp=_TS,
            mark_price=Decimal(48950),
            bar_high=Decimal(49500),
            bar_low=Decimal(48900),
            atr=Decimal(400),
        ),
        _metadata(),
    )
    assert sl_hit.action == ExitAction.FULL_CLOSE_SL
    assert sl_hit.close_quantity == Decimal("0.1")


def test_partial_tp_locks_fee_buffered_breakeven_and_guards_dust() -> None:
    mgr = AdaptiveExitManager(
        ExitManagerConfig(partial_tp_r=Decimal("1.5"), partial_tp_fraction=Decimal("0.4"))
    )
    pos = _long_pos()

    res = mgr.evaluate_exit(
        pos,
        ExitMarketInputs(
            timestamp=_TS,
            mark_price=Decimal(51500),
            bar_high=Decimal(51600),
            bar_low=Decimal(50800),
            atr=Decimal(400),
        ),
        _metadata(),
    )
    assert res.action == ExitAction.PARTIAL_CLOSE
    assert res.close_quantity == Decimal("0.04")
    assert res.position.remaining_quantity == Decimal("0.06")
    assert res.position.partial_tp_taken is True
    assert res.position.breakeven_locked is True
    assert res.new_stop_loss_price == Decimal("50050.0")

    tiny_pos = _long_pos(qty=Decimal("0.001"))
    tiny_res = mgr.evaluate_exit(
        tiny_pos,
        ExitMarketInputs(
            timestamp=_TS,
            mark_price=Decimal(51600),
            bar_high=Decimal(51600),
            bar_low=Decimal(50800),
            atr=Decimal(400),
        ),
        _metadata(),
    )
    assert tiny_res.action == ExitAction.UPDATE_STOP
    assert tiny_res.close_quantity == Decimal(0)
    assert tiny_res.new_stop_loss_price == Decimal("50050.0")


def test_chandelier_climax_and_force_tight_trailing_monotonic() -> None:
    mgr = AdaptiveExitManager(
        ExitManagerConfig(
            partial_tp_r=Decimal("10.0"),
            chandelier_atr_mult=Decimal("3.0"),
            climax_extension_r=Decimal("4.0"),
            climax_atr_mult=Decimal("1.5"),
            enable_trailing_after_r=Decimal("1.0"),
        )
    )
    pos = _long_pos()

    step1 = mgr.evaluate_exit(
        pos,
        ExitMarketInputs(
            timestamp=_TS,
            mark_price=Decimal(52000),
            bar_high=Decimal(52000),
            bar_low=Decimal(51000),
            atr=Decimal(500),
        ),
        _metadata(),
    )
    assert step1.action == ExitAction.UPDATE_STOP
    assert step1.new_stop_loss_price == Decimal("50500.0")

    # External regime/fear tightening forces 1.5x ATR trail even at ~2.5R
    step_tight = mgr.evaluate_exit(
        step1.position,
        ExitMarketInputs(
            timestamp=_TS,
            mark_price=Decimal(52500),
            bar_high=Decimal(52500),
            bar_low=Decimal(51800),
            atr=Decimal(500),
            force_tight_trailing=True,
        ),
        _metadata(),
    )
    assert step_tight.action == ExitAction.UPDATE_STOP
    assert step_tight.new_stop_loss_price == Decimal("51750.0")

    step2 = mgr.evaluate_exit(
        step_tight.position,
        ExitMarketInputs(
            timestamp=_TS,
            mark_price=Decimal(54500),
            bar_high=Decimal(54500),
            bar_low=Decimal(53000),
            atr=Decimal(500),
        ),
        _metadata(),
    )
    assert step2.action == ExitAction.UPDATE_STOP
    assert step2.new_stop_loss_price == Decimal("53750.0")

    # Huge ATR spike later must NEVER loosen stop downwards
    step3 = mgr.evaluate_exit(
        step2.position,
        ExitMarketInputs(
            timestamp=_TS,
            mark_price=Decimal(54200),
            bar_high=Decimal(54500),
            bar_low=Decimal(53800),
            atr=Decimal(2000),
        ),
        _metadata(),
    )
    assert step3.action == ExitAction.HOLD
    assert step3.position.current_stop_loss_price == Decimal("53750.0")


def test_momentum_decay_footprint_exhaustion_time_stop_and_funding_bleed() -> None:
    mgr = AdaptiveExitManager(
        ExitManagerConfig(
            max_bars_without_progress=5,
            max_funding_bleed_r=Decimal("0.30"),
            min_profit_r_for_momentum_exit=Decimal("0.8"),
            momentum_decay_ker_threshold=Decimal("0.25"),
        )
    )
    pos = _long_pos()

    fb = mgr.evaluate_exit(
        pos,
        ExitMarketInputs(
            timestamp=_TS,
            mark_price=Decimal(50200),
            bar_high=Decimal(50300),
            bar_low=Decimal(49900),
            atr=Decimal(400),
            funding_paid_delta_usdt=Decimal(35),
        ),
        _metadata(),
    )
    assert fb.action == ExitAction.FULL_CLOSE_FUNDING_BLEED

    stagnant = pos.model_copy(update={"bars_held": 4})
    ts_res = mgr.evaluate_exit(
        stagnant,
        ExitMarketInputs(
            timestamp=_TS,
            mark_price=Decimal(50100),
            bar_high=Decimal(50200),
            bar_low=Decimal(49900),
            atr=Decimal(400),
        ),
        _metadata(),
    )
    assert ts_res.action == ExitAction.FULL_CLOSE_TIME_STOP

    mom_res = mgr.evaluate_exit(
        pos,
        ExitMarketInputs(
            timestamp=_TS,
            mark_price=Decimal(51000),
            bar_high=Decimal(51100),
            bar_low=Decimal(50600),
            atr=Decimal(400),
            ker=Decimal("0.12"),
            roc=Decimal("-0.008"),
        ),
        _metadata(),
    )
    assert mom_res.action == ExitAction.FULL_CLOSE_MOMENTUM_DECAY

    fp_res = mgr.evaluate_exit(
        pos,
        ExitMarketInputs(
            timestamp=_TS,
            mark_price=Decimal(51000),
            bar_high=Decimal(51100),
            bar_low=Decimal(50600),
            atr=Decimal(400),
            ker=Decimal("0.45"),
            roc=Decimal("-0.004"),
            footprint_exhaustion=True,
        ),
        _metadata(),
    )
    assert fp_res.action == ExitAction.FULL_CLOSE_MOMENTUM_DECAY


def test_short_exit_symmetry() -> None:
    mgr = AdaptiveExitManager()
    short_pos = ManagedPosition(
        position_id="pos-s",
        account_id="acc_1",
        symbol="BTC/USDT:USDT",
        side=OrderSide.SHORT,
        entry_timestamp=_TS,
        entry_price=Decimal(50000),
        initial_quantity=Decimal("0.1"),
        remaining_quantity=Decimal("0.1"),
        initial_stop_loss_price=Decimal(51000),
        current_stop_loss_price=Decimal(51000),
        best_favorable_price=Decimal(50000),
        round_trip_fee_buffer_pct=Decimal("0.001"),
    )
    res = mgr.evaluate_exit(
        short_pos,
        ExitMarketInputs(
            timestamp=_TS,
            mark_price=Decimal(48500),
            bar_high=Decimal(49000),
            bar_low=Decimal(48400),
            atr=Decimal(400),
        ),
        _metadata(),
    )
    assert res.action == ExitAction.PARTIAL_CLOSE
    assert res.new_stop_loss_price == Decimal("49950.0")
    assert res.unrealized_r == Decimal("1.5")
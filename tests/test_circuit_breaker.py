from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from src.execution.circuit_breaker import CircuitBreaker
from src.execution.live_models import ReconciliationFindingType
from src.execution.reconciliation import reconcile_account_state


class _FakeReconClient:
    def __init__(
        self,
        *,
        positions: Sequence[Mapping[str, object]],
        open_orders: Sequence[Mapping[str, object]],
    ) -> None:
        self._positions = list(positions)
        self._open_orders = list(open_orders)

    async def create_order(
        self,
        symbol: str,
        order_type: str,
        side: str,
        amount: float,
        price: float | None = None,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        return {"id": "unused", "symbol": symbol, "status": "open", "filled": 0.0}

    async def fetch_order(
        self,
        order_id: str,
        symbol: str,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        return {"id": order_id, "symbol": symbol, "status": "open", "filled": 0.0}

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
        if symbol is None:
            return self._open_orders
        return [o for o in self._open_orders if o.get("symbol") == symbol]

    async def fetch_positions(
        self,
        symbols: Sequence[str] | None = None,
    ) -> Sequence[Mapping[str, object]]:
        if symbols is None:
            return self._positions
        allowed = set(symbols)
        return [p for p in self._positions if p.get("symbol") in allowed]


def test_circuit_breaker_error_escalation_and_utc_day_rollover() -> None:
    now = [datetime(2026, 12, 22, 23, 50, 0, tzinfo=UTC)]
    breaker = CircuitBreaker(
        max_consecutive_errors=2,
        max_daily_drawdown_pct=Decimal("0.05"),
        clock=lambda: now[0],
    )

    breaker.record_error("acc_a", "timeout 1")
    assert breaker.is_entry_allowed("acc_a")[0] is True
    breaker.record_error("acc_a", "timeout 2")
    assert breaker.is_entry_allowed("acc_a")[0] is False
    assert breaker.is_entry_allowed("acc_b")[0] is True

    breaker.record_error("acc_b", "err 3")
    breaker.record_error("acc_b", "err 4")
    assert breaker.is_entry_allowed("acc_c")[0] is False

    breaker.reset_global()
    breaker.reset_account("acc_a")
    breaker.reset_account("acc_b")
    assert breaker.is_entry_allowed("acc_a")[0] is True

    breaker.record_equity("acc_d", Decimal(10_000))
    breaker.record_equity("acc_d", Decimal(9_700))
    assert breaker.get_account_state("acc_d").daily_drawdown_pct == Decimal("0.03")

    now[0] = now[0] + timedelta(minutes=15)
    breaker.record_equity("acc_d", Decimal(9_700))
    assert breaker.get_account_state("acc_d").daily_drawdown_pct == Decimal(0)

    with pytest.raises(ValueError, match="> 0"):
        breaker.record_equity("acc_d", Decimal(0))


async def test_reconciliation_flags_protection_quantity_mismatch() -> None:
    now = datetime(2026, 12, 22, 3, 0, 0, tzinfo=UTC)
    breaker = CircuitBreaker(clock=lambda: now)
    client = _FakeReconClient(
        positions=[{"symbol": "BTC/USDT:USDT", "contracts": 0.5, "side": "long"}],
        open_orders=[
            {
                "id": "sl-partial",
                "symbol": "BTC/USDT:USDT",
                "type": "stop_market",
                "reduceOnly": True,
                "remaining": 0.2,
            }
        ],
    )
    report = await reconcile_account_state(
        client,
        "acc_mismatch",
        breaker=breaker,
        clock=lambda: now,
    )
    assert report.unprotected_positions == 1
    assert report.circuit_breaker_tripped is True
    assert report.findings[0].finding_type == ReconciliationFindingType.PROTECTION_QTY_MISMATCH
    assert breaker.is_entry_allowed("acc_mismatch")[0] is False
